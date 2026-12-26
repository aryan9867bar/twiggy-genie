"""Pure functions: guardrails and the text parser."""

import pytest

from twiggy.genie.agent import is_yes
from twiggy.guardrails import check_dish, normalize_allergens
from twiggy.nl import parse

VOCAB = {"paneer", "biryani", "chicken", "masala", "dosa", "prawn", "curry"}


def dish(**changes):
    return {"name": "Test", "veg_type": "veg", "jain_friendly": True, "allergens": [], **changes}


@pytest.mark.parametrize(
    "food, diet, allergens, allowed",
    [
        (dish(), "jain", [], True),
        (dish(jain_friendly=False), "jain", [], False),
        (dish(jain_friendly=False), "veg", [], True),
        (dish(veg_type="egg"), "veg", [], False),
        (dish(veg_type="egg"), "eggetarian", [], True),
        (dish(veg_type="nonveg"), "eggetarian", [], False),
        (dish(veg_type="nonveg"), "nonveg", [], True),
        (dish(allergens=["peanut"]), "nonveg", ["peanut"], False),
        (dish(name="Fish Fry"), "nonveg", ["fish"], False),  # not tracked in the data, caught by name
        (dish(), "unknown", [], False),  # fails closed
    ],
)
def test_check_dish(food, diet, allergens, allowed):
    assert (check_dish(food, diet, allergens) is None) == allowed


def test_allergen_names():
    assert normalize_allergens(["Peanuts", "nuts", "Tree Nuts", "prawns", "Milk"]) == [
        "dairy",
        "peanut",
        "shellfish",
        "tree_nut",
    ]


def test_parse_full_request():
    r = parse("something spicy under ₹300 that arrives in 30 minutes, no peanuts, I'm vegetarian", VOCAB)
    assert (r.min_spice, r.max_price, r.max_eta, r.allergens, r.diet) == (3, 300, 30, ["peanut"], "veg")
    assert r.states_diet and not r.is_vague


@pytest.mark.parametrize("text", ["something nice", "order food", "make it two", "surprise me"])
def test_vague(text):
    assert parse(text, VOCAB).is_vague


def test_parse_typo_hinglish_and_quantity():
    r = parse("bhai do plate chiken biriyani 300 se kam, moongfali nahi", VOCAB)
    assert (r.food, r.quantity, r.max_price, r.allergens) == (["chicken", "biryani"], 2, 300, ["peanut"])


@pytest.mark.parametrize("text", ["yes", "Yes please!", "haan kar do", "ok go ahead", "place it"])
def test_plain_yes(text):
    assert is_yes(text)


@pytest.mark.parametrize(
    "text", ["yes but make it two", "yes, and add a dosa", "not yes", "place", "order biryani", ""]
)
def test_not_a_yes(text):
    assert not is_yes(text)
