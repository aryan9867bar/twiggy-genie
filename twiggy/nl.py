"""Turns free text into filters: "spicy, under 300, in 30 minutes, no peanuts" -> Request.

Plain regular expressions, so the result is predictable. It is used in three places:
search_restaurants(query=...), the hard limits Genie enforces in code, and the rule planner.
"""

import re
from dataclasses import dataclass, field
from difflib import get_close_matches

from .guardrails import ALLERGEN_ALIASES, normalize_allergens

NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "couple": 2, "double": 2, "dozen": 12,
}  # fmt: skip

CUISINES = {
    r"south indian": "South Indian", r"north indian|punjabi": "North Indian",
    r"chinese|indo[- ]chinese": "Chinese", r"street food|chaats?(?! hub)": "Street Food",
    r"sea ?food": "Seafood", r"healthy|light|diet food|halka": "Healthy",
    r"desserts?|sweets?|sweet dish|mithai|meetha": "Desserts",
}  # fmt: skip

WORD_ALIASES = {"biriyani": "biryani", "anda": "egg", "murg": "chicken", "shrimp": "prawn", "chawal": "rice"}

# Words that carry no food meaning. Whatever is left after removing them is treated as food.
STOPWORDS = set(
    """a an the i me my we us our you your it its is am are be was to of for from in at on and or with by as that this
    these those please pls plz order get want need would like have can could give send bring make add find show some
    something anything nice good tasty yummy great best food dish item meal lunch dinner breakfast brunch snack eat
    eating hungry today tonight now quick quickly fast asap arrive arrives arriving deliver delivered delivery within
    ready only just also but not no without any all more less than rs inr rupee rupees price cheap cheaper cheapest
    restaurant place whatever they recommend recommended recommendation suggest suggestion choose pick option options
    hi hey hello thanks thank ok okay yes chahiye mujhe kuch karo kar dena do de mangwao mangao bhai yaar khana
    ka ki ke hai aur bhi wala wali one plate plates portion portions serving servings people person friend friends
    office home family party so very too really actually instead let lets go will what which who how when where there
    im ive id dont free allergic allergy allergies avoid veg vegetarian vegan jain nonveg eggetarian minute minutes
    min mins under below upto up max maximum budget around about change replace swap remove delete cart half extra
    then if out into other another same again usual new hot surprise us
    keep wait oh has does did tell see menu cuisine cook cooked fresh""".split()
)


@dataclass
class Request:
    food: list[str] = field(default_factory=list)  # e.g. ["chicken", "biryani"]
    unknown: list[str] = field(default_factory=list)  # leftover words no dish name contains
    cuisine: str | None = None
    allergens: list[str] = field(default_factory=list)
    diet: str | None = None
    states_diet: bool = False  # "I am vegetarian" (lasting) and not "veg biryani" (this dish)
    max_price: int | None = None
    max_eta: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    min_rating: float | None = None
    quantity: int | None = None

    @property
    def is_vague(self) -> bool:
        """True when nothing says what to eat. 'Something nice' is vague; 'something spicy' is not."""
        signals = (self.food, self.cuisine, self.min_spice, self.max_spice, self.diet == "jain")
        return not any(signals) and not (self.max_price or self.max_eta)


def singular(word: str) -> str:
    word = WORD_ALIASES.get(word, word)
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return WORD_ALIASES.get(word, word)


def words(text: str) -> list[str]:
    return [singular(w) for w in re.findall(r"[a-z]+", text.lower())]


def _to_int(text: str) -> int:
    return NUMBER_WORDS.get(text) or int(text)


_NUM = r"(\d+|" + "|".join(NUMBER_WORDS) + r")"
_ALLERGEN = "(?:" + "|".join(sorted((a + "s?" for a in ALLERGEN_ALIASES), key=len, reverse=True)) + ")"
_ALLERGEN_LIST = rf"((?:{_ALLERGEN})(?:(?:\s*(?:,|and|or|&|/|aur)\s*)+(?:no\s+)?(?:{_ALLERGEN}))*)\b"


