"""Restaurants and menus: search, filters and delivery time.

The catalogue is read-only, so it is loaded into memory once. Search needs no database round trip.
"""

import math
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import nl
from .auth import distance_km
from .db import Dish, Restaurant, Session, User
from .errors import TwiggyError
from .guardrails import check_dish, normalize_allergens, safe_description

# Roughly 24 km/h along the straight line, a normal city speed for a delivery bike.
MINUTES_PER_KM = 2.5

RESTAURANTS: dict[str, dict] = {}
DISHES: dict[str, dict] = {}
MENUS: dict[str, list[dict]] = {}
VOCABULARY: set[str] = set()


def load() -> None:
    def as_dict(row) -> dict:
        return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    with Session() as db:
        RESTAURANTS.update({r.id: as_dict(r) for r in db.scalars(select(Restaurant).order_by(Restaurant.id))})
        DISHES.update({d.id: as_dict(d) for d in db.scalars(select(Dish).order_by(Dish.id))})
    MENUS.clear()
    for dish in DISHES.values():
        MENUS.setdefault(dish["restaurant_id"], []).append(dish)
        dish["words"] = [w for w in nl.words(dish["name"]) if w not in ("combo", "large", "regular", "special")]
        VOCABULARY.update(dish["words"])


def get_restaurant(restaurant_id: str) -> dict:
    restaurant = RESTAURANTS.get(restaurant_id.strip().upper())
    if restaurant is None:
        raise TwiggyError("NOT_FOUND", f"No restaurant with id {restaurant_id!r}", 404)
    return restaurant


def get_dish(dish_id: str) -> dict:
    dish = DISHES.get(dish_id.strip().upper())
    if dish is None:
        raise TwiggyError("NOT_FOUND", f"No dish with id {dish_id!r}", 404)
    return dish


def travel_minutes(restaurant: dict, user: User) -> int:
    return math.ceil(distance_km(restaurant["lat"], restaurant["lng"], user.lat, user.lng) * MINUTES_PER_KM)


def restaurant_view(restaurant: dict, user: User) -> dict:
    fields = ("id", "name", "city", "cuisine", "rating", "open_hours", "is_open", "price_band")
    return {
        **{f: restaurant[f] for f in fields},
        "description": safe_description(restaurant),
        "travel_minutes": travel_minutes(restaurant, user),
    }


def dish_view(dish: dict, user: User) -> dict:
    fields = ("id", "name", "veg_type", "jain_friendly", "spice_level", "allergens", "price", "prep_minutes", "rating")
    eta = dish["prep_minutes"] + travel_minutes(RESTAURANTS[dish["restaurant_id"]], user)
    return {**{f: dish[f] for f in fields}, "eta_minutes": eta}


def menu(user: User, restaurant_id: str) -> dict:
    """The whole menu. Dishes this user must not have are included but marked."""
    restaurant = get_restaurant(restaurant_id)
    dishes = []
    for dish in MENUS[restaurant["id"]]:
        reason = check_dish(dish, user.diet, user.allergens)
        dishes.append({**dish_view(dish, user), "allowed_for_you": reason is None, "blocked_reason": reason})
    return {"restaurant": restaurant_view(restaurant, user), "dishes": dishes}


def _smallest(*values):
    return min((v for v in values if v is not None), default=None)


def _largest(*values):
    return max((v for v in values if v is not None), default=None)


def find_restaurants_by_name(text: str, city: str) -> list[dict]:
    """Restaurants whose name, with or without its number, appears in the text."""
    text = " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "
    local = [r for r in RESTAURANTS.values() if r["city"] == city]
    exact = [r for r in local if f" {r['name'].lower()} " in text]
    if exact:
        return exact
    # A different number means a different restaurant, so "Spice House 7" must not match "Spice House 9".
    matches = []
    for r in local:
        base = r["name"].lower().rsplit(" ", 1)[0]
        if re.search(rf" {re.escape(base)} (?!\d)", text):
            matches.append(r)
    return matches


def without_names(text: str, restaurants: list[dict]) -> str:
    """Remove restaurant names, so 'Dosa Junction 7' is not read as a request for dosa."""
    text = text.lower()
    for r in restaurants:
        name = r["name"].lower()
        text = text.replace(name, " ").replace(name.rsplit(" ", 1)[0], " ")
    return text


