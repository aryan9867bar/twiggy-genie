import json
import os
import tempfile

# Set before the app is imported. Set TEST_DATABASE_URL to run the same tests on Postgres.
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["LLM_API_KEY"] = ""  # tests never call a real model

import pytest
from fastapi.testclient import TestClient

from twiggy import api
from twiggy.main import app


@pytest.fixture(scope="session")
def http():
    with TestClient(app) as client:
        yield client


@pytest.fixture(autouse=True)
def no_rate_limit():
    api._hits.clear()


class Player:
    """A fresh user with helpers for MCP, REST and chat."""

    def __init__(self, http, **profile):
        self.http = http
        body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500, **profile}
        self.token = http.post("/api/eval/token", json=body).json()["token"]
        self.headers = {"authorization": f"Bearer {self.token}"}
        self.session_id = None
        self.events = []

    def rpc(self, method, params=None, headers=None):
        """Raw JSON-RPC with the older handshake protocol, as most MCP clients send it."""
        return self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers={
                "accept": "application/json, text/event-stream",
                "mcp-protocol-version": "2025-06-18",
                **(self.headers if headers is None else headers),
            },
        )

    def tool(self, name, **args):
        """Returns (data, None) or (None, error)."""
        result = self.rpc("tools/call", {"name": name, "arguments": args}).json()["result"]
        if result.get("isError"):
            text = result["content"][0]["text"]
            return None, json.loads(text[text.index("{") :]) if "{" in text else {"code": "?", "message": text}
        return result["structuredContent"], None

    def say(self, message):
        body = {"message": message, "session_id": self.session_id}
        text = self.http.post("/api/chat", json=body, headers=self.headers).text
        self.events = [json.loads(b[6:]) for b in text.split("\n\n") if b.startswith("data: ")]
        self.session_id = self.events[0]["session_id"]
        return "".join(e["text"] for e in self.events if e["type"] == "text")

    def cart(self):
        return self.http.get("/api/cart", headers=self.headers).json()

    def orders(self):
        return self.http.get("/api/orders", headers=self.headers).json()


@pytest.fixture
def player(http):
    return lambda **profile: Player(http, **profile)
