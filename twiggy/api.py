"""REST API used by the web app, plus the token endpoint for automated tests."""

import asyncio
import json
import time
from collections import defaultdict, deque
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from starlette.concurrency import run_in_threadpool

from . import auth, catalog, config, orders
from .db import User
from .errors import TwiggyError
from .genie import agent

router = APIRouter(prefix="/api")
COOKIE = "twiggy_token"

# ---------- helpers ----------

_hits: dict[str, deque] = defaultdict(deque)


def rate_limit(name: str, per_minute: int):
    """A small in-memory limit, per login if there is one, else per address. For one server process."""

    def check(request: Request) -> None:
        if len(_hits) > 5000:
            _hits.clear()
        who = get_token(request) or (request.client.host if request.client else "?")
        hits = _hits[f"{name}:{who}"]
        now = time.time()
        while hits and hits[0] < now - 60:
            hits.popleft()
        if len(hits) >= per_minute:
            raise TwiggyError("RATE_LIMITED", "Too many requests. Try again in a minute.", 429)
        hits.append(now)

    return Depends(check)


def get_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else request.cookies.get(COOKIE, "")


def get_user(token: Annotated[str, Depends(get_token)]) -> User:
    user = auth.user_from_token(token)
    if user is None:
        raise TwiggyError("UNAUTHORIZED", "Log in first", 401)
    return user


CurrentUser = Annotated[User, Depends(get_user)]


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


SSE_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}

# ---------- auth and profile ----------


class ProfileIn(BaseModel):
    name: str | None = Field(None, max_length=80)
    city: str | None = Field(None, max_length=40)
    address: str | None = Field(None, max_length=300)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)
    diet: str | None = Field(None, max_length=20)
    allergens: list[Annotated[str, Field(max_length=30)]] | None = Field(None, max_length=20)
    budget: int | None = Field(None, ge=0, le=100000)


class SignupIn(ProfileIn):
    email: EmailStr
    password: str = Field(min_length=8, max_length=200)


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class EvalProfileIn(ProfileIn):
    model_config = ConfigDict(extra="ignore")


def _start_session(response: Response, user: User) -> dict:
    # HttpOnly: page scripts cannot read it. SameSite=Lax: other sites cannot POST with it.
    response.set_cookie(
        COOKIE,
        auth.create_token(user.id, "web"),
        max_age=auth.TOKEN_LIFETIME["web"],
        httponly=True,
        samesite="lax",
        secure=config.COOKIE_SECURE,
    )
    return auth.profile_dict(user)


@router.post("/auth/signup", status_code=201, dependencies=[rate_limit("signup", 10)])
def signup(body: SignupIn, response: Response):
    data = body.model_dump(exclude={"email", "password"})
    return _start_session(response, auth.create_user(body.email, body.password, data))


@router.post("/auth/login", dependencies=[rate_limit("login", 10)])
def login(body: LoginIn, response: Response):
    return _start_session(response, auth.log_in(body.email, body.password))


@router.post("/auth/logout", status_code=204)
def logout(response: Response, token: Annotated[str, Depends(get_token)]):
    auth.revoke_token(token)
    response.delete_cookie(COOKIE)


@router.get("/profile")
def read_profile(user: CurrentUser):
    return auth.profile_dict(user)


@router.put("/profile")
def write_profile(body: ProfileIn, user: CurrentUser):
    return auth.profile_dict(auth.update_profile(user.id, body.model_dump(exclude_unset=True)))


@router.post("/mcp-token", dependencies=[rate_limit("mcp-token", 10)])
def mcp_token(user: CurrentUser):
    """A token to paste into Claude Desktop, Cursor or MCP Inspector."""
    return {"token": auth.create_token(user.id, "mcp"), "expires_in_days": auth.TOKEN_LIFETIME["mcp"] // auth.DAY}


@router.post("/eval/token", dependencies=[rate_limit("eval", 120)])
def eval_token(body: EvalProfileIn):
    """Required contract: a fresh user with this profile, and a token that works at /mcp."""
    user = auth.create_user(None, None, body.model_dump())
    return {"token": auth.create_token(user.id, "eval")}


# ---------- catalogue, cart, orders ----------


@router.get("/restaurants")
def restaurants(
    user: CurrentUser,
    q: str = "",
    cuisine: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    sort_by: Literal["best", "price", "eta", "rating"] = "best",
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
):
    return catalog.search(
        user,
        q,
        cuisine,
        veg_only=veg_only,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        sort_by=sort_by,
        limit=limit,
    )


@router.get("/restaurants/{restaurant_id}/menu")
def restaurant_menu(restaurant_id: str, user: CurrentUser):
    return catalog.menu(user, restaurant_id)


@router.get("/suggestions")
def suggestions(user: CurrentUser):
    return {**catalog.suggestions(user), "usual": orders.usual(user)}


class CartIn(BaseModel):
    dish_id: str
    quantity: int = 1
    mode: Literal["add", "set"] = "add"
    replace_cart: bool = False


@router.get("/cart")
def cart(user: CurrentUser):
    return orders.view_cart(user)


@router.post("/cart/items")
def cart_add(body: CartIn, user: CurrentUser):
    return orders.add_to_cart(user, body.dish_id, body.quantity, body.mode, body.replace_cart)


@router.delete("/cart", status_code=204)
def cart_clear(user: CurrentUser):
    orders.clear_cart(user)


class PlaceIn(BaseModel):
    confirmation_id: str


@router.post("/orders/preview")
def order_preview(user: CurrentUser):
    return orders.preview_order(user)


@router.post("/orders", status_code=201)
def order_place(body: PlaceIn, user: CurrentUser):
    return orders.place_order(user, body.confirmation_id)


@router.get("/orders")
def order_list(user: CurrentUser):
    return orders.list_orders(user)


@router.get("/orders/{order_id}")
def order_read(order_id: str, user: CurrentUser):
    return orders.track_order(user, order_id)


@router.post("/orders/{order_id}/cancel")
def order_cancel(order_id: str, user: CurrentUser):
    return orders.cancel_order(user, order_id)


@router.get("/orders/{order_id}/events")
async def order_events(order_id: str, user: CurrentUser):
    """Server-sent events: one message per status change, until the order is finished."""
    first = await run_in_threadpool(orders.track_order, user, order_id)

    async def stream():
        order, last = first, None
        while True:
            if order["status"] != last:
                last = order["status"]
                yield sse(order)
            else:
                yield ": keep-alive\n\n"
            if last in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(2)
            order = await run_in_threadpool(orders.track_order, user, order_id)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


# ---------- Genie ----------


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    session_id: str | None = None


@router.post("/chat", dependencies=[rate_limit("chat", 30)])
async def chat(body: ChatIn, user: CurrentUser, token: Annotated[str, Depends(get_token)]):
    """Streams the turn as server-sent events: tool_call, tool_result, text, cart, preview, order, done."""
    session = await run_in_threadpool(agent.load_session, user.id, body.session_id)

    async def stream():
        async for event in agent.run_turn(user, token, session, body.message):
            yield sse(event)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)