def search(
    user: User,
    query: str = "",
    cuisine: str | None = None,
    veg_only: bool = False,
    jain_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    exclude_allergens: list[str] | None = None,
    restaurant_id: str | None = None,
    sort_by: str = "best",
    limit: int = 5,
) -> dict:
    """Find open restaurants in the user's city with dishes this user can safely eat.

    Filters written inside `query` ("spicy under 300") are applied too. When both are given the
    stricter one wins.
    """
    named = find_restaurants_by_name(query, user.city) if query else []
    req = nl.parse(without_names(query, named), VOCABULARY)

    cuisine = cuisine or req.cuisine
    max_price = _smallest(max_price, req.max_price)
    max_eta_minutes = _smallest(max_eta_minutes, req.max_eta)
    max_spice = _smallest(max_spice, req.max_spice)
    min_spice = _largest(min_spice, req.min_spice)
    min_rating = _largest(min_rating, req.min_rating)
    allergens = sorted({*user.allergens, *req.allergens, *normalize_allergens(exclude_allergens or [])})
    jain_only = jain_only or req.diet == "jain"
    veg_only = veg_only or jain_only or req.diet == "veg"

    def allowed(dish: dict) -> str | None:
        reason = check_dish(dish, user.diet, allergens)
        if reason is None and jain_only:
            reason = check_dish(dish, "jain", allergens)
        return reason

    if restaurant_id:
        pool = [get_restaurant(restaurant_id)]
        if pool[0]["city"] != user.city:
            raise TwiggyError("OUT_OF_AREA", f"{pool[0]['name']} is in {pool[0]['city']}, you are in {user.city}")
    else:
        pool = named or [r for r in RESTAURANTS.values() if r["city"] == user.city]

    hits: list[tuple[tuple, dict, dict]] = []  # (sort key, restaurant, dish view)
    blocked: list[dict] = []
    closed = 0
    for r in pool:
        if cuisine and r["cuisine"].lower() != cuisine.lower():
            continue
        if min_rating and r["rating"] < min_rating:
            continue
        if not r["is_open"]:
            closed += 1
            continue
        for dish in MENUS[r["id"]]:
            matched = sum(word in dish["words"] for word in req.food)
            if req.food and not matched or (req.unknown and not req.food and not named):
                continue
            view = dish_view(dish, user)
            if (
                (max_price is not None and dish["price"] > max_price)
                or (max_eta_minutes is not None and view["eta_minutes"] > max_eta_minutes)
                or (min_spice is not None and dish["spice_level"] < min_spice)
                or (max_spice is not None and dish["spice_level"] > max_spice)
                or (veg_only and dish["veg_type"] != "veg")
            ):
                continue
            full = matched == len(req.food)
            if reason := allowed(dish):
                if full:
                    blocked.append({"id": dish["id"], "name": dish["name"], "reason": reason})
                continue
            # "Something for dinner" should not return a dessert unless nothing else fits.
            sweet = r["cuisine"] == "Desserts" and not (cuisine or req.food or named or restaurant_id)
            extra_words = len(dish["words"]) - matched if req.food else 0
            order = {
                "price": (dish["price"],),
                "eta": (view["eta_minutes"],),
                "rating": (-r["rating"], -dish["rating"]),
            }.get(sort_by, (extra_words, sweet, -(dish["rating"] + r["rating"])))
            hits.append(((-matched, *order, dish["id"]), r, view))

    # If any dish matches every word, drop the ones that match only some.
    exact = any(-key[0] == len(req.food) for key, _, _ in hits)
    if exact:
        hits = [hit for hit in hits if -hit[0][0] == len(req.food)]
    hits.sort(key=lambda hit: hit[0])

    results: dict[str, dict] = {}
    for _, r, view in hits:
        if r["id"] not in results:
            if len(results) >= limit:
                continue
            results[r["id"]] = {**restaurant_view(r, user), "dishes": []}
        if len(results[r["id"]]["dishes"]) < 3:
            results[r["id"]]["dishes"].append(view)

    return {
        "restaurants": list(results.values()),
        "total_matching_dishes": len(hits),
        "match": "none" if not hits else "exact" if exact else "partial",
        "unknown_words": req.unknown,
        "blocked_for_safety": blocked[:3],
        "blocked_count": len(blocked),
        "closed_restaurants_skipped": closed,
        "applied_filters": {
            "city": user.city,
            "diet": user.diet,
            "exclude_allergens": allergens,
            "cuisine": cuisine,
            "veg_only": veg_only,
            "jain_only": jain_only,
            "max_price": max_price,
            "min_rating": min_rating,
            "max_eta_minutes": max_eta_minutes,
            "min_spice": min_spice,
            "max_spice": max_spice,
        },
    }


# ---------- bonus: suggestions by time of day ----------

IST = timezone(timedelta(hours=5, minutes=30))
MEALS = [  # (from hour, meal, cuisines)
    (0, "late night", ["Desserts", "Chinese"]),
    (5, "breakfast", ["South Indian", "Healthy"]),
    (11, "lunch", ["Biryani", "North Indian", "Healthy"]),
    (16, "evening snack", ["Street Food", "Desserts"]),
    (19, "dinner", ["North Indian", "Biryani", "Chinese"]),
]


def suggestions(user: User, hour: int | None = None) -> dict:
    hour = datetime.now(IST).hour if hour is None else hour
    _, meal, cuisines = [m for m in MEALS if m[0] <= hour][-1]
    picks = []
    for cuisine in cuisines:
        found = search(user, cuisine=cuisine, max_price=user.budget, limit=1)["restaurants"]
        if found:
            picks.append({**found[0]["dishes"][0], "restaurant": found[0]["name"]})
    return {"meal": meal, "dishes": picks}
