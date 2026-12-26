"""Passwords, tokens and profiles."""

import hashlib
import hmac
import math
import secrets
import time

from sqlalchemy import delete, select

from .db import Session, Token, User, new_id
from .errors import TwiggyError
from .guardrails import DIETS, KNOWN_ALLERGENS, normalize_allergens

DAY = 86400
TOKEN_LIFETIME = {"web": 14 * DAY, "mcp": 60 * DAY, "eval": 7 * DAY}

# Used when a profile has a city but no exact location.
CITY_CENTRES = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
CITY_ALIASES = {"bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi", "madras": "Chennai"}


def distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Straight-line (haversine) distance."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    half_dlat, half_dlng = (p2 - p1) / 2, math.radians(lng2 - lng1) / 2
    a = math.sin(half_dlat) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(half_dlng) ** 2
    return 2 * 6371 * math.asin(math.sqrt(a))


# ---------- passwords ----------


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    if "$" not in stored:
        return False  # eval users have no password
    salt, digest = stored.split("$")
    attempt = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(attempt.hex(), digest)


_DUMMY_HASH = hash_password("not a real password")

# ---------- tokens ----------


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_token(user_id: str, kind: str) -> str:
    token = f"twg_{secrets.token_urlsafe(32)}"
    with Session.begin() as db:
        db.execute(delete(Token).where(Token.user_id == user_id, Token.expires_at < time.time()))
        db.add(
            Token(
                token_hash=_hash(token),
                user_id=user_id,
                kind=kind,
                expires_at=time.time() + TOKEN_LIFETIME[kind],
            )
        )
    return token


def user_from_token(token: str) -> User | None:
    with Session() as db:
        row = db.get(Token, _hash(token)) if token else None
        if row is None or row.expires_at < time.time():
            return None
        return db.get(User, row.user_id)


def revoke_token(token: str) -> None:
    with Session.begin() as db:
        db.execute(delete(Token).where(Token.token_hash == _hash(token)))


# ---------- users and profiles ----------


def clean_profile(data: dict) -> dict:
    """Validate the profile fields that are present and return them ready to store."""
    out: dict = {}
    if "diet" in data:
        diet = str(data["diet"]).lower().replace("-", "").replace(" ", "").replace("_", "")
        diet = {"vegetarian": "veg", "nonvegetarian": "nonveg", "egg": "eggetarian"}.get(diet, diet)
        if diet not in DIETS:
            raise TwiggyError("INVALID_PROFILE", f"diet must be one of {', '.join(DIETS)}", 422)
        out["diet"] = diet
    if "allergens" in data:
        out["allergens"] = normalize_allergens(data["allergens"] or [])
    if "budget" in data:
        out["budget"] = data["budget"] or None
    if data.get("city"):
        city = str(data["city"]).strip()
        city = CITY_ALIASES.get(city.lower(), city.title())
        if city not in CITY_CENTRES:
            raise TwiggyError("INVALID_PROFILE", f"We deliver in {', '.join(CITY_CENTRES)}", 422)
        out["city"] = city
        out["lat"], out["lng"] = CITY_CENTRES[city]
        if data.get("lat") is not None and data.get("lng") is not None:
            if distance_km(data["lat"], data["lng"], *CITY_CENTRES[city]) > 40:
                raise TwiggyError("INVALID_PROFILE", f"That location is not in {city}", 422)
            out["lat"], out["lng"] = data["lat"], data["lng"]
    for field in ("name", "address"):
        if data.get(field):
            out[field] = str(data[field]).strip()
    return out


def create_user(email: str | None, password: str | None, profile: dict) -> User:
    fields = {"diet": "veg", "allergens": [], "budget": None, "city": "Bengaluru"}
    fields = clean_profile({**fields, **{k: v for k, v in profile.items() if v is not None}})
    user_id = new_id()
    user = User(
        id=user_id,
        email=(email or f"eval-{user_id}@eval.invalid").lower().strip(),
        password_hash=hash_password(password) if password else "",
        name=fields.pop("name", "Guest"),
        address=fields.pop("address", f"City centre, {fields['city']}"),
        **fields,
    )
    with Session.begin() as db:
        if db.scalar(select(User.id).where(User.email == user.email)):
            raise TwiggyError("EMAIL_TAKEN", "An account with this email already exists", 409)
        db.add(user)
    return user


def log_in(email: str, password: str) -> User:
    with Session() as db:
        user = db.scalar(select(User).where(User.email == email.lower().strip()))
    # Hash even when the user is unknown, so timing does not reveal which emails exist.
    if not check_password(password, user.password_hash if user else _DUMMY_HASH) or user is None:
        raise TwiggyError("BAD_LOGIN", "Wrong email or password", 401)
    return user


def update_profile(user_id: str, data: dict) -> User:
    with Session.begin() as db:
        user = db.get(User, user_id)
        for key, value in clean_profile(data).items():
            setattr(user, key, value)
    return user


def profile_dict(user: User) -> dict:
    fields = ("email", "name", "city", "address", "lat", "lng", "diet", "allergens", "budget")
    unverified = sorted(set(user.allergens) - KNOWN_ALLERGENS)
    return {**{f: getattr(user, f) for f in fields}, "untracked_allergens": unverified}
