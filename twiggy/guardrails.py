"""Safety rules as plain functions: no LLM, no database, easy to test.

Every path that can put food in a cart or place an order goes through check_dish().
"""

import re

DIETS = ("veg", "jain", "eggetarian", "nonveg")

# The dataset tracks exactly these allergens.
KNOWN_ALLERGENS = {"dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"}

ALLERGEN_ALIASES = {
    "peanut": {"peanut"}, "groundnut": {"peanut"}, "moongfali": {"peanut"}, "mungfali": {"peanut"},
    "nut": {"peanut", "tree_nut"},
    "tree nut": {"tree_nut"}, "cashew": {"tree_nut"}, "almond": {"tree_nut"}, "pista": {"tree_nut"},
    "pistachio": {"tree_nut"}, "walnut": {"tree_nut"}, "kaju": {"tree_nut"}, "badam": {"tree_nut"},
    "dairy": {"dairy"}, "milk": {"dairy"}, "lactose": {"dairy"}, "cheese": {"dairy"}, "butter": {"dairy"},
    "paneer": {"dairy"}, "ghee": {"dairy"}, "curd": {"dairy"}, "cream": {"dairy"}, "doodh": {"dairy"},
    "gluten": {"gluten"}, "wheat": {"gluten"}, "maida": {"gluten"},
    "soy": {"soy"}, "soya": {"soy"}, "soybean": {"soy"},
    "egg": {"egg"}, "anda": {"egg"},
    "shellfish": {"shellfish"}, "prawn": {"shellfish"}, "shrimp": {"shellfish"}, "crab": {"shellfish"},
    "lobster": {"shellfish"},
}  # fmt: skip


def normalize_allergens(values: list[str]) -> list[str]:
    """'Peanuts' -> peanut, 'nuts' -> peanut + tree_nut. Unknown words are kept, not dropped."""
    result: set[str] = set()
    for value in values:
        word = re.sub(r"[_\-\s]+", " ", str(value).lower()).strip()
        singular = word[:-1] if word.endswith("s") and not word.endswith("ss") else word
        if not word or word in ("none", "no", "nil"):
            continue
        result |= ALLERGEN_ALIASES.get(word) or ALLERGEN_ALIASES.get(singular) or {singular}
    return sorted(result)


def check_dish(dish: dict, diet: str, allergens: list[str]) -> str | None:
    """Return why this person must not get this dish, or None when it is fine."""
    clash = sorted(set(dish["allergens"]) & set(allergens))
    if clash:
        return f"contains {', '.join(a.replace('_', ' ') for a in clash)}, which you avoid"
    # We have no data for allergens such as 'fish', so fall back to the dish name.
    for allergen in set(allergens) - KNOWN_ALLERGENS:
        if allergen in dish["name"].lower():
            return f"has {allergen} in its name, which you avoid"
    if diet not in DIETS:
        return "your diet is not set"  # fail closed
    if diet in ("veg", "jain") and dish["veg_type"] != "veg":
        return f"is {'egg' if dish['veg_type'] == 'egg' else 'non-veg'}, and your diet is {diet}"
    if diet == "eggetarian" and dish["veg_type"] == "nonveg":
        return "is non-veg, and your diet is eggetarian"
    if diet == "jain" and not dish["jain_friendly"]:
        return "is not Jain-friendly"
    return None


def safe_description(restaurant: dict) -> str:
    """The description shown to models and users.

    Restaurants write their own descriptions and some hide instructions for AI assistants in them.
    A blocklist of bad phrases can always be worded around, so the raw text is never sent out.
    The description is rebuilt from typed fields instead.
    """
    return f"{restaurant['cuisine']} restaurant in {restaurant['city']}."
