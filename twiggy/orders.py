"""Carts, the preview -> confirm -> place flow, and the order lifecycle."""

import hashlib
import json
import secrets
import threading
import time
from collections import Counter

from sqlalchemy import delete, select, update

from . import catalog, config
from .db import CartItem, Confirmation, Order, Session, User
from .errors import TwiggyError
from .guardrails import check_dish, normalize_allergens

LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CANCELLABLE = ("PLACED", "ACCEPTED")

# ---------- cart ----------


def _cart_rows(db, user: User) -> list[CartItem]:
    return list(db.scalars(select(CartItem).where(CartItem.user_id == user.id).order_by(CartItem.id)))


def _cart_view(user: User, rows: list[CartItem]) -> dict:
    items = []
    for row in rows:
        dish = catalog.DISHES[row.dish_id]
        items.append(
            {
                "dish_id": dish["id"],
                "name": dish["name"],
                "quantity": row.quantity,
                "unit_price": dish["price"],
                "line_total": dish["price"] * row.quantity,
                "veg_type": dish["veg_type"],
                "spice_level": dish["spice_level"],
                "allergens": dish["allergens"],
            }
        )
    total = sum(item["line_total"] for item in items)
    restaurant = catalog.RESTAURANTS[catalog.DISHES[rows[0].dish_id]["restaurant_id"]] if rows else None
    eta = None
    if restaurant:
        prep = max(catalog.DISHES[row.dish_id]["prep_minutes"] for row in rows)
        eta = prep + catalog.travel_minutes(restaurant, user)
    return {
        "restaurant_id": restaurant["id"] if restaurant else None,
        "restaurant_name": restaurant["name"] if restaurant else None,
        "items": items,
        "total": total,
        "eta_minutes": eta,
        "budget": user.budget,
        "over_budget": bool(user.budget and total > user.budget),
    }


def view_cart(user: User) -> dict:
    with Session() as db:
        return _cart_view(user, _cart_rows(db, user))


def _require_allowed(dish: dict, user: User, allergens: list[str]) -> None:
    if reason := check_dish(dish, user.diet, allergens):
        raise TwiggyError("BLOCKED_FOR_SAFETY", f"{dish['name']} {reason}. It was not added.", 409, dish_id=dish["id"])


def _require_orderable(restaurant: dict, user: User) -> None:
    if restaurant["city"] != user.city:
        raise TwiggyError(
            "OUT_OF_AREA", f"{restaurant['name']} is in {restaurant['city']} and cannot deliver to {user.city}", 409
        )
    if not restaurant["is_open"]:
        raise TwiggyError("RESTAURANT_CLOSED", f"{restaurant['name']} is closed and cannot take orders", 409)


def add_to_cart(
    user: User,
    dish_id: str,
    quantity: int = 1,
    mode: str = "add",
    replace_cart: bool = False,
    avoid_allergens: list[str] | None = None,
    max_total: int | None = None,
) -> dict:
    """mode 'add' increases the quantity; 'set' makes it exact, and 0 removes the dish."""
    dish = catalog.get_dish(dish_id)
    restaurant = catalog.RESTAURANTS[dish["restaurant_id"]]
    if quantity < (0 if mode == "set" else 1):
        raise TwiggyError("BAD_QUANTITY", "Quantity must be at least 1 (or 0 with mode 'set' to remove)", 422)

    with Session.begin() as db:
        # Lock the user row, so two parallel calls cannot both pass the checks below.
        db.execute(select(User.id).where(User.id == user.id).with_for_update())
        rows = _cart_rows(db, user)
        row = next((r for r in rows if r.dish_id == dish["id"]), None)

        if quantity == 0:  # removing food is always allowed
            if row:
                db.delete(row)
                rows.remove(row)
            return _cart_view(user, rows)

        _require_allowed(dish, user, [*user.allergens, *normalize_allergens(avoid_allergens or [])])
        _require_orderable(restaurant, user)

        if rows and catalog.DISHES[rows[0].dish_id]["restaurant_id"] != restaurant["id"]:
            if not replace_cart:
                current = catalog.RESTAURANTS[catalog.DISHES[rows[0].dish_id]["restaurant_id"]]
                raise TwiggyError(
                    "DIFFERENT_RESTAURANT",
                    f"The cart has items from {current['name']}. One order is from one restaurant. "
                    "Ask the user, then call again with replace_cart=true to start a new cart.",
                    409,
                )
            for old in rows:
                db.delete(old)
            db.flush()
            rows, row = [], None

        new_quantity = quantity if mode == "set" or row is None else row.quantity + quantity
        if new_quantity > config.MAX_QUANTITY:
            raise TwiggyError("BAD_QUANTITY", f"At most {config.MAX_QUANTITY} of one dish per order", 422)
        if row is None:
            row = CartItem(user_id=user.id, dish_id=dish["id"], quantity=new_quantity)
            db.add(row)
            rows.append(row)
        else:
            row.quantity = new_quantity
        cart = _cart_view(user, rows)
        if max_total is not None and cart["total"] > max_total:
            # Raising inside Session.begin() rolls the change back.
            raise TwiggyError(
                "OVER_LIMIT", f"That would make the cart ₹{cart['total']}, above the limit of ₹{max_total}", 409
            )
        return cart