def parse(text: str, vocabulary: set[str]) -> Request:
    """`vocabulary` is the set of words found in dish names. Close misspellings are mapped onto it."""
    req = Request()
    text = " " + text.lower().replace("₹", " rs ").replace("’", "'") + " "

    def take(pattern: str) -> re.Match | None:
        """Find a pattern and cut it out of the text, so later rules do not read it again."""
        nonlocal text
        match = re.search(pattern, text)
        if match:
            text = text[: match.start()] + " , " + text[match.end() :]
        return match

    # Allergens
    found: list[str] = []
    for pattern in (
        rf"\b(?:no|without|avoid|avoiding|exclude|bina|allergic to|allergy to|free of|free from|not? any|intolerant to|(?:can't|cant|cannot|can not|don't|dont|do not) (?:eat|have|want|take))\s+(?:any\s+)?{_ALLERGEN_LIST}",
        rf"\b{_ALLERGEN_LIST}[\s-]*(?:se\s+)?(?:free|allergy|allergies|intolerant|intolerance|makes? me (?:sick|ill)|nahi|mat)\b",
    ):
        while match := take(pattern):
            found += re.findall(_ALLERGEN, match.group(1))
    req.allergens = normalize_allergens(found)

    # Time, then price: "in 30 minutes" must not be read as ₹30.
    if match := take(r"(?:\b(?:in|within|under|by|less than)\s+)?(\d+)\s*-?\s*(?:minutes?|mins?)\b"):
        req.max_eta = int(match.group(1))
    if match := take(
        r"\b(?:under|below|less than|within|up ?to|max(?:imum)?|budget(?: is| of)?|not more than)\s*(?:rs\.?|inr)?\s*(\d[\d,]*)(?:\s*(?:rs|rupees|bucks)\b)?"
    ) or take(r"(?:\brs\.?\s*)?\b(\d[\d,]*)\s*(?:rs|rupees|bucks)?\s*(?:se kam|ke andar|tak|or less|max)\b"):
        req.max_price = int(match.group(1).replace(",", ""))
    if match := take(r"\b(?:rated|rating)\s*(?:above|over|at least|of)?\s*(\d(?:\.\d)?)\s*\+?") or take(
        r"\b(\d(?:\.\d)?)\s*\+?\s*stars?\b"
    ):
        req.min_rating = float(match.group(1))

    # Spice
    if take(r"\b(?:less|not(?: too| very| so| that)?|non|no|kam|bina)[\s-]+(?:spicy|spice|teekha|mirch)\b") or take(
        r"\bmild(?:er)?\b"
    ):
        req.max_spice = 2
    elif take(r"\b(?:very|extra|super|really|bahut)\s+(?:spicy|teekha)\b"):
        req.min_spice = 4
    elif take(r"\b(?:spicy|spicier|teekha|teekhi|chatpata|masaledar)\b"):
        req.min_spice = 3

    # Diet
    req.states_diet = bool(re.search(r"\b(?:i am|i'm|im|main|mai|we are|we're)\b[^.,]*\b(?:veg|vegetarian|jain)", text))
    if take(r"\bnon[\s-]?veg(?:etarian)?\b"):
        pass  # words can tighten a diet, never loosen it
    elif take(r"\bjain\b"):
        req.diet = "jain"
    elif take(r"\beggetarian\b"):
        req.diet = "eggetarian"
    elif take(r"\b(?:pure )?(?:vegetarian|veggie|veg)\b"):
        req.diet = "veg"

    for pattern, cuisine in CUISINES.items():
        if take(rf"\b(?:{pattern})\b"):
            req.cuisine = cuisine
            break

    # Quantity: "make it two", "for 3 people", "10 paneer biryanis"
    if (
        (match := take(rf"\b(?:make it|make that|for|x|qty|quantity)\s*{_NUM}\b"))
        or (match := take(rf"\b{_NUM}\s*(?:x|plates?|portions?|servings?|of (?:them|those|these)|kar do)\b"))
        or (match := re.search(rf"\b{_NUM}\s+(?!you|i\b|we\b|it\b|not\b|they|want|please|hai\b)[a-z]+", text))
    ):
        req.quantity = _to_int(match.group(1))

    for word in words(text):
        if word in STOPWORDS or word + "s" in STOPWORDS or word in NUMBER_WORDS or len(word) < 3:
            continue
        if word not in vocabulary:
            close = get_close_matches(word, vocabulary, n=1, cutoff=0.8)
            word = close[0] if close else word
        target = req.food if word in vocabulary else req.unknown
        if word not in target:
            target.append(word)
    return req
