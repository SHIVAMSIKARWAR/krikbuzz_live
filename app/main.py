"""Krikbuzz Live FastAPI application implementing the complete API and WebSocket contract."""

import asyncio
import json
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any, Deque, Dict, Literal, Optional

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import ai, auth, config, cricket, db, simulator
from .hub import ClientConnection, hub

# Sliding-window chat rate limiter: user_id -> deque of timestamps
_chat_timestamps: Dict[int, Deque[float]] = defaultdict(deque)

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")


class SignupRequest(BaseModel):
    email: str = Field(..., min_length=3)
    password: str = Field(..., min_length=6)
    name: str = Field(..., min_length=1, max_length=60)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3)
    password: str = Field(..., min_length=1)


class PredictionRequest(BaseModel):
    innings: int = Field(..., ge=1, le=2)
    over: int = Field(..., ge=1)
    bucket: Literal["0-5", "6-10", "11+"]


class ChatRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=400)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=400)


class SimulateRequest(BaseModel):
    outcome: Optional[Literal["0", "1", "2", "4", "6", "W", "WD", "NB"]] = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    db.ensure_demo_match()
    auth.seed_admin()
    await hub.start_redis_if_configured()

    stop_event = asyncio.Event()
    sim_task: Optional[asyncio.Task] = None
    if config.SIM_ENABLED:
        sim_task = asyncio.create_task(simulator.run_demo_simulator(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        if sim_task:
            sim_task.cancel()
        await hub.stop()


app = FastAPI(title="Krikbuzz Live", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _get_match_or_404(match_id: str) -> Dict[str, Any]:
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Match '{match_id}' not found")
    return dict(row)


def _ensure_chat_rate_limit(user_id: int) -> None:
    now = time.monotonic()
    q = _chat_timestamps[user_id]
    cutoff = now - config.CHAT_RATE_LIMIT_WINDOW
    while q and q[0] <= cutoff:
        q.popleft()
    if len(q) >= config.CHAT_RATE_LIMIT_MAX:
        retry_after = max(1, int(config.CHAT_RATE_LIMIT_WINDOW - (now - q[0])))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded ({config.CHAT_RATE_LIMIT_MAX} messages per {int(config.CHAT_RATE_LIMIT_WINDOW)}s). Try again in {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )


def _record_chat_message(user_id: int) -> None:
    _chat_timestamps[user_id].append(time.monotonic())


@app.get("/api/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/api/auth/signup", status_code=status.HTTP_201_CREATED)
def signup(body: SignupRequest) -> Dict[str, Any]:
    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@", 1)[-1]:
        raise HTTPException(status_code=400, detail="Valid email is required")
    conn = db.get_conn()
    existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if existing is not None:
        raise HTTPException(status_code=409, detail="Email is already registered")
    pw_hash = auth.hash_password(body.password)
    cur = conn.execute(
        "INSERT INTO users (email, name, password_hash, role, created_at) VALUES (?, ?, ?, 'fan', ?)",
        (email, body.name.strip(), pw_hash, time.time()),
    )
    conn.commit()
    user_row = conn.execute(
        "SELECT id, email, name, role FROM users WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    user = auth.public_user(user_row)
    token = auth.create_token(user["id"], user["email"], user["role"], user["name"])
    return {"token": token, "user": user}


@app.post("/api/auth/login")
def login(body: LoginRequest) -> Dict[str, Any]:
    email = body.email.strip().lower()
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if row is None or not auth.verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    user = auth.public_user(row)
    token = auth.create_token(user["id"], user["email"], user["role"], user["name"])
    return {"token": token, "user": user}


@app.get("/api/matches")
def list_matches() -> Dict[str, Any]:
    conn = db.get_conn()
    rows = conn.execute("SELECT * FROM matches ORDER BY created_at DESC").fetchall()
    items = []
    for r in rows:
        match = dict(r)
        balls = db.get_all_balls(match["id"])
        sc = cricket.compute_match_scorecard(match, balls)
        sc["viewers"] = hub.subscriber_count(match["id"])
        sc["summaries"] = db.get_innings_summaries(match["id"], match.get("cycle", 1))
        items.append(sc)
    return {"matches": items}


@app.get("/api/matches/{match_id}")
def get_match(match_id: str) -> Dict[str, Any]:
    match = _get_match_or_404(match_id)
    balls = db.get_all_balls(match_id)
    sc = cricket.compute_match_scorecard(match, balls)
    sc["viewers"] = hub.subscriber_count(match_id)
    sc["summaries"] = db.get_innings_summaries(match_id, match.get("cycle", 1))
    return sc


@app.get("/api/matches/{match_id}/balls")
def get_match_balls(match_id: str, since: int = Query(default=0, ge=0)) -> Dict[str, Any]:
    _get_match_or_404(match_id)
    balls = db.get_balls_since(match_id, since)
    return {"balls": balls}


@app.post("/api/matches/{match_id}/predictions", status_code=status.HTTP_201_CREATED)
def submit_prediction(
    match_id: str,
    body: PredictionRequest,
    user: Dict[str, Any] = Depends(auth.get_current_user),
) -> Dict[str, Any]:
    match = _get_match_or_404(match_id)
    if body.over > match["overs_limit"]:
        raise HTTPException(
            status_code=400,
            detail=f"Over must be between 1 and {match['overs_limit']}",
        )

    conn = db.get_conn()
    if body.innings < match["current_innings"]:
        raise HTTPException(status_code=409, detail="Predictions are locked for completed innings")
    if body.innings == match["current_innings"]:
        existing_ball = conn.execute(
            "SELECT 1 FROM balls WHERE match_id = ? AND innings = ? AND over_num = ? LIMIT 1",
            (match_id, body.innings, body.over),
        ).fetchone()
        if existing_ball is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Predictions are locked for over {body.over} (already started)",
            )

    try:
        cur = conn.execute(
            """
            INSERT INTO predictions (match_id, user_id, innings, over_num, bucket, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (match_id, user["id"], body.innings, body.over, body.bucket, time.time()),
        )
        conn.commit()
    except Exception:
        raise HTTPException(
            status_code=409,
            detail=f"You already submitted a prediction for innings {body.innings}, over {body.over}",
        )

    return {
        "id": cur.lastrowid,
        "match_id": match_id,
        "user_id": user["id"],
        "innings": body.innings,
        "over": body.over,
        "bucket": body.bucket,
        "status": "locked_in",
    }


@app.get("/api/matches/{match_id}/predictions/me")
def my_predictions(
    match_id: str,
    user: Dict[str, Any] = Depends(auth.get_current_user),
) -> Dict[str, Any]:
    _get_match_or_404(match_id)
    conn = db.get_conn()
    rows = conn.execute(
        """
        SELECT id, innings, over_num AS over, bucket, points, actual_runs, actual_bucket, scored, created_at
        FROM predictions
        WHERE match_id = ? AND user_id = ?
        ORDER BY innings DESC, over_num DESC
        """,
        (match_id, user["id"]),
    ).fetchall()
    return {"predictions": [dict(r) for r in rows]}


@app.get("/api/matches/{match_id}/leaderboard")
def get_leaderboard(match_id: str) -> Dict[str, Any]:
    _get_match_or_404(match_id)
    return {"leaderboard": db.get_leaderboard(match_id)}


@app.get("/api/matches/{match_id}/chat")
def list_chat(match_id: str, limit: int = Query(default=50, ge=1, le=200)) -> Dict[str, Any]:
    _get_match_or_404(match_id)
    conn = db.get_conn()
    rows = conn.execute(
        """
        SELECT id, match_id, user_id, user_name, text, created_at
        FROM chat_messages
        WHERE match_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (match_id, limit),
    ).fetchall()
    messages = [dict(r) for r in reversed(rows)]
    return {"messages": messages}


@app.post("/api/matches/{match_id}/chat", status_code=status.HTTP_201_CREATED)
async def post_chat(
    match_id: str,
    body: ChatRequest,
    user: Dict[str, Any] = Depends(auth.get_current_user),
) -> Dict[str, Any]:
    _get_match_or_404(match_id)
    _ensure_chat_rate_limit(user["id"])

    allowed, reason = await ai.moderate_chat(body.text)
    if not allowed:
        raise HTTPException(
            status_code=422,
            detail=reason or "Message blocked by moderation",
        )

    _record_chat_message(user["id"])
    conn = db.get_conn()
    now = time.time()
    cur = conn.execute(
        "INSERT INTO chat_messages (match_id, user_id, user_name, text, created_at) VALUES (?, ?, ?, ?, ?)",
        (match_id, user["id"], user["name"], body.text.strip(), now),
    )
    conn.commit()
    msg = {
        "type": "chat",
        "id": cur.lastrowid,
        "match_id": match_id,
        "user_id": user["id"],
        "user_name": user["name"],
        "text": body.text.strip(),
        "created_at": now,
    }
    await hub.broadcast(match_id, msg)
    return msg


@app.post("/api/matches/{match_id}/ask")
async def ask_match(match_id: str, body: AskRequest) -> Dict[str, str]:
    match = _get_match_or_404(match_id)
    balls = db.get_all_balls(match_id)
    scorecard = cricket.compute_match_scorecard(match, balls)
    answer = await ai.ask_the_match(body.question, scorecard)
    return {"answer": answer}


@app.post("/api/matches/{match_id}/simulate")
async def simulate_ball(
    match_id: str,
    body: Optional[SimulateRequest] = None,
    _admin: Dict[str, Any] = Depends(auth.require_admin),
) -> Dict[str, Any]:
    _get_match_or_404(match_id)
    outcome = body.outcome if body else None
    ball = await simulator.simulate_next_ball(match_id, outcome_override=outcome)
    return {"ball": ball}


@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    matchId: str = Query(default="demo"),
    since: int = Query(default=0, ge=0),
) -> None:
    await websocket.accept()
    client = ClientConnection(websocket, matchId, since=since)

    hub.register(matchId, client)
    try:
        missed = db.get_balls_since(matchId, since)
        for ball in missed:
            await websocket.send_text(json.dumps(ball))
            client.last_seq = max(client.last_seq, int(ball["seq"]))

        client.writer_task = asyncio.create_task(client.writer_loop())

        while True:
            raw = await websocket.receive_text()
            if raw == "ping":
                client.enqueue({"type": "pong", "last_seq": client.last_seq})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        hub.unregister(matchId, client)


if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.json"), media_type="application/manifest+json")


@app.get("/sw.js")
def serve_sw():
    return FileResponse(os.path.join(STATIC_DIR, "sw.js"), media_type="application/javascript")