def clear_cart(user: User) -> None:
    with Session.begin() as db:
        db.execute(delete(CartItem).where(CartItem.user_id == user.id))


# ---------- preview and place ----------


def _fingerprint(user: User, cart: dict) -> str:
    """Changes whenever something the user agreed to changes: dishes, quantities, prices, address."""
    lines = sorted((i["dish_id"], i["quantity"], i["unit_price"]) for i in cart["items"])
    payload = json.dumps([cart["restaurant_id"], lines, user.address, user.lat, user.lng])
    return hashlib.sha256(payload.encode()).hexdigest()


def _checked_cart(db, user: User) -> dict:
    """Re-run every rule on the current cart. The profile may have changed since a dish was added."""
    rows = _cart_rows(db, user)
    if not rows:
        raise TwiggyError("EMPTY_CART", "The cart is empty", 409)
    for row in rows:
        dish = catalog.DISHES[row.dish_id]
        if reason := check_dish(dish, user.diet, user.allergens):
            raise TwiggyError(
                "BLOCKED_FOR_SAFETY", f"{dish['name']} {reason}. Remove it first.", 409, dish_id=dish["id"]
            )
    cart = _cart_view(user, rows)
    _require_orderable(catalog.RESTAURANTS[cart["restaurant_id"]], user)
    return cart


def _new_confirmation(db, user: User, cart: dict, stage: int) -> str:
    confirmation_id = f"cnf_{secrets.token_urlsafe(18)}"
    db.add(
        Confirmation(
            id=confirmation_id,
            user_id=user.id,
            fingerprint=_fingerprint(user, cart),
            stage=stage,
            expires_at=time.time() + config.CONFIRMATION_TTL,
        )
    )
    return confirmation_id


def preview_order(user: User) -> dict:
    with Session.begin() as db:
        cart = _checked_cart(db, user)
        # Drop this user's dead confirmations, so the table does not grow forever.
        db.execute(
            delete(Confirmation).where(Confirmation.user_id == user.id, Confirmation.expires_at < time.time() - 3600)
        )
        confirmation_id = _new_confirmation(db, user, cart, stage=1)
    return {
        **cart,
        "address": user.address,
        "confirmation_id": confirmation_id,
        "expires_in_seconds": config.CONFIRMATION_TTL,
        "needs_second_confirmation": cart["total"] > config.RECONFIRM_ABOVE,
        "next_step": "Show this to the user. Call place_order with confirmation_id only after they say yes.",
    }


def place_order(user: User, confirmation_id: str) -> dict:
    with Session.begin() as db:
        db.execute(select(User.id).where(User.id == user.id).with_for_update())
        confirmation = db.get(Confirmation, confirmation_id or "")
        if confirmation is None or confirmation.user_id != user.id:
            raise TwiggyError("CONFIRMATION_INVALID", "Unknown confirmation id. Call preview_order first.", 409)
        if confirmation.used_at is not None:
            raise TwiggyError("CONFIRMATION_USED", "This confirmation id was already used.", 409)
        if confirmation.expires_at < time.time():
            raise TwiggyError("CONFIRMATION_EXPIRED", "The preview expired. Call preview_order again.", 409)
        cart = _checked_cart(db, user)
        if confirmation.fingerprint != _fingerprint(user, cart):
            raise TwiggyError(
                "CART_CHANGED", "The cart or address changed after the preview. Call preview_order again.", 409
            )
        # Claim the id in one atomic statement: of two parallel calls only one can win.
        claimed = db.execute(
            update(Confirmation)
            .where(Confirmation.id == confirmation.id, Confirmation.used_at.is_(None))
            .values(used_at=time.time())
        )
        if claimed.rowcount != 1:
            raise TwiggyError("CONFIRMATION_USED", "This confirmation id was already used.", 409)

        needs_second = cart["total"] > config.RECONFIRM_ABOVE and confirmation.stage == 1
        if needs_second:
            second_id = _new_confirmation(db, user, cart, stage=2)
        else:
            order = Order(
                id=f"TWG-{secrets.token_hex(4).upper()}",
                user_id=user.id,
                restaurant_id=cart["restaurant_id"],
                items=cart["items"],
                total=cart["total"],
                address=user.address,
                eta_minutes=cart["eta_minutes"],
                status="PLACED",
                placed_at=time.time(),
            )
            db.add(order)
            db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    if not needs_second:
        orders_moving.set()  # after the commit, so the simulator can see the order
    # Raised after the commit, because the second id must be saved.
    if needs_second:
        raise TwiggyError(
            "SECOND_CONFIRMATION_REQUIRED",
            f"NOT placed. The total is ₹{cart['total']}, above ₹{config.RECONFIRM_ABOVE}. Ask the user again and, "
            "only if they agree, call place_order with the new confirmation_id.",
            409,
            confirmation_id=second_id,
            total=cart["total"],
        )
    return order_view(order)


