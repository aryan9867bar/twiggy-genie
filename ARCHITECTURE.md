# Architecture

```mermaid
flowchart LR
  subgraph Clients
    W[Genie web page]
    C[Claude Desktop, Cursor, MCP Inspector]
  end
  subgraph Service[One Python service]
    R[REST API]
    G[Genie agent]
    P{Planner: LLM or rules}
    M["MCP server at /mcp, bearer token"]
    B[Business rules: catalog, orders, guardrails]
    S[Order simulator]
  end
  D[(Postgres or SQLite)]
  L[LLM provider]
  W -- "chat, SSE" --> G
  W -- "cart, profile" --> R
  G --> P
  P -. optional .-> L
  G -- "MCP tool calls" --> M
  C -- "MCP over HTTP" --> M
  R --> B
  M --> B
  B --> D
  S --> D
```

All rules sit in one layer below REST and MCP. No client can go around them.

## Where things are

| File | Job |
|---|---|
| `twiggy/guardrails.py` | Diet and allergen check, safe descriptions |
| `twiggy/catalog.py` | Search, menus, delivery time, suggestions |
| `twiggy/orders.py` | Cart, preview, confirmation, placing, lifecycle, "usual" |
| `twiggy/auth.py` | Passwords, tokens, profiles |
| `twiggy/mcp_server.py` | The 8 tools, their schemas, the bearer check |
| `twiggy/nl.py` | Text to filters with regular expressions |
| `twiggy/genie/agent.py` | One chat turn: consent, limits, preview |
| `twiggy/genie/tools.py` | MCP client; enforces limits said in chat |
| `twiggy/genie/llm.py`, `planner.py` | The two planners |
| `web/` | Page without a build step |

## Data model

```mermaid
erDiagram
  USERS ||--o{ TOKENS : has
  USERS ||--o{ CART_ITEMS : has
  USERS ||--o{ CONFIRMATIONS : has
  USERS ||--o{ ORDERS : places
  USERS ||--o{ CHAT_SESSIONS : has
  RESTAURANTS ||--o{ DISHES : serves
  RESTAURANTS ||--o{ ORDERS : receives
  DISHES ||--o{ CART_ITEMS : "is in"
  USERS { string id string email string diet json allergens int budget float lat float lng }
  TOKENS { string token_hash string kind float expires_at }
  CONFIRMATIONS { string id string fingerprint int stage float expires_at float used_at }
  ORDERS { string id json items int total string status float placed_at }
```

- Dataset ids (`R001`, `D0001`) are kept.
- An order stores a copy of its items, so later menu changes do not alter it.
- Only a SHA-256 of each token is stored. Passwords use scrypt with a random salt.

## Why the confirmation id lives in code

A prompt can ask a model to wait for consent, but nothing forces it to. The server can. `preview_order` saves a random id with a fingerprint of the dishes, quantities, prices and address. `place_order` refuses unless the id:

1. exists and belongs to this user,
2. is younger than 10 minutes,
3. was never used (claimed with one atomic `UPDATE`, so parallel calls create one order),
4. still matches the cart and address.

Above ₹2,000 a valid id does not place the order. It returns a second id, and the client must ask again.

**Limit of this design:** the server cannot see whether an outside assistant really asked its user. It proves that this exact cart was previewed. Inside Genie the guarantee is stronger: the LLM has no `place_order` tool, and only code that reads the user's own "yes" can call it.

## One chat turn

1. If the last question was a preview and the message is a plain yes, code places the order. "Yes but make it two" is not a plain yes.
2. Allergies, diet and price limits are parsed from the message. Allergies and diet last for the whole chat and can only get stricter.
3. Dishes already in the cart are checked against those limits. What no longer fits is removed, and Genie says why. The same check runs before every preview.
4. The planner edits the cart through MCP tools. `tools.py` adds the limits to every call.
5. If the cart changed, code calls `preview_order` and asks for a yes.

### Ask or act

Genie acts when the message has at least one signal: a dish, cuisine, taste, price, time or restaurant. Code then runs the first search and hands the result to the LLM, so the LLM starts from real dishes and not from memory. With none, it asks one question. In that case `add_to_cart` is blocked in code, so an LLM cannot guess. It also asks before emptying a cart from another restaurant, and it offers alternatives instead of adding them.

## Prompt injection

Some restaurant descriptions contain instructions for AI assistants. A list of bad phrases can be worded around, so the raw description is never sent to any client. It is rebuilt from the cuisine and city fields. Even if some text got through:

- no tool accepts an address, so it cannot be redirected,
- the LLM cannot place orders,
- diet and allergen checks do not depend on the model.

The cost is that honest descriptions are not shown either.

## Trade-offs

| Choice | Why | Cost |
|---|---|---|
| One service | One free host, no network hop between Genie and MCP | Parts cannot scale separately |
| Rule planner beside the LLM | The app keeps working when a free LLM quota runs out | A second planner to maintain, with limited vocabulary |
| Stateless MCP | Restarts do not break clients | No server-initiated messages |
| Bearer tokens | Required by the tests, simple | No OAuth sign-in |
| Catalogue in memory | Fast search | Menu edits need a restart |
| Status from elapsed time | A sleeping server catches up at the next read, and the simulator needs no database query while no order is moving | Not a real kitchen |
| SQLite locally, Postgres live | No local setup | Two databases; the tests run on both |
| Rate limits in memory | No Redis | Correct for one process only |
| No delivery fee | The price shown is the price paid, so limits are exact | Less realistic |
| Budget is a warning | The brief demands a second question only above ₹2,000 | A user can exceed their budget after seeing the note |

Delivery time is preparation time plus 2.5 minutes per straight-line kilometre, about 24 km/h.
