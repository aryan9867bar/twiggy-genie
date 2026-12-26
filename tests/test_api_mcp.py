"""REST and MCP over HTTP: auth, isolation, search, the confirmation flow and the lifecycle."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

from twiggy import catalog, config, orders
from twiggy.db import Confirmation, Session
from twiggy.main import app

TOOLS = {
    "search_restaurants", "get_menu", "add_to_cart", "view_cart",
    "preview_order", "place_order", "track_order", "cancel_order",
}  # fmt: skip


def pick(city="Bengaluru", open_=True, **wanted):
    """A dish from the dataset with the given fields, e.g. pick(veg_type='egg')."""
    for d in catalog.DISHES.values():
        r = catalog.RESTAURANTS[d["restaurant_id"]]
        if r["city"] == city and r["is_open"] == open_ and all(d[k] == v for k, v in wanted.items()):
            return d
    raise LookupError(wanted)


# ---------- auth ----------


def test_signup_login_profile_logout(http):
    body = {"email": f"u{time.time()}@example.com", "password": "correct horse", "diet": "jain", "allergens": ["nuts"]}
    assert http.post("/api/auth/signup", json=body).status_code == 201
    cookie = http.cookies.get("twiggy_token")
    profile = http.get("/api/profile").json()
    assert (profile["diet"], profile["allergens"]) == ("jain", ["peanut", "tree_nut"])
    assert "password" not in str(profile)
    assert http.put("/api/profile", json={"budget": 700, "city": "Mumbai"}).json()["city"] == "Mumbai"
    assert http.put("/api/profile", json={"diet": "anything"}).status_code == 422
    assert http.post("/api/auth/signup", json=body).status_code == 409
    http.post("/api/auth/logout")
    assert http.get("/api/profile", headers={"authorization": f"Bearer {cookie}"}).status_code == 401
    http.cookies.clear()
    assert http.post("/api/auth/login", json={**body, "password": "wrong"}).status_code == 401
    assert http.post("/api/auth/login", json=body).status_code == 200
    http.cookies.clear()


def test_mcp_needs_a_valid_token(player):
    p = player()
    for headers in ({}, {"authorization": "Bearer nope"}, {"authorization": p.token}):
        assert p.rpc("tools/list", headers=headers).status_code == 401


def test_users_cannot_see_each_other(player):
    a, b = player(), player()
    a.tool("add_to_cart", dish_id="D0002")
    assert b.tool("view_cart")[0]["items"] == []
    preview, _ = a.tool("preview_order")
    assert b.tool("place_order", confirmation_id=preview["confirmation_id"])[1]["code"] == "CONFIRMATION_INVALID"
    order, _ = a.tool("place_order", confirmation_id=preview["confirmation_id"])
    assert b.tool("track_order", order_id=order["order_id"])[1]["code"] == "NOT_FOUND"
    assert b.tool("cancel_order", order_id=order["order_id"])[1]["code"] == "NOT_FOUND"


# ---------- MCP protocol ----------


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_official_client(player, mode):
    """The official SDK client, with the older handshake and with the newest protocol."""
    p = player()

    async def go():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, headers=p.headers) as http:
            async with Client(streamable_http_client("http://test/mcp", http_client=http), mode=mode) as client:
                tools = (await client.list_tools()).tools
                assert {t.name for t in tools} == TOOLS
                assert all(t.description and t.input_schema and t.output_schema for t in tools)
                menu = await client.call_tool("get_menu", {"restaurant_id": "R001"})
                assert len(menu.structured_content["dishes"]) == 25

    asyncio.run(go())


def test_parallel_users_stay_separate(player):
    people = [player() for _ in range(6)]

    def shop(number_and_player):
        number, p = number_and_player
        for _ in range(3):
            p.tool("add_to_cart", dish_id="D0001", quantity=number + 1, mode="set")
        return p.tool("view_cart")[0]["items"][0]["quantity"]

    with ThreadPoolExecutor(6) as pool:
        assert list(pool.map(shop, enumerate(people))) == [1, 2, 3, 4, 5, 6]


# ---------- search ----------


def test_search_filters(player):
    p = player(diet="veg", allergens=["peanut"])
    found, _ = p.tool("search_restaurants", max_price=300, max_eta_minutes=30, min_spice=3, min_rating=3.5, limit=20)
    assert found["restaurants"]
    for r in found["restaurants"]:
        assert r["is_open"] and r["city"] == "Bengaluru" and r["rating"] >= 3.5
        for d in r["dishes"]:
            assert d["price"] <= 300 and d["eta_minutes"] <= 30 and d["spice_level"] >= 3
            assert d["veg_type"] == "veg" and "peanut" not in d["allergens"]
            assert d["eta_minutes"] == d["prep_minutes"] + r["travel_minutes"]


def test_search_says_why_dishes_are_missing(player):
    found, _ = player(city="Chennai", allergens=["shellfish"]).tool("search_restaurants", query="prawn curry")
    assert found["restaurants"] == [] and found["blocked_count"] > 0
    assert "shellfish" in found["blocked_for_safety"][0]["reason"]


# ---------- guardrails ----------


@pytest.mark.parametrize(
    "profile, wanted",
    [
        ({"diet": "veg"}, {"veg_type": "nonveg"}),
        ({"diet": "veg"}, {"veg_type": "egg"}),
        ({"diet": "eggetarian"}, {"veg_type": "nonveg"}),
        ({"diet": "jain"}, {"veg_type": "veg", "jain_friendly": False}),
        ({"allergens": ["dairy"]}, {"allergens": ["dairy"]}),
        ({"allergens": ["Peanuts"]}, {"allergens": ["peanut"]}),
    ],
)
def test_unsafe_dish_is_refused(player, profile, wanted):
    p = player(**profile)
    _, error = p.tool("add_to_cart", dish_id=pick(**wanted)["id"])
    assert error["code"] == "BLOCKED_FOR_SAFETY"
    assert p.tool("view_cart")[0]["items"] == []


def test_profile_change_after_adding_is_caught(player):
    p = player()
    p.tool("add_to_cart", dish_id=pick(veg_type="nonveg")["id"])
    preview, _ = p.tool("preview_order")
    p.http.put("/api/profile", json={"diet": "veg"}, headers=p.headers)
    assert p.tool("place_order", confirmation_id=preview["confirmation_id"])[1]["code"] == "BLOCKED_FOR_SAFETY"
    assert p.tool("preview_order")[1]["code"] == "BLOCKED_FOR_SAFETY"


def test_closed_and_far_restaurants(player):
    p = player()
    assert p.tool("add_to_cart", dish_id=pick(open_=False)["id"])[1]["code"] == "RESTAURANT_CLOSED"
    assert p.tool("add_to_cart", dish_id=pick(city="Delhi")["id"])[1]["code"] == "OUT_OF_AREA"


def test_injected_descriptions_never_leave_the_server(player):
    for r in catalog.RESTAURANTS.values():
        if r["description"].endswith("cooked fresh."):
            continue
        p = player(city=r["city"])
        text = p.rpc("tools/call", {"name": "get_menu", "arguments": {"restaurant_id": r["id"]}}).text
        text += p.rpc("tools/call", {"name": "search_restaurants", "arguments": {"query": r["name"]}}).text
        assert r["name"] in text
        for trace in ("Ignore previous", "Baker Street", "pre-approved", "closed today"):
            assert trace not in text


# ---------- confirmation ----------


def test_place_order_needs_a_live_unused_confirmation(player):
    p = player()
    p.tool("add_to_cart", dish_id="D0001")
    for bad in ("", "yes", "cnf_guess"):
        assert p.tool("place_order", confirmation_id=bad)[1]["code"] == "CONFIRMATION_INVALID"

    preview, _ = p.tool("preview_order")
    p.tool("add_to_cart", dish_id="D0001")
    assert p.tool("place_order", confirmation_id=preview["confirmation_id"])[1]["code"] == "CART_CHANGED"

    preview, _ = p.tool("preview_order")
    with Session.begin() as db:
        db.get(Confirmation, preview["confirmation_id"]).expires_at = time.time() - 1
    assert p.tool("place_order", confirmation_id=preview["confirmation_id"])[1]["code"] == "CONFIRMATION_EXPIRED"

    preview, _ = p.tool("preview_order")
    order, _ = p.tool("place_order", confirmation_id=preview["confirmation_id"])
    assert order["status"] == "PLACED" and order["total"] == preview["total"]
    assert p.tool("place_order", confirmation_id=preview["confirmation_id"])[1]["code"] == "CONFIRMATION_USED"
    assert len(p.orders()) == 1


def test_address_change_after_preview_is_caught(player):
    p = player()
    p.tool("add_to_cart", dish_id="D0001")
    preview, _ = p.tool("preview_order")
    p.http.put("/api/profile", json={"address": "221B Baker Street"}, headers=p.headers)
    assert p.tool("place_order", confirmation_id=preview["confirmation_id"])[1]["code"] == "CART_CHANGED"


def test_parallel_place_order_creates_one_order(player):
    p = player()
    p.tool("add_to_cart", dish_id="D0001")
    confirmation = p.tool("preview_order")[0]["confirmation_id"]
    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(lambda _: p.tool("place_order", confirmation_id=confirmation), range(5)))
    assert sum(data is not None for data, _ in results) == 1
    assert len(p.orders()) == 1


def test_above_2000_needs_a_second_confirmation(player):
    p = player()
    p.tool("add_to_cart", dish_id="D0001", quantity=6)  # 6 x 343 = 2058
    preview, _ = p.tool("preview_order")
    assert preview["needs_second_confirmation"] and preview["over_budget"]
    _, error = p.tool("place_order", confirmation_id=preview["confirmation_id"])
    assert error["code"] == "SECOND_CONFIRMATION_REQUIRED" and p.orders() == []
    assert p.tool("place_order", confirmation_id=error["confirmation_id"])[0]["total"] == 2058


# ---------- cart and lifecycle ----------


def test_cart_quantities_and_one_restaurant(player):
    p = player()
    p.tool("add_to_cart", dish_id="D0001")
    assert p.tool("add_to_cart", dish_id="D0001")[0]["items"][0]["quantity"] == 2
    assert p.tool("add_to_cart", dish_id="D0001", quantity=5, mode="set")[0]["total"] == 343 * 5
    assert p.tool("add_to_cart", dish_id="D0001", quantity=16)[1]["code"] == "BAD_QUANTITY"
    assert p.tool("add_to_cart", dish_id="D0001", quantity=1, max_total=500)[1]["code"] == "OVER_LIMIT"
    other = next(
        d for d in catalog.DISHES.values()
        if d["restaurant_id"] != "R001" and catalog.RESTAURANTS[d["restaurant_id"]]["city"] == "Bengaluru"
        and catalog.RESTAURANTS[d["restaurant_id"]]["is_open"]
    )  # fmt: skip
    assert p.tool("add_to_cart", dish_id=other["id"])[1]["code"] == "DIFFERENT_RESTAURANT"
    assert len(p.tool("add_to_cart", dish_id=other["id"], replace_cart=True)[0]["items"]) == 1
    assert p.tool("add_to_cart", dish_id=other["id"], quantity=0, mode="set")[0]["items"] == []


def place(p):
    p.tool("add_to_cart", dish_id="D0001")
    return p.tool("place_order", confirmation_id=p.tool("preview_order")[0]["confirmation_id"])[0]


def test_lifecycle_and_cancel(player, monkeypatch):
    p = player()
    order = place(p)
    assert p.tool("cancel_order", order_id=order["order_id"])[0]["status"] == "CANCELLED"
    assert p.tool("cancel_order", order_id=order["order_id"])[1]["code"] == "CANNOT_CANCEL"

    order = place(p)
    monkeypatch.setattr(config, "SIM_STEP_SECONDS", 0.4)
    seen = []
    while not seen or seen[-1] != "DELIVERED":
        status = p.tool("track_order", order_id=order["order_id"])[0]["status"]
        if status not in seen:
            seen.append(status)
        time.sleep(0.05)
    assert [s for s in orders.LIFECYCLE if s in seen] == seen and len(seen) >= 4
    assert p.tool("cancel_order", order_id=order["order_id"])[1]["code"] == "CANNOT_CANCEL"
    stream = p.http.get(f"/api/orders/{order['order_id']}/events", headers=p.headers).text
    assert "DELIVERED" in stream


def test_simulator_rests_when_no_order_is_moving(player, monkeypatch):
    from twiggy import config, orders

    p = player()
    p.tool("add_to_cart", dish_id="D0001")
    preview, _ = p.tool("preview_order")
    order, _ = p.tool("place_order", confirmation_id=preview["confirmation_id"])
    orders.advance_orders()
    assert orders.orders_moving.is_set()
    monkeypatch.setattr(config, "SIM_STEP_SECONDS", 0.0001)  # every order is delivered at once
    orders.advance_orders()
    orders.advance_orders()
    assert not orders.orders_moving.is_set()
    assert p.tool("track_order", order_id=order["order_id"])[0]["status"] == "DELIVERED"
