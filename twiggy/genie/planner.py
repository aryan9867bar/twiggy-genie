"""The rule planner: understands common ordering requests without an LLM.

It runs when no LLM key is set, and takes over when the provider fails or its free quota is used up,
so the live app keeps working. It uses the same tools and the same guardrails as the LLM.
"""

import re
from difflib import get_close_matches

from .. import catalog, nl

HELP = (
    "I can find food, fill your cart and order it. Try: “something spicy under ₹300 in 30 minutes”, "
    "“2 masala dosas”, “swap the paneer for something less spicy” or “where is my order?”"
)
ORDINALS = {"first": 0, "1st": 0, "1": 0, "pehla": 0, "second": 1, "2nd": 1, "2": 1, "dusra": 1, "third": 2, "3rd": 2, "3": 2}  # fmt: skip


def rupees(amount: int) -> str:
    return f"₹{amount:,}"


def _options(found: dict, limit: int = 3) -> list[dict]:
    """Up to `limit` different dishes, one from each restaurant first."""
    picks, seen = [], set()
    for position in range(3):
        for r in found["restaurants"]:
            if position < len(r["dishes"]):
                d = r["dishes"][position]
                base = d["name"].split(" (")[0]
                if base not in seen and len(picks) < limit:
                    seen.add(base)
                    picks.append({"dish_id": d["id"], "name": d["name"], "price": d["price"], "restaurant": r["name"]})
    return picks


def _list(options: list[dict]) -> str:
    return "; ".join(f"{n}. {o['name']}, {rupees(o['price'])}, {o['restaurant']}" for n, o in enumerate(options, 1))


class RulePlanner:
    def __init__(self, user, box, state: dict, req: nl.Request):
        self.user, self.box, self.state, self.req = user, box, state, req

    async def run(self, message: str) -> str:
        text = message.lower().strip()
        items = self.box.cart["items"]
        req = self.req

        if re.fullmatch(r"(hi|hii+|hey|hello|namaste|help|thanks|thank you|what can you do)\W*", text):
            return HELP
        if re.search(r"\b(clear|empty)\b.*\bcart\b", text):
            for item in items:
                await self.box.call("add_to_cart", dish_id=item["dish_id"], quantity=0, mode="set")
            return "Your cart is empty now."
        if re.search(r"\b(show|view|see|what'?s in)\b.*\bcart\b", text) or text in ("cart", "my cart"):
            await self.box.call("view_cart")
            return "Here is your cart." if items else "Your cart is empty. What would you like to eat?"
        if match := re.search(r"\b(?:swap|replace|change)\b(?: the| my)?\s+(.+?)\s+(?:for|with|to|by)\s+(.+)", text):
            return await self._swap(match.group(1), match.group(2))
        if items and re.search(r"\b(?:make|want|get|kar)\b.*\b(?:less|more) spicy|\bless spicy\b|\bmild(er)?\b", text):
            if not req.food:
                return await self._swap("", text)
        if match := re.search(r"\b(?:remove|delete|drop|hata do|hatao)\b\s*(.*)", text):
            return await self._remove(match.group(1))
        if (choice := self._chosen_option(text)) is not None:
            return await self.add(choice["dish_id"], choice["name"], self._quantity())
        if req.quantity and not req.food and not req.cuisine and not req.unknown:
            if items or req.is_vague:
                return await self._set_quantity(req.quantity)
        return await self._order(message)

    def _quantity(self) -> int:
        """The number in this message, or one the user gave earlier while we were still asking."""
        return self.req.quantity or self.state.pop("wanted_quantity", None) or 1

    def _chosen_option(self, text: str) -> dict | None:
        options = self.state["options"]
        if not options:
            return None
        if match := re.fullmatch(
            r"(?:the |option |number |add |i'?ll take |give me |order )*(\w+)(?: one| option| wala)?(?: please)?\W*",
            text,
        ):
            index = ORDINALS.get(match.group(1))
            if index is not None and index < len(options):
                return options[index]
        if self.req.food:
            named = [o for o in options if set(self.req.food) <= set(nl.words(o["name"]))]
            if len(named) == 1:
                return named[0]
        return None

    async def add(self, dish_id: str, name: str, quantity: int, mode: str = "add") -> str:
        _, error = await self.box.call("add_to_cart", dish_id=dish_id, quantity=quantity, mode=mode)
        if error is None:
            self.state["last_dish_id"] = dish_id
            self.state["options"] = []
            return f"Added {quantity} × {name}."
        if error["code"] == "DIFFERENT_RESTAURANT":
            return (
                f"{name} is from another restaurant, and one order comes from one restaurant. "
                f"Shall I empty your {self.box.cart['restaurant_name']} cart and start with this?"
            )
        if error["code"] == "ASK_FIRST":
            return await self._ask_what()
        return error["message"]

    async def _set_quantity(self, quantity: int) -> str:
        items = self.box.cart["items"]
        if not items:
            self.state["wanted_quantity"] = quantity
            return f"Sure, {quantity} of what? Your cart is empty, so tell me a dish or a cuisine."
        item = next((i for i in items if i["dish_id"] == self.state.get("last_dish_id")), None)
        if item is None and len(items) == 1:
            item = items[0]
        if item is None:
            return f"Which one should I make {quantity}: {' or '.join(i['name'] for i in items)}?"
        _, error = await self.box.call("add_to_cart", dish_id=item["dish_id"], quantity=quantity, mode="set")
        return error["message"] if error else f"Done, {quantity} × {item['name']}."

    def _find_in_cart(self, phrase: str) -> list[dict]:
        wanted = [w for w in nl.words(phrase) if w not in nl.STOPWORDS]
        items = self.box.cart["items"]
        if not wanted:
            return items
        return [i for i in items if any(w in nl.words(i["name"]) for w in wanted)]

    async def _remove(self, phrase: str) -> str:
        found = self._find_in_cart(phrase)
        if not found:
            return "I can't find that in your cart. What should I remove?"
        if len(found) > 1:
            return f"Which one should I remove: {' or '.join(i['name'] for i in found)}?"
        await self.box.call("add_to_cart", dish_id=found[0]["dish_id"], quantity=0, mode="set")
        return f"Removed {found[0]['name']}."

    async def _swap(self, old_phrase: str, new_phrase: str) -> str:
        found = self._find_in_cart(old_phrase)
        if not self.box.cart["items"]:
            return "Your cart is empty, so there is nothing to swap. What would you like to eat?"
        if len(found) != 1:
            names = " or ".join(i["name"] for i in (found or self.box.cart["items"]))
            missing = "" if found else f"There is no {old_phrase} in your cart. "
            return f"{missing}Which dish should I swap: {names}?"
        old = found[0]
        want = nl.parse(new_phrase, catalog.VOCABULARY)
        filters: dict = {"query": " ".join(want.food), "cuisine": want.cuisine, "limit": 5}
        if re.search(r"\bless spicy|\bmild|\bkam teekha", new_phrase):
            if old["spice_level"] == 0:
                return f"{old['name']} is not spicy at all. What should I swap it for?"
            filters["max_spice"] = old["spice_level"] - 1
        elif re.search(r"\b(more spicy|spicier)\b", new_phrase):
            filters["min_spice"] = min(old["spice_level"] + 1, 5)
        else:
            filters["min_spice"], filters["max_spice"] = want.min_spice, want.max_spice
        if want.max_price:
            filters["max_price"] = want.max_price

        # Stay with the same restaurant, so the rest of the cart remains valid.
        search, _ = await self.box.call("search_restaurants", restaurant_id=self.box.cart["restaurant_id"], **filters)
        old_base = old["name"].split(" (")[0]
        choices = [o for o in _options(search, 9) if o["name"].split(" (")[0] != old_base]
        if not choices or search["match"] == "partial":
            return (
                f"{self.box.cart['restaurant_name']} has nothing that fits, so I kept {old['name']}. "
                "Shall I look at another restaurant? Tell me which dish or cuisine."
            )
        new = choices[0]
        # Take the old dish out first, so the new one is measured against the price limit on its own.
        await self.box.call("add_to_cart", dish_id=old["dish_id"], quantity=0, mode="set")
        _, error = await self.box.call("add_to_cart", dish_id=new["dish_id"], quantity=old["quantity"])
        if error:
            self.box.cap = None
            await self.box.call("add_to_cart", dish_id=old["dish_id"], quantity=old["quantity"])
            return f"{error['message']}. I kept {old['name']}."
        self.state["last_dish_id"] = new["dish_id"]
        return f"Swapped {old['name']} for {new['name']}."

    async def _ask_what(self) -> str:
        ideas = catalog.suggestions(self.user)
        self.state["options"] = [
            {"dish_id": d["id"], "name": d["name"], "price": d["price"], "restaurant": d["restaurant"]}
            for d in ideas["dishes"]
            if not self.box.limits["allergens"] and not self.box.limits["diet"]
        ]
        hint = f" For {ideas['meal']}, people like: {_list(self.state['options'])}." if self.state["options"] else ""
        return f"What are you in the mood for: something spicy, something light, or a cuisine like South Indian?{hint}"

    async def _order(self, message: str) -> str:
        req, box, city = self.req, self.box, self.user.city
        named = catalog.find_restaurants_by_name(message, city)
        if len(named) > 1:
            return f"I found {', '.join(r['name'] for r in named[:4])}. Which one do you mean?"

        wants_place = re.search(r"\b(?:from|at)\s+(?!the\b|a\b|my\b)([a-z][a-z' ]*\d*)", message.lower())
        if not named and wants_place and req.unknown:
            asked = wants_place.group(1).strip()
            local = {r["name"].lower(): r["name"] for r in catalog.RESTAURANTS.values() if r["city"] == city}
            close = [local[n] for n in get_close_matches(asked, local, n=3, cutoff=0.5)]
            text = f"I can't find “{asked.title()}” in {city}."
            return text + (
                f" Did you mean {', '.join(close)}?" if close else " Which restaurant or dish would you like?"
            )
        if req.unknown and not req.food and not named and not req.cuisine:
            ideas = await self._ask_what()
            return f"I couldn't find “{' '.join(req.unknown)}” on any menu in {city}. {ideas}"
        if req.is_vague and not named:
            return await self._ask_what()

        quantity = self._quantity()
        filters = {
            "query": " ".join(req.food),
            "cuisine": req.cuisine,
            "veg_only": req.diet in ("veg", "jain"),
            "jain_only": req.diet == "jain",
            "min_rating": req.min_rating,
            "max_eta_minutes": req.max_eta,
            "min_spice": req.min_spice,
            "max_spice": req.max_spice,
            "restaurant_id": named[0]["id"] if named else None,
        }
        if box.cap is not None:
            filters["max_price"] = box.cap // quantity
        elif self.user.budget:
            filters["max_price"] = self.user.budget  # a soft limit: relaxed below if nothing fits

        # With food in the cart already, look in the same restaurant first.
        found = None
        if box.cart["items"] and not named:
            found, _ = await box.call("search_restaurants", **{**filters, "restaurant_id": box.cart["restaurant_id"]})
        if not found or found["match"] != "exact":
            found, error = await box.call("search_restaurants", **filters)
            if error:
                return error["message"]
        note = ""
        if found["match"] == "none" and box.cap is None and "max_price" in filters:
            wider, _ = await box.call("search_restaurants", **{**filters, "max_price": None})
            if wider["match"] == "exact":
                found, note = wider, f" It is above your usual budget of {rupees(self.user.budget)}."

        if found["match"] == "exact" and not (req.unknown and not req.food and not named and not req.cuisine):
            best = found["restaurants"][0]
            dish = best["dishes"][0]
            others = [o for o in _options(found, 4) if o["dish_id"] != dish["id"]][:2]
            text = await self.add(dish["id"], dish["name"], quantity)
            if box.cart_changed:
                text += f" It is from {best['name']}, spice {dish['spice_level']} of 5.{note}"
                if others:
                    text += " Or try " + " or ".join(f"{o['name']} ({rupees(o['price'])})" for o in others) + "."
            return text
        if quantity > 1:
            self.state["wanted_quantity"] = quantity  # still 10 plates if the user picks an alternative
        return await self._offer_alternatives(found, filters)

    async def _offer_alternatives(self, found: dict, filters: dict) -> str:
        """Nothing fits as asked. Say why, then offer something close without adding it."""
        if found["blocked_count"]:
            example = found["blocked_for_safety"][0]
            why = f"I can't order that for you: {example['name']} {example['reason']}."
        elif found["closed_restaurants_skipped"] and filters["restaurant_id"]:
            why = f"{catalog.RESTAURANTS[filters['restaurant_id']]['name']} is closed right now."
        elif found["match"] == "partial":
            why = f"No open restaurant in {self.user.city} has {' '.join(self.req.food)} that fits."
        else:
            why = "Nothing open near you fits all of that."
        if found["match"] != "partial":
            # Give up one wish at a time, nicest first. The price limit and the safety rules always stay.
            keep = {k: filters.get(k) for k in ("max_price", "veg_only", "jain_only")}
            taste = {**keep, "min_spice": filters["min_spice"], "max_spice": filters["max_spice"]}
            attempts = [
                {**taste, "query": filters["query"], "cuisine": filters["cuisine"]},  # any time, rating or restaurant
                taste,  # another cuisine
                keep,  # anything safe within the price
            ]
            if found["blocked_count"]:
                # Unsafe here means unsafe everywhere, so try the same kind of kitchen instead.
                dish = catalog.DISHES[found["blocked_for_safety"][0]["id"]]
                attempts[0] = {**keep, "cuisine": catalog.RESTAURANTS[dish["restaurant_id"]]["cuisine"]}
            for attempt in attempts:
                found, _ = await self.box.call("search_restaurants", **attempt)
                if found["restaurants"]:
                    break
        self.state["options"] = _options(found)
        if not self.state["options"]:
            self.box.cap = None  # only to look up a price, nothing is added here
            cheapest, _ = await self.box.call("search_restaurants", sort_by="price", limit=1)
            if cheapest["restaurants"]:
                d = cheapest["restaurants"][0]["dishes"][0]
                why += f" The cheapest dish that is safe for you is {d['name']} at {rupees(d['price'])}."
            return f"{why} Would you like to raise the price limit, or change the dish?"
        return f"{why} Instead I can offer: {_list(self.state['options'])}. Would you like one of these?"
