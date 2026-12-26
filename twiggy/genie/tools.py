"""Genie's hands. Every action goes through the real MCP endpoint, the same one outside clients use.

This is also where the limits a user states in chat ("no peanuts", "under 300") are enforced in code,
whatever the planner or the LLM asks for.
"""

import json
import time

import httpx2
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

from .. import catalog, guardrails
from ..db import User

DIET_STRICTNESS = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}


class ToolBox:
    def __init__(self, user: User, token: str, limits: dict, emit):
        self.user, self.token, self.limits, self.emit = user, token, limits, emit
        self.calls = 0
        self.cart: dict | None = None  # the last cart seen
        self.cart_changed = False
        self.cap: int | None = None  # rupee limit for this turn
        self.replace_offer: dict | None = None  # set when a dish needs a new cart
        self.search_first = False  # code searches before the LLM may answer
        self.block_adding: str | None = None  # reason why nothing may be added in this turn

    async def __aenter__(self):
        # Imported here because main imports the API, which imports this package.
        from ..main import app

        self._http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),  # same HTTP stack and auth, without a network hop
            headers={"authorization": f"Bearer {self.token}"},
            timeout=30,
        )
        self._client = Client(streamable_http_client("http://twiggy.internal/mcp", http_client=self._http))
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self._client.__aexit__(*exc)
        await self._http.aclose()

    async def schemas(self) -> list:
        return (await self._client.list_tools()).tools

    async def usual(self) -> dict | None:
        result = await self._client.read_resource("twiggy://usual")
        return json.loads(result.contents[0].text)

    # ---------- limits from the chat ----------

    def _diet(self) -> str:
        """The stricter of the profile diet and the diet stated in this chat."""
        stated = self.limits.get("diet") or "nonveg"
        return max(self.user.diet, stated, key=lambda d: DIET_STRICTNESS[d])

    def unsafe(self, dish_id: str) -> str | None:
        """Why this dish breaks the profile or something said in this chat, or None."""
        allergens = [*self.user.allergens, *self.limits.get("allergens", [])]
        return guardrails.check_dish(catalog.DISHES[dish_id], self._diet(), allergens)

    def _apply_limits(self, name: str, args: dict) -> dict | None:
        """Tighten the arguments in place. Returns an error instead when the call must not happen."""
        allergens = self.limits.get("allergens", [])
        if name == "search_restaurants":
            args["exclude_allergens"] = sorted({*(args.get("exclude_allergens") or []), *allergens})
            args["veg_only"] = bool(args.get("veg_only")) or self._diet() in ("veg", "jain")
            args["jain_only"] = bool(args.get("jain_only")) or self._diet() == "jain"
            if self.cap is not None:
                args["max_price"] = min(args.get("max_price") or self.cap, self.cap)
        if name == "add_to_cart" and args.get("quantity", 1) > 0:
            if self.block_adding:
                return {"code": "ASK_FIRST", "message": self.block_adding}
            args["avoid_allergens"] = sorted({*(args.get("avoid_allergens") or []), *allergens})
            if self.cap is not None:
                args["max_total"] = min(args.get("max_total") or self.cap, self.cap)
            dish = catalog.DISHES.get(str(args.get("dish_id", "")).upper())
            if dish and (reason := guardrails.check_dish(dish, self._diet(), args["avoid_allergens"])):
                return {"code": "BLOCKED_FOR_SAFETY", "message": f"{dish['name']} {reason}. It was not added."}
        return None

    # ---------- calling ----------

    async def call(self, name: str, /, **args) -> tuple[dict | None, dict | None]:
        """Returns (data, None) on success and (None, error) on failure."""
        self.calls += 1
        call_id, started = self.calls, time.perf_counter()
        error = self._apply_limits(name, args)
        shown = {k: v for k, v in args.items() if v not in (None, [], False, "")}
        if "confirmation_id" in shown:
            shown["confirmation_id"] = shown["confirmation_id"][:8] + "…"
        await self.emit({"type": "tool_call", "id": call_id, "name": name, "args": shown})

        data = None
        if error is None:
            result = await self._client.call_tool(name, args)
            if result.is_error:
                text = result.content[0].text if result.content else "Tool failed"
                try:
                    error = json.loads(text[text.index("{") :])
                except ValueError:
                    error = {"code": "TOOL_ERROR", "message": text[:300]}
            else:
                data = result.structured_content

        if error and error["code"] == "DIFFERENT_RESTAURANT":
            self.replace_offer = {"dish_id": args["dish_id"], "quantity": args.get("quantity", 1)}
        if data and name in ("add_to_cart", "view_cart"):
            self.cart = data
            self.cart_changed |= name == "add_to_cart"
            await self.emit({"type": "cart", "cart": data})
        await self.emit(
            {
                "type": "tool_result",
                "id": call_id,
                "ok": error is None,
                "summary": error["message"] if error else summarize(name, data),
                "ms": round((time.perf_counter() - started) * 1000),
            }
        )
        return data, error


def summarize(name: str, data: dict) -> str:
    """One readable line for the tool trace."""
    if name == "search_restaurants":
        text = f"{data['total_matching_dishes']} dishes at {len(data['restaurants'])} restaurants shown"
        if data["blocked_count"]:
            text += f", {data['blocked_count']} left out for diet or allergens"
        return text
    if name == "get_menu":
        allowed = sum(d["allowed_for_you"] for d in data["dishes"])
        return f"{len(data['dishes'])} dishes, {allowed} fit this user"
    if name in ("add_to_cart", "view_cart", "preview_order"):
        count = sum(i["quantity"] for i in data["items"])
        return f"{count} {'item' if count == 1 else 'items'}, ₹{data['total']}"
    return f"{data['order_id']}: {data['status']}"
