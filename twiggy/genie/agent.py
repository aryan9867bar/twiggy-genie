"""One chat turn, start to finish.

The parts that must never go wrong are code, not prompt:
  1. "yes" places the order that was previewed. The LLM has no place_order tool at all.
  2. Limits said in chat are parsed here and enforced in tools.py on every call.
  3. Every cart change is followed by a preview made by code.
The planner in the middle (LLM or rules) only decides what goes into the cart.
"""

import asyncio
import logging
import re
import time

from starlette.concurrency import run_in_threadpool

from .. import catalog, config, nl
from ..db import ChatSession, Session, User
from . import llm
from .planner import RulePlanner, rupees
from .tools import DIET_STRICTNESS, ToolBox

log = logging.getLogger("twiggy.genie")

YES = set("yes yep yeah yup haan han haanji ok okay sure confirm confirmed proceed done ji sahi".split())
YES_PHRASES = (
    r"\b(place it|place the order|place order|go ahead|do it|order it|kar do|theek hai|thik hai|looks good|perfect)\b"
)
YES_FILLER = set("please pls it order the go ahead now place i that this and thanks thank you to again am".split())
NO = r"^\W*(no|nope|nah|nahi|cancel|stop|don'?t|mat karo|not now|wait)\b"


def is_yes(text: str) -> bool:
    """Only a plain yes counts. 'Yes but make it two' changes the order, so it is not a yes."""
    text = text.lower()
    rest = re.sub(YES_PHRASES, " ", text)
    left = re.findall(r"[a-z']+|\d+", rest)
    agreed = rest != text or any(w in YES for w in left)
    return agreed and all(w in YES or w in YES_FILLER for w in left)


def new_state() -> dict:
    return {
        "history": [],  # user and assistant messages
        "limits": {"allergens": [], "diet": None, "max_price": None},  # said in this chat
        "options": [],  # dishes offered last, so "the second one" works
        "pending": None,  # {"confirmation_id"} waiting for a yes
        "replace": None,  # {"dish_id", "quantity"} waiting for a yes to start a new cart
        "last_dish_id": None,
    }


def load_session(user_id: str, session_id: str | None) -> ChatSession:
    with Session.begin() as db:
        row = db.get(ChatSession, session_id) if session_id else None
        if row is None or row.user_id != user_id:  # never open another user's chat
            row = ChatSession(user_id=user_id, state=new_state())
            db.add(row)
        return row


def save_session(session_id: str, state: dict) -> None:
    with Session.begin() as db:
        row = db.get(ChatSession, session_id)
        row.state = {**state, "history": state["history"][-20:]}
        row.updated_at = time.time()


async def run_turn(user: User, token: str, session: ChatSession, message: str):
    """Yields events while the turn runs in its own task."""
    queue: asyncio.Queue = asyncio.Queue()
    started = time.perf_counter()
    yield {"type": "session", "session_id": session.id}

    async def work():
        try:
            await Turn(user, token, session, message, queue.put).run()
        except Exception:
            log.exception("chat turn failed")
            await queue.put(
                {"type": "text", "text": "Sorry, something went wrong. Nothing was ordered. Please try again."}
            )
        finally:
            await queue.put(None)

    task = asyncio.create_task(work())
    try:
        while (event := await queue.get()) is not None:
            if event["type"] == "done":
                event["ms"] = round((time.perf_counter() - started) * 1000)
            yield event
    finally:
        await task  # finish even if the browser went away, so state is saved


