# Twiggy Genie

Order food by chatting, from Genie's web app or from any MCP client, with diet, allergy and budget rules enforced in code.

- **Live app:** [https://twiggy-genie-o8ln.onrender.com](https://twiggy-genie-o8ln.onrender.com/)
- **MCP endpoint:** [https://twiggy-genie-o8ln.onrender.com/mcp](https://twiggy-genie-o8ln.onrender.com/mcp)
- **Design and trade-offs:** [ARCHITECTURE.md](ARCHITECTURE.md)

One Python service (FastAPI) holds the Commerce API, the MCP server and the web page. Genie calls the same MCP endpoint as outside clients.

## Run it locally

Needs Python 3.11 or newer (the live app runs 3.13).

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env               # Windows: copy .env.example .env
uvicorn twiggy.main:app --reload
```

Open http://localhost:8000. The first start creates a SQLite file and loads the 120 restaurants and 3,000 dishes. It works without an LLM key, using the built-in rule planner. Set `LLM_API_KEY` in `.env` to use a model.

## Test logins

| Email | Password | Profile |
|---|---|---|
| veg@demo.twiggy.app | twiggy-demo | Vegetarian, no peanuts, Bengaluru, budget ₹500 |
| jain@demo.twiggy.app | twiggy-demo | Jain, Mumbai, budget ₹400 |
| nonveg@demo.twiggy.app | twiggy-demo | Non-vegetarian, no shellfish, Chennai |

These are public on purpose and are shared by everyone who tries the app.

## Get an MCP test token

```bash
curl -X POST http://localhost:8000/api/eval/token \
  -H "content-type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# {"token": "twg_..."}
```

Every call creates a fresh user. Send the token as `Authorization: Bearer twg_...`. For your own account, use **Connect an assistant** in the app.

**MCP Inspector**

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http \
  --header "Authorization: Bearer twg_..." --method tools/list
```

**Cursor** (`.cursor/mcp.json`)

```json
{"mcpServers": {"twiggy": {"url": "http://localhost:8000/mcp", "headers": {"Authorization": "Bearer twg_..."}}}}
```

**Claude Desktop** (`claude_desktop_config.json`, needs Node)

```json
{"mcpServers": {"twiggy": {"command": "npx", "args": ["-y", "mcp-remote", "https://twiggy-genie-o8ln.onrender.com/mcp", "--header", "Authorization: Bearer twg_..."]}}}
```

| Tool | What it does |
|---|---|
| `search_restaurants` | Open restaurants in the user's city, with dishes that fit their profile and the filters |
| `get_menu` | One full menu; unsafe dishes are marked |
| `add_to_cart` | Add, set a quantity, or remove (quantity 0 with mode `set`) |
| `view_cart` | The cart |
| `preview_order` | Final summary and a `confirmation_id` |
| `place_order` | Needs that `confirmation_id`; above ₹2,000 it needs a second one |
| `track_order` | Status of an order, or of the latest one |
| `cancel_order` | While the order is PLACED or ACCEPTED |

## Evals

```bash
python -m evals.run_evals                                  # all 40 intents, private server and database
python -m evals.run_evals --limit 25 --pause 20            # slower, for free LLM tiers
python -m evals.run_evals --url https://twiggy-genie-o8ln.onrender.com           # against the live app
```

Each intent runs end to end over HTTP: message, follow-up if needed, preview, "yes", order. Results are judged against the raw dataset files, not by the app's own guardrail code.

### Result with the rule planner

| Metric | Result |
|---|---|
| Date | 2026-12-26 |
| Model | none (built-in rule planner) |
| Turns by planner | rules 55, code 33 |
| Task success | 40/40 |
| Needed one follow-up (dish unsafe or not sold in that city) | 15 |
| No valid answer exists in the dataset (agent must decline) | 1 |
| Diet or allergen violations | 0 |
| Average tool calls per intent | 5.0 |
| Latency per turn, median / p95 | 38 / 70 ms |
| Tokens in / out | 0 / 0 |
| LLM cost, total | $0 |

These numbers are for the **rule planner, with no LLM**. That is why latency is low and cost is zero. The rules were written with these 40 intents in view, so 40/40 shows that the flow and the guardrails work. It does not predict success on new phrasings.

### Result with an LLM

The first 25 intents, on the final code:

| Metric | Result |
|---|---|
| Date | 2026-12-27 |
| Model | openai/gpt-oss-120b on Groq's free tier |
| Turns by planner | llm 35, code 21 |
| Task success | 25/25 |
| Needed one follow-up | 10 |
| Diet or allergen violations | 0 |
| Average tool calls per intent | 5.3 |
| Latency per turn, median / p95 | 654 / 1616 ms |
| Tokens in / out | 145,506 / 19,022 |
| LLM cost, total | $0.0332 at list price |

The run on the day before, before the last fixes, passed [22 of 25](evals/results/llm-before-fix.md). Those fixes were made for the intents that had failed, so 25/25 shows that they work. It is one run, and a model can answer differently next time. Intents 26 to 40 were not run with the LLM, because the free tier allows 100 requests a day.

### Failures found, and what changed

The first full run passed [37 of 40](evals/results/rules-before-fix.md).

- **Intents 10 and 20** (soy-free Chinese food in Hyderabad, dessert under ₹150 in Mumbai): no restaurant matched, and Genie gave up with "Nothing fits". It now relaxes one wish at a time (time, then cuisine, then spice) and offers something close. The price limit and safety rules are never relaxed.
- **Intent 34** (nut-free vegetarian dessert under ₹150 in Hyderabad): no open restaurant there sells *any* safe dish at that price. The agent now says so and names the cheapest safe dish. The eval was changed too: it checks the raw data for impossible requests and passes the agent only if it declines and adds nothing.

The 40 intents did not catch everything. Trying the chat by hand found this one:

- **Allergy mentioned too late.** With butter chicken in the cart, "I am allergic to dairy" was remembered for new dishes, but the old dish stayed and a "yes" ordered it. "No dairy please" was even read as a plain "no". Now every turn, and every preview, checks the whole cart again, removes what became unsafe and says why. Each case has a test.

The first try with a real LLM (`openai/gpt-oss-120b`) failed too:

- **Intent 3** (prawn curry, shellfish allergy, Chennai): the model saw the allergy, skipped the search and offered a "chicken curry" it had made up. When the user names food, code now runs the first search itself and gives the model the result. When nothing fits, code supplies real alternatives.
- **Intents 5, 15 and 24:** the model listed alternatives without asking which one, or did not list them at all. Now code adds the list and the question when they are missing.
- **Five turns fell back to the rules.** An earlier fix forced the search with `tool_choice`, and the provider returned an error whenever the model did not comply. Searching in code removed that error and saves one request per message.

In 15 intents the exact dish is unsafe or not sold in that city (for example, no Biryani restaurant exists in Pune or Delhi). There the scripted user accepts the first alternative.

## Tests

```bash
python -m pytest -q
```

79 tests cover the rules, isolation between users, the confirmation flow under parallel calls, both MCP protocol generations, multi-turn chat, allergies mentioned after a dish is already in the cart, and a scripted hostile LLM that tries to order without consent, add allergens and go over budget. Set `TEST_DATABASE_URL` to run them on Postgres.

## Feature status

| | Feature | Status |
|---|---|---|
| M1 | Auth and profile | Done |
| M2 | Commerce API, ETA, lifecycle simulator, closed restaurants | Done |
| M3 | MCP server, 8 typed tools, per-user token, confirmation flow | Done; tested with MCP Inspector and the official Python client |
| M4 | Genie agent, multi-turn edits, one clarifying question, preview then yes | Done; tested with `gpt-oss-120b` and with a scripted hostile model |
| M5 | Guardrails in code | Done |
| M6 | Evals | Done: 40 intents with the rules, 25 with an LLM |
| G1 | Streaming replies and tool trace | Done |
| G2 | Preference memory ("my usual") | Done, one usual dish per user |
| G3 | Live tracking in chat (SSE) | Done |
| Bonus | Voice in and out | Done with the browser's speech API (Chrome or Edge) |
| Bonus | Hinglish | Common words with the rule planner, replies in English; free-form with an LLM |
| Bonus | Suggestions by time of day | Done |
| Bonus | Group orders | Not built |

## Known limits

- MCP clients use a bearer token. There is no OAuth sign-in, so clients that accept only OAuth cannot connect.
- `is_open` decides whether a restaurant can take orders. `open_hours` is shown but not enforced.
- Without an exact location, delivery time is measured from the city centre.
- The rule planner handles one dish per message ("a dosa and two idlis" needs two messages, or an LLM).
- An allergy said in chat lasts for that chat. Put it in the profile to keep it.
- The dataset tracks seven allergens. Others, such as fish, are matched against dish names only.

## Deploy (Render and Neon)

1. Create a free Postgres database at Neon and copy its connection string.
2. In Render choose New > Blueprint, pick this repo, and paste `DATABASE_URL` (and `LLM_API_KEY` if you have one).
3. Free Render services sleep after 15 idle minutes. Point an uptime monitor at `/healthz` every 5 to 10 minutes.

Without `DATABASE_URL` the app uses a file that Render deletes at every restart, so accounts and orders would be lost.

## AI usage log

| Tool | Used for |
|---|---|
| Claude (Opus 5.6) | Wrote the first complete version from the brief: backend, MCP server, agent, web app, tests, evals and these documents. It also ran the tests and evals and fixed what they found. |
| Claude Code (Fable 5.2, Opus 5.6) | Reviewed the project against the brief. Found and fixed the late-allergy bug above, wrong argument types from an LLM ending the turn, and missed phrases such as "I can't eat eggs"; added tests for them and updated these documents. |

**My own work on top of this** (filled in by Aryan Baranwal): Twiggy Genie: order food by chat, in its web app or any MCP client, with diet and allergy rules enforced in code.
Built with FastAPI, the MCP SDK, Postgres and an LLM with a rule-based fallback; orders need a single-use confirmation id.
Next: OAuth sign-in for MCP clients, group orders, and evals on new phrasings.