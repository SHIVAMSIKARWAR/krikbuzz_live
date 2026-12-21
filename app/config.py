"""Application configuration loaded from environment variables."""

import os

DB_PATH = os.environ.get("KRIKBUZZ_DB_PATH", os.path.join(os.getcwd(), "krikbuzz.db"))
TOKEN_SECRET = os.environ.get("KRIKBUZZ_TOKEN_SECRET", "krikbuzz-dev-secret-change-in-prod")
TOKEN_TTL_SECONDS = int(os.environ.get("KRIKBUZZ_TOKEN_TTL", str(60 * 60 * 24 * 7)))

# Always-live demo simulator interval (must be <= 3.0s per contract)
SIM_INTERVAL_SECONDS = float(os.environ.get("KRIKBUZZ_SIM_INTERVAL", "2.5"))
SIM_ENABLED = os.environ.get("KRIKBUZZ_SIM_ENABLED", "1") != "0"

# Chat rate limit: 5 messages per 10 seconds per user
CHAT_RATE_LIMIT_MAX = int(os.environ.get("KRIKBUZZ_CHAT_LIMIT_MAX", "5"))
CHAT_RATE_LIMIT_WINDOW = float(os.environ.get("KRIKBUZZ_CHAT_LIMIT_WINDOW", "10.0"))

# Optional external LLM (Gemini REST API via httpx). Falls back to grounded local engine.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash").strip()

# Optional Redis pub/sub for horizontal WebSocket scaling (G1)
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
INSTANCE_ID = os.environ.get("INSTANCE_ID", "node-1")

# Default seeded admin credentials (override via env in production)
ADMIN_EMAIL = os.environ.get("KRIKBUZZ_ADMIN_EMAIL", "admin@krikbuzz.live")
ADMIN_PASSWORD = os.environ.get("KRIKBUZZ_ADMIN_PASSWORD", "Admin@12345")
ADMIN_NAME = os.environ.get("KRIKBUZZ_ADMIN_NAME", "Match Admin")
