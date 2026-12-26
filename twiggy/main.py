"""The app: REST API, Genie web page and MCP server in one process."""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import auth, catalog, config, db, orders
from .api import router
from .errors import TwiggyError
from .mcp_server import McpGate, mcp

log = logging.getLogger("twiggy")
for noisy in ("httpx", "httpx2", "mcp"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# Public test logins, listed in the README. They exist so reviewers can look around.
DEMO_USERS = [
    ("veg@demo.twiggy.app", {"name": "Asha", "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}),
    ("jain@demo.twiggy.app", {"name": "Parth", "diet": "jain", "allergens": [], "city": "Mumbai", "budget": 400}),
    ("nonveg@demo.twiggy.app", {"name": "Ravi", "diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"}),
]  # fmt: skip
DEMO_PASSWORD = "twiggy-demo"


async def simulator() -> None:
    """Moves orders forward. Reads also advance an order, so a sleeping server catches up."""
    while True:
        await asyncio.sleep(max(config.SIM_STEP_SECONDS / 4, 1))
        try:
            await run_in_threadpool(orders.advance_orders)
        except Exception:
            log.exception("simulator step failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    catalog.load()
    for email, profile in DEMO_USERS:
        try:
            auth.create_user(email, DEMO_PASSWORD, profile)
        except TwiggyError:
            pass  # already there
    task = asyncio.create_task(simulator())
    async with mcp.session_manager.run():
        yield
    task.cancel()


app = FastAPI(title="Twiggy Commerce API", lifespan=lifespan)
app.add_middleware(McpGate)
app.include_router(router)


@app.exception_handler(TwiggyError)
async def business_error(_request, error: TwiggyError):
    return JSONResponse({"error": error.as_dict()}, error.status)


@app.get("/healthz")
def healthz():
    return {"ok": True, "restaurants": len(catalog.RESTAURANTS), "dishes": len(catalog.DISHES)}


@app.get("/")
def home():
    return FileResponse(config.WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=config.WEB_DIR), name="static")