class Turn:
    def __init__(self, user: User, token: str, session: ChatSession, message: str, emit):
        self.user, self.token, self.session, self.emit = user, token, session, emit
        self.message = message.strip()
        self.state = {**new_state(), **(session.state or {})}
        self.reply = ""
        self.usage = {"input": 0, "output": 0}
        self.planner = "code"
        self.safety_note = ""

    async def say(self, text: str) -> None:
        """Send text in small pieces, so rule replies stream like LLM replies."""
        for piece in re.findall(r"\s*\S+", text):
            self.reply += piece
            await self.emit({"type": "text", "text": piece})

    async def run(self) -> None:
        async with ToolBox(self.user, self.token, self.state["limits"], self.emit) as self.box:
            await self._decide()
        self.state["history"] += [
            {"role": "user", "content": self.message},
            {"role": "assistant", "content": self.reply.strip()},
        ]
        await run_in_threadpool(save_session, self.session.id, self.state)
        await self.emit({"type": "done", "planner": self.planner, "tool_calls": self.box.calls, "tokens": self.usage})

    async def _decide(self) -> None:
        text, state = self.message, self.state
        # A yes is valid only for the question asked just before it.
        pending, state["pending"] = state["pending"], None
        replace, state["replace"] = state["replace"], None

        if replace and is_yes(text):
            await self.box.call("add_to_cart", **replace, replace_cart=True)
            state["last_dish_id"] = replace["dish_id"]
            return await self._preview("Started a new cart.")
        if pending and is_yes(text):
            return await self._place(pending["confirmation_id"])

        named = catalog.find_restaurants_by_name(text, self.user.city)
        req = nl.parse(catalog.without_names(text, named), catalog.VOCABULARY)
        # "No dairy please" and "no, make it two" are changes, not a plain no.
        plain = req.is_vague and not (req.allergens or req.diet or req.quantity or named)
        if (pending or replace) and plain and re.search(NO, text.lower()) and len(text.split()) <= 4:
            return await self.say("Okay, nothing was ordered. Your cart is as it was. What would you like to change?")

        if re.search(r"\bcancel\b.*\border\b|\border\b.*\bcancel\b", text.lower()):
            return await self._cancel()
        if re.search(
            r"\b(track|order status|status)\b|\b(where|kahan|when)\b.*\b(order|food|delivery)\b", text.lower()
        ):
            return await self._track()

        await self.box.call("view_cart")
        if is_yes(text):
            if self.box.cart["items"]:
                return await self._preview("Here is the order first.")
            if len(state["options"]) == 1:  # a yes to the only dish on offer; it still needs a yes to the preview
                only = state["options"][0]
                self.box.cap = state["limits"]["max_price"]
                planner = RulePlanner(self.user, self.box, state, nl.Request())
                await self.say(
                    await planner.add(only["dish_id"], only["name"], state.pop("wanted_quantity", None) or 1)
                )
                return await self._preview("") if self.box.cart["items"] else None
            if state["options"]:
                return await self.say("Which one? Say the first one, the second one, or a dish name.")
            return await self.say("There is nothing to confirm yet. What would you like to eat?")

        self._remember_limits(req)
        dropped = await self._drop_unsafe()
        if req.is_vague and not named and not state["options"] and not self.box.cart["items"]:
            self.box.block_adding = "The user has not said what they want to eat. Ask one short question."
        self.box.search_first = not self.box.cart["items"] and (bool(named) or not req.is_vague)
        if re.search(r"\busual\b", text.lower()):
            await self._usual(req)
        else:
            if req.quantity and not req.max_price and self.box.cart["items"]:
                state["limits"]["max_price"] = None  # asking for more plates lifts an earlier "under 300"
            self.box.cap = state["limits"]["max_price"]
            await self._plan(req)

        if (self.box.cart_changed or dropped) and self.box.cart["items"]:
            await self._preview("")
        elif self.box.replace_offer:
            state["replace"] = self.box.replace_offer

    def _remember_limits(self, req: nl.Request) -> None:
        limits = self.state["limits"]
        limits["allergens"] = sorted({*limits["allergens"], *req.allergens})
        if req.states_diet and req.diet:
            limits["diet"] = max(req.diet, limits["diet"] or "nonveg", key=lambda d: DIET_STRICTNESS[d])
        if req.max_price:
            limits["max_price"] = req.max_price

    async def _drop_unsafe(self) -> bool:
        """An allergy or diet can be mentioned after a dish is in the cart. Take such dishes out and say why."""
        if self.box.cart is None:
            await self.box.call("view_cart")
        removed = []
        for item in self.box.cart["items"]:
            if reason := self.box.unsafe(item["dish_id"]):
                _, error = await self.box.call("add_to_cart", dish_id=item["dish_id"], quantity=0, mode="set")
                if error is None:
                    removed.append(f"{item['name']} {reason}")
        if removed:
            self.safety_note = f"I took this out of your cart: {'; '.join(removed)}."
            await self._say_safety_note()
            self.box.cart_changed = False  # the planner has not done anything yet
        return bool(removed)

    async def _say_safety_note(self) -> None:
        if self.safety_note:
            await self.say(self.safety_note)
            self.reply += " "
            await self.emit({"type": "text", "text": " "})

    async def _plan(self, req: nl.Request) -> None:
        if config.LLM_API_KEY:
            self.planner = "llm"
            options = self.state["options"]

            async def on_text(piece: str) -> None:
                self.reply += piece
                await self.emit({"type": "text", "text": piece})

            try:
                answer = await llm.run(self.user, self.box, self.state, self.message, on_text, self.usage)
                if answer.strip() or self.box.cart_changed:
                    return
            except llm.LLMError as error:
                log.warning("LLM failed, using rules: %s", error)
                if self.box.cart_changed:
                    return  # the cart is already as the user wanted, so just preview it
            self.reply = ""
            self.state["options"] = options  # the user never saw what the LLM searched for
            self.box.replace_offer = None
            await self.emit({"type": "notice", "text": "The language model is busy, so I used the built-in planner."})
            await self._say_safety_note()  # the notice clears the unfinished reply on screen
        self.planner = "rules"
        await self.say(await RulePlanner(self.user, self.box, self.state, req).run(self.message))

    async def _usual(self, req: nl.Request) -> None:
        """Preference memory: the dish ordered most often. It passes the same checks as any other dish."""
        self.box.block_adding = None
        usual = await self.box.usual()
        if usual is None:
            return await self.say("You have no past orders yet, so I don't know your usual. What would you like today?")
        planner = RulePlanner(self.user, self.box, self.state, req)
        added = await planner.add(usual["dish_id"], usual["name"], req.quantity or usual["quantity"])
        await self.say(f"Your usual from {usual['restaurant_name']}. {added}")

    # ---------- the parts only code may do ----------

    async def _preview(self, intro: str) -> None:
        await self._drop_unsafe()  # the cart may also have been edited outside this chat
        if not self.box.cart["items"]:
            return await self.say("Your cart is empty now. What would you like instead?")
        preview, error = await self.box.call("preview_order")
        if error:
            return await self.say(f" {error['message']}")
        self.state["pending"] = {"confirmation_id": preview["confirmation_id"]}
        await self.emit({"type": "preview", "preview": {k: v for k, v in preview.items() if k != "confirmation_id"}})
        lines = ", ".join(f"{i['quantity']} × {i['name']}" for i in preview["items"])
        text = (
            f"{intro}\n\n{lines} from {preview['restaurant_name']}: {rupees(preview['total'])}, "
            f"about {preview['eta_minutes']} min, to {preview['address']}."
        )
        if preview["over_budget"]:
            text += f" Note: this is above your usual budget of {rupees(preview['budget'])}."
        limit = self.state["limits"]["max_price"]
        if limit and preview["total"] > limit:
            text += f" Note: this is above the {rupees(limit)} you mentioned."
        await self.say(text + " Shall I place the order? Say yes to confirm.")

    async def _place(self, confirmation_id: str) -> None:
        order, error = await self.box.call("place_order", confirmation_id=confirmation_id)
        if order:
            self.state["options"] = []
            self.state["limits"]["max_price"] = None
            await self.emit({"type": "order", "order": order})
            await self.emit({"type": "cart", "cart": {"items": [], "total": 0}})
            return await self.say(
                f"Order {order['order_id']} is placed with {order['restaurant_name']}. "
                f"Total {rupees(order['total'])}, about {order['eta_minutes']} minutes. I'll post updates here."
            )
        if error["code"] == "SECOND_CONFIRMATION_REQUIRED":
            self.state["pending"] = {"confirmation_id": error["confirmation_id"]}
            return await self.say(
                f"One more check, because this is a large order: the total is {rupees(error['total'])}, above "
                f"{rupees(config.RECONFIRM_ABOVE)}. Are you sure? Say yes again to place it."
            )
        if error["code"] in ("CART_CHANGED", "CONFIRMATION_EXPIRED"):
            return await self._preview("The cart changed or the preview expired, so here it is again.")
        await self.say(error["message"])

    async def _track(self) -> None:
        order, error = await self.box.call("track_order")
        if error:
            return await self.say(error["message"] + ".")
        await self.emit({"type": "order", "order": order})
        status = order["status"].replace("_", " ").lower()
        await self.say(f"Order {order['order_id']} from {order['restaurant_name']} is {status}.")

    async def _cancel(self) -> None:
        order, error = await self.box.call("track_order")
        if order:
            order, error = await self.box.call("cancel_order", order_id=order["order_id"])
        if error:
            return await self.say(error["message"].rstrip(".") + ".")
        await self.emit({"type": "order", "order": order})
        await self.say(f"Order {order['order_id']} is cancelled.")
