"""All settings come from environment variables (see .env.example)."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"


def _load_dotenv() -> None:
    """Tiny .env loader, so local setup needs no extra package. Real env vars win."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv()


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip() or f"sqlite:///{ROOT / 'twiggy.db'}"
    # Neon and Supabase hand out postgres:// or postgresql://. SQLAlchemy needs the driver name.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


DATABASE_URL = _database_url()
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"

# Ordering rules
RECONFIRM_ABOVE = 2000  # rupees; a total above this needs a second confirmation
CONFIRMATION_TTL = int(os.getenv("CONFIRMATION_TTL_SECONDS", "600"))
MAX_QUANTITY = 20  # of one dish in one cart
SIM_STEP_SECONDS = float(os.getenv("SIM_STEP_SECONDS", "30"))  # time between order statuses

# LLM: any OpenAI-compatible provider. Empty key = the built-in rule planner is used.
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
# USD per million tokens. Used only to report cost in the evals.
LLM_INPUT_COST = float(os.getenv("LLM_INPUT_COST_PER_M", "0") or 0)
LLM_OUTPUT_COST = float(os.getenv("LLM_OUTPUT_COST_PER_M", "0") or 0)
