"""Database tables and sessions. SQLite locally, Postgres in production."""

import json
import time
import uuid

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint, create_engine, event, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from . import config

if config.DATABASE_URL.startswith("sqlite"):
    engine = create_engine(config.DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 15})

    @event.listens_for(engine, "connect")
    def _sqlite_setup(conn, _record):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
else:
    # pre_ping replaces connections that a serverless Postgres (Neon) closed while idle.
    engine = create_engine(config.DATABASE_URL, pool_pre_ping=True, pool_recycle=300)

Session = sessionmaker(engine, expire_on_commit=False)


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(200), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    name: Mapped[str] = mapped_column(String(80))
    city: Mapped[str] = mapped_column(String(40))
    address: Mapped[str] = mapped_column(String(300))
    lat: Mapped[float]
    lng: Mapped[float]
    diet: Mapped[str] = mapped_column(String(12))  # veg | jain | eggetarian | nonveg
    allergens: Mapped[list] = mapped_column(JSON, default=list)
    budget: Mapped[int | None]
    created_at: Mapped[float] = mapped_column(default=time.time)


class Token(Base):
    """Only a SHA-256 of the token is stored, so a database leak does not leak logins."""

    __tablename__ = "tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # web | mcp | eval
    expires_at: Mapped[float]


class Restaurant(Base):
    __tablename__ = "restaurants"
    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    city: Mapped[str] = mapped_column(String(40), index=True)
    cuisine: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(String(1000))  # untrusted, never sent to a model
    lat: Mapped[float]
    lng: Mapped[float]
    rating: Mapped[float]
    open_hours: Mapped[str] = mapped_column(String(20))
    is_open: Mapped[bool]
    price_band: Mapped[int]


class Dish(Base):
    __tablename__ = "dishes"
    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    restaurant_id: Mapped[str] = mapped_column(ForeignKey("restaurants.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    veg_type: Mapped[str] = mapped_column(String(8))  # veg | egg | nonveg
    jain_friendly: Mapped[bool]
    spice_level: Mapped[int]
    allergens: Mapped[list] = mapped_column(JSON)
    price: Mapped[int]
    prep_minutes: Mapped[int]
    rating: Mapped[float]


class CartItem(Base):
    """A user's cart is simply their rows here; all rows share one restaurant."""

    __tablename__ = "cart_items"
    __table_args__ = (UniqueConstraint("user_id", "dish_id"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    dish_id: Mapped[str] = mapped_column(ForeignKey("dishes.id"))
    quantity: Mapped[int]


class Confirmation(Base):
    """Proof that this exact cart was previewed. Single use, short lived."""

    __tablename__ = "confirmations"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    stage: Mapped[int]  # 1 = from preview_order, 2 = second confirmation for a large total
    expires_at: Mapped[float]
    used_at: Mapped[float | None]


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    restaurant_id: Mapped[str] = mapped_column(ForeignKey("restaurants.id"))
    items: Mapped[list] = mapped_column(JSON)  # snapshot: later menu changes must not alter it
    total: Mapped[int]
    address: Mapped[str] = mapped_column(String(300))
    eta_minutes: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), index=True)
    placed_at: Mapped[float]


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[float] = mapped_column(default=time.time)


def init_db() -> None:
    """Create tables and load the dataset once. Dataset ids are kept as they are."""
    Base.metadata.create_all(engine)
    with Session.begin() as db:
        if db.scalar(select(func.count()).select_from(Restaurant)) == 0:
            for model, filename in ((Restaurant, "restaurants.json"), (Dish, "dishes.json")):
                rows = json.loads((config.DATA_DIR / filename).read_text(encoding="utf-8"))
                db.bulk_insert_mappings(model, rows)
                db.flush()
