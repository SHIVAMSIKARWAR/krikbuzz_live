# Krikbuzz Live

Real-time, mobile-first cricket match centre with AI commentary, over predictions, moderated fan chat, and grounded match Q&A.

## Features Implemented
- **M1 Auth & Roles:** PBKDF2-HMAC-SHA256 password hashing, signed HS256 Bearer tokens, server-enforced `fan` and `admin` roles (`POST /api/matches/:id/simulate` is admin-only).
- **M2 Live Feed & Scorecard:** Sequenced deliveries stored in SQLite (WAL mode) with exact runs, wickets, overs (legal balls only), run rate, target, and required rate.
- **M3 Realtime & Replay:** Native WebSocket hub at `/ws?matchId=<id>&since=<seq>` with non-blocking per-client queues, ordered replay of missed balls before live events, and strict `seq` deduplication.
- **M4 Predictions & Leaderboard:** Bucket predictions (`0-5`, `6-10`, `11+`), locked once the over starts, one per fan per over (`UNIQUE` constraint), auto-scored on over completion (`10` exact, `3` adjacent), live leaderboard broadcast.
- **M5 Fan Chat:** Realtime chat, sliding-window rate limit (`5` msgs / `10s` → HTTP `429`), AI moderation blocking abuse (HTTP `422`).
- **M6 AI:** Non-blocking async one-line commentary per ball (generated strictly from ball data) and grounded **Ask the Match** Q&A that refuses unanswerable questions. Optional Gemini REST API via `GEMINI_API_KEY`; falls back to a deterministic grounded engine offline.
- **M7 Mobile-First UX:** Responsive dark broadcast UI, loading/empty/error states, ARIA live regions, skip-link, keyboard navigation.
- **G1 Redis Pub/Sub Scaling:** `REDIS_URL` adapter + `docker-compose.yml` running 2 API instances backed by Redis.
- **G2 Innings Summary:** 3 grounded AI highlights broadcast automatically when each innings finishes.
- **Bonus:** Browser push notifications for wickets, installable PWA (`manifest.json` + `sw.js`) with offline cached scorecard, and voice **Ask the Match** (Web Speech API).

## Quick Start
```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Open `http://localhost:8000`.

### Default Admin Credentials (override via env)
- Email: `admin@krikbuzz.live`
- Password: `Admin@12345`

### Environment Variables
| Variable | Default | Purpose |
| --- | --- | --- |
| `KRIKBUZZ_DB_PATH` | `./krikbuzz.db` | SQLite database path |
| `KRIKBUZZ_TOKEN_SECRET` | dev secret | HS256 signing secret (set in prod) |
| `KRIKBUZZ_SIM_INTERVAL` | `2.5` | Demo simulator interval in seconds |
| `GEMINI_API_KEY` | *(empty)* | Optional Gemini API key for LLM commentary/Q&A/moderation |
| `REDIS_URL` | *(empty)* | Optional Redis URL for multi-instance WS pub/sub |

## Running Tests
```bash
python3 -m unittest tests/test_krikbuzz.py -v
```
Tests verify health, signup/login, role enforcement (`401`/`403`/`200`), prediction locking/scoring/uniqueness, chat rate limit (`429`), AI moderation (`422`), grounded Q&A refusal, HTTP/WS replay order, and **50 concurrent WebSocket clients receiving live balls within 1 second**.

## Required API Contract
- `GET /api/health` → `{ "status": "ok" }`
- `POST /api/auth/signup` `{email,password,name}` → `{ "token", "user" }`
- `POST /api/auth/login` `{email,password}` → `{ "token", "user" }`
- `GET /api/matches`
- `GET /api/matches/:id/balls?since=<seq>` → `{ "balls": [...] }`
- `WS /ws?matchId=<id>&since=<seq>` → JSON messages with `"type": "ball"` and increasing `"seq"`
- `POST /api/matches/:id/predictions` `{innings, over, bucket}`
- `GET /api/matches/:id/leaderboard`
- `POST /api/matches/:id/chat` `{text}`
- `POST /api/matches/:id/ask` `{question}` → `{ "answer": "..." }`
- `POST /api/matches/:id/simulate` (admin only)

## Walkthrough Notes

### 1. How a reconnecting fan gets missed balls
1. The client stores the highest processed `seq` in memory and reconnects to `/ws?matchId=demo&since=<lastSeq>` with exponential backoff.
2. On the server, the socket is **registered in the room first** so any live ball arriving during replay is buffered in the client's queue.
3. The server queries `SELECT * FROM balls WHERE match_id = ? AND seq > ? ORDER BY seq ASC` (indexed on `(match_id, seq)`) and sends every missed ball in order.
4. When the queue drains, `ClientConnection.enqueue()` skips any ball with `seq <= last_seq`, guaranteeing **zero missed balls and zero duplicates**.

### 2. How we stop the AI from inventing stats
- All metrics (runs, wickets, overs, strike rates, economies, top scorer, top bowler) are computed **deterministically** in `app/cricket.py` from persisted ball rows.
- Commentary runs asynchronously (`asyncio.create_task`) using **only that single ball's JSON** — never blocking live delivery.
- **Ask the Match** uses a closed-world context JSON with `temperature=0.2`, explicit refusal instructions for missing fields, and a deterministic fallback engine that refuses out-of-scope questions (weather, salaries, future matches, etc.).

### 3. What breaks first at 100,000 concurrent fans
1. **Single-process SQLite write lock & file descriptor limit (`ulimit`)** — migrate persistent storage to **PostgreSQL** with connection pooling (PgBouncer) and keep hot ball/scorecard reads in **Redis**.
2. **Per-ball Python loop fan-out on a single node** — shard WebSocket connections horizontally across stateless edge gateways subscribed to **Redis Pub/Sub / Kafka**, coalescing bursts into serialized JSON once per ball (serialize once, write many bytes) rather than calling `json.dumps` 100,000 times.
3. **Read amplification on `refreshMatch()`** — right now each client fetches `/api/matches/demo` after every ball. At 100k fans that is 33k+ HTTP QPS per ball; push the precomputed scorecard delta inside the WebSocket broadcast and cache `/api/matches/:id` at a CDN/edge cache for 1s.