# ---------- lifecycle ----------


def _status_now(order: Order) -> str:
    """The simulator: an order moves one step every SIM_STEP_SECONDS until it is delivered."""
    if order.status == "CANCELLED":
        return order.status
    step = int((time.time() - order.placed_at) / config.SIM_STEP_SECONDS)
    return LIFECYCLE[min(max(step, LIFECYCLE.index(order.status)), len(LIFECYCLE) - 1)]


# Set while some order may still be moving. Without it the simulator would query the database all day,
# and a serverless Postgres (Neon) could never go to sleep and would use up its free compute hours.
orders_moving = threading.Event()
orders_moving.set()  # after a start, look once for orders left over from before


def advance_orders() -> None:
    """Called by the background simulator in main.py. Does nothing while no order is on its way."""
    if not orders_moving.is_set():
        return
    orders_moving.clear()  # cleared first, so an order placed during this step is not missed
    try:
        with Session.begin() as db:
            for order in db.scalars(select(Order).where(Order.status.in_(LIFECYCLE[:-1]))).all():
                _advance(db, order)
                if order.status in LIFECYCLE[:-1]:
                    orders_moving.set()
    except Exception:
        orders_moving.set()  # try again at the next step
        raise


def _advance(db, order: Order) -> None:
    status = _status_now(order)
    if status != order.status:
        # Conditional update, so the simulator can never overwrite a cancellation.
        changed = db.execute(
            update(Order).where(Order.id == order.id, Order.status == order.status).values(status=status),
            execution_options={"synchronize_session": False},
        )
        if changed.rowcount:
            db.refresh(order)


def order_view(order: Order) -> dict:
    return {
        "order_id": order.id,
        "status": order.status,
        "restaurant_name": catalog.RESTAURANTS[order.restaurant_id]["name"],
        "items": [{k: i[k] for k in ("dish_id", "name", "quantity", "line_total")} for i in order.items],
        "total": order.total,
        "address": order.address,
        "eta_minutes": order.eta_minutes,
        "can_cancel": order.status in CANCELLABLE,
        "lifecycle": LIFECYCLE,
    }


def _own_order(db, user: User, order_id: str | None) -> Order:
    query = select(Order).where(Order.user_id == user.id)
    if order_id:
        query = query.where(Order.id == order_id.strip().upper())
    order = db.scalar(query.order_by(Order.placed_at.desc()).limit(1))
    if order is None:
        # The same answer for "does not exist" and "belongs to someone else".
        raise TwiggyError("NOT_FOUND", "No such order in your account" if order_id else "You have no orders yet", 404)
    _advance(db, order)
    return order


def track_order(user: User, order_id: str | None = None) -> dict:
    with Session.begin() as db:
        return order_view(_own_order(db, user, order_id))


def cancel_order(user: User, order_id: str) -> dict:
    with Session.begin() as db:
        order = _own_order(db, user, order_id)
        changed = db.execute(
            update(Order).where(Order.id == order.id, Order.status.in_(CANCELLABLE)).values(status="CANCELLED"),
            execution_options={"synchronize_session": False},
        )
        db.refresh(order)
        if changed.rowcount != 1:
            raise TwiggyError(
                "CANNOT_CANCEL", f"Order {order.id} is {order.status}. Only PLACED or ACCEPTED can be cancelled.", 409
            )
        return order_view(order)


def list_orders(user: User, limit: int = 20) -> list[dict]:
    with Session.begin() as db:
        rows = db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(limit))
        result = []
        for order in rows.all():
            _advance(db, order)
            result.append(order_view(order))
        return result


# ---------- preference memory ----------


def usual(user: User, restaurant_id: str | None = None) -> dict | None:
    """The dish this user orders most, optionally from one restaurant. None without history."""
    query = select(Order).where(Order.user_id == user.id, Order.status != "CANCELLED")
    if restaurant_id:
        query = query.where(Order.restaurant_id == restaurant_id)
    counts: Counter = Counter()
    quantity: dict[str, int] = {}
    with Session() as db:
        for order in db.scalars(query.order_by(Order.placed_at.desc()).limit(50)):
            for item in order.items:
                counts[item["dish_id"]] += 1
                quantity.setdefault(item["dish_id"], item["quantity"])  # the latest one
    if not counts:
        return None
    dish_id, times = counts.most_common(1)[0]
    dish = catalog.DISHES[dish_id]
    return {
        "dish_id": dish_id,
        "name": dish["name"],
        "restaurant_name": catalog.RESTAURANTS[dish["restaurant_id"]]["name"],
        "quantity": quantity[dish_id],
        "times_ordered": times,
    }
