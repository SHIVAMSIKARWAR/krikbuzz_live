"""Always-live cricket ball simulator driving the demo match (looping forever)."""

import asyncio
import logging
import random
from typing import Any, Dict, List, Optional

from . import ai, config, cricket, db
from .hub import hub

logger = logging.getLogger("krikbuzz.sim")

LINEUPS: Dict[str, Dict[str, List[str]]] = {
    "IND": {
        "batters": [
            "R. Sharma", "Y. Jaiswal", "V. Kohli", "S. Yadav",
            "R. Pant", "H. Pandya", "R. Jadeja", "A. Patel",
            "J. Bumrah", "A. Singh", "K. Yadav",
        ],
        "bowlers": ["J. Bumrah", "A. Singh", "H. Pandya", "K. Yadav", "R. Jadeja"],
    },
    "AUS": {
        "batters": [
            "T. Head", "M. Marsh", "S. Smith", "G. Maxwell",
            "M. Stoinis", "T. David", "J. Inglis", "P. Cummins",
            "M. Starc", "A. Zampa", "J. Hazlewood",
        ],
        "bowlers": ["M. Starc", "P. Cummins", "J. Hazlewood", "A. Zampa", "G. Maxwell"],
    },
}

_WICKET_TYPES = ["caught", "bowled", "lbw", "caught behind", "run out"]
_OUTCOME_WEIGHTS = [
    ("0", 26),
    ("1", 31),
    ("2", 11),
    ("4", 12),
    ("6", 6),
    ("W", 7),
    ("WD", 4),
    ("NB", 3),
]


def _pick_outcome() -> str:
    choices, weights = zip(*_OUTCOME_WEIGHTS)
    return random.choices(choices, weights=weights, k=1)[0]


def _derive_innings_state(match: Dict[str, Any], balls: List[Dict[str, Any]]) -> Dict[str, Any]:
    inn_num = match["current_innings"]
    bat_team = match["batting_team"]
    bowl_team = match["bowling_team"]
    batters = LINEUPS.get(bat_team, LINEUPS["IND"])["batters"]
    bowlers = LINEUPS.get(bowl_team, LINEUPS["AUS"])["bowlers"]

    iballs = [b for b in balls if b["innings"] == inn_num]
    legal_balls = sum(1 for b in iballs if b["is_legal"])
    wickets = sum(1 for b in iballs if b["is_wicket"])
    runs = sum(b["total_runs"] for b in iballs)

    over_num = legal_balls // 6 + 1
    ball_in_over = legal_balls % 6
    bowler = bowlers[(over_num - 1) % len(bowlers)]

    # Track striker and non-striker deterministically from ball history
    out_players = set()
    striker = batters[0]
    non_striker = batters[1]
    next_batter_idx = 2

    for b in iballs:
        if b["is_wicket"]:
            dismissed = b.get("dismissed_player") or b["batsman"]
            out_players.add(dismissed)
            if next_batter_idx < len(batters):
                new_bat = batters[next_batter_idx]
                next_batter_idx += 1
                if dismissed == striker:
                    striker = new_bat
                else:
                    non_striker = new_bat
        else:
            if b["runs_off_bat"] % 2 == 1:
                striker, non_striker = non_striker, striker
        # Swap strike at end of over (on 6th legal ball)
        if b["is_legal"] and b["ball_in_over"] == 6:
            striker, non_striker = non_striker, striker

    return {
        "innings": inn_num,
        "legal_balls": legal_balls,
        "wickets": wickets,
        "runs": runs,
        "over_num": over_num,
        "ball_in_over": ball_in_over,
        "striker": striker,
        "non_striker": non_striker,
        "bowler": bowler,
    }


def score_completed_over(match_id: str, innings: int, over_num: int) -> int:
    """Score all pending predictions for a completed over and return count scored."""
    conn = db.get_conn()
    row = conn.execute(
        "SELECT COALESCE(SUM(total_runs), 0) AS r FROM balls WHERE match_id = ? AND innings = ? AND over_num = ?",
        (match_id, innings, over_num),
    ).fetchone()
    actual_runs = int(row["r"]) if row else 0

    pending = conn.execute(
        """
        SELECT id, bucket FROM predictions
        WHERE match_id = ? AND innings = ? AND over_num = ? AND scored = 0
        """,
        (match_id, innings, over_num),
    ).fetchall()

    for pred in pending:
        pts, actual_bucket = cricket.score_prediction(pred["bucket"], actual_runs)
        conn.execute(
            """
            UPDATE predictions
            SET points = ?, actual_runs = ?, actual_bucket = ?, scored = 1
            WHERE id = ?
            """,
            (pts, actual_runs, actual_bucket, pred["id"]),
        )
    if pending:
        conn.commit()
    return len(pending)


async def _attach_commentary_async(match_id: str, ball: Dict[str, Any]) -> None:
    """Generate AI commentary without blocking live ball fan-out (M6a)."""
    try:
        text = await ai.generate_commentary(ball)
        db.update_ball_commentary(match_id, ball["seq"], text)
        await hub.broadcast(
            match_id,
            {
                "type": "commentary",
                "match_id": match_id,
                "seq": ball["seq"],
                "commentary": text,
            },
        )
    except Exception as exc:
        logger.warning("Commentary task failed for seq=%s: %s", ball.get("seq"), exc)


async def simulate_next_ball(match_id: str = "demo", outcome_override: Optional[str] = None) -> Dict[str, Any]:
    """Generate, store, score, and broadcast one delivery."""
    conn = db.get_conn()
    match_row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    if match_row is None:
        raise ValueError(f"Match '{match_id}' not found")
    match = dict(match_row)
    balls = db.get_all_balls(match_id)

    # Check if match finished previous cycle -> reset seamlessly for always-live demo
    state = _derive_innings_state(match, balls)
    max_legal = match["overs_limit"] * 6
    target_reached = (
        match["current_innings"] == 2
        and match.get("target") is not None
        and state["runs"] >= match["target"]
    )
    if state["legal_balls"] >= max_legal or state["wickets"] >= 10 or target_reached:
        if match["current_innings"] == 1:
            # Transition to innings 2 + emit G2 innings summary
            scorecard = cricket.compute_match_scorecard(match, balls)
            highlights = ai.generate_innings_summary(1, scorecard, match["batting_team"])
            db.save_innings_summary(match_id, 1, match.get("cycle", 1), highlights)
            await hub.broadcast(
                match_id,
                {
                    "type": "innings_summary",
                    "match_id": match_id,
                    "innings": 1,
                    "team": match["batting_team"],
                    "highlights": highlights,
                },
            )
            new_target = state["runs"] + 1
            conn.execute(
                """
                UPDATE matches
                SET current_innings = 2,
                    batting_team = ?,
                    bowling_team = ?,
                    target = ?
                WHERE id = ?
                """,
                (match["bowling_team"], match["batting_team"], new_target, match_id),
            )
            conn.commit()
            match = dict(conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone())
            state = _derive_innings_state(match, balls)
        else:
            # Innings 2 ended -> emit summary and loop to a fresh demo match cycle
            scorecard = cricket.compute_match_scorecard(match, balls)
            highlights = ai.generate_innings_summary(2, scorecard, match["batting_team"])
            db.save_innings_summary(match_id, 2, match.get("cycle", 1), highlights)
            await hub.broadcast(
                match_id,
                {
                    "type": "innings_summary",
                    "match_id": match_id,
                    "innings": 2,
                    "team": match["batting_team"],
                    "highlights": highlights,
                },
            )
            new_cycle = int(match.get("cycle", 1)) + 1
            conn.execute("DELETE FROM balls WHERE match_id = ?", (match_id,))
            conn.execute("DELETE FROM predictions WHERE match_id = ?", (match_id,))
            conn.execute(
                """
                UPDATE matches
                SET current_innings = 1,
                    batting_team = team_a,
                    bowling_team = team_b,
                    target = NULL,
                    status = 'live',
                    cycle = ?
                WHERE id = ?
                """,
                (new_cycle, match_id),
            )
            conn.commit()
            await hub.broadcast(
                match_id,
                {"type": "reset", "match_id": match_id, "cycle": new_cycle},
            )
            match = dict(conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone())
            balls = []
            state = _derive_innings_state(match, balls)

    outcome = outcome_override or _pick_outcome()
    is_legal = outcome not in ("WD", "NB")
    extra_type = "wide" if outcome == "WD" else ("noball" if outcome == "NB" else None)
    runs_off_bat = 0
    extras = 0
    is_wicket = outcome == "W"
    wicket_type = random.choice(_WICKET_TYPES) if is_wicket else None
    dismissed_player = state["striker"] if is_wicket else None

    if outcome == "WD":
        extras = 1
    elif outcome == "NB":
        extras = 1
        runs_off_bat = random.choice([0, 1, 4])
    elif outcome in ("0", "1", "2", "4", "6"):
        runs_off_bat = int(outcome)

    ball_in_over = state["ball_in_over"] + (1 if is_legal else 0)
    raw_ball = {
        "match_id": match_id,
        "innings": state["innings"],
        "over": state["over_num"],
        "ball_in_over": ball_in_over,
        "is_legal": is_legal,
        "extra_type": extra_type,
        "runs_off_bat": runs_off_bat,
        "extras": extras,
        "total_runs": runs_off_bat + extras,
        "is_wicket": is_wicket,
        "wicket_type": wicket_type,
        "batsman": state["striker"],
        "non_striker": state["non_striker"],
        "bowler": state["bowler"],
        "dismissed_player": dismissed_player,
        "commentary": None,
    }
    saved = db.insert_ball(raw_ball)

    # Broadcast the ball immediately so live feed latency is << 1s
    await hub.broadcast(match_id, saved)

    # Generate AI commentary asynchronously (never blocking live delivery)
    asyncio.create_task(_attach_commentary_async(match_id, saved))

    # If the 6th legal ball of the over was bowled, score predictions and update leaderboard
    if is_legal and ball_in_over == 6:
        scored_count = score_completed_over(match_id, state["innings"], state["over_num"])
        if scored_count > 0:
            await hub.broadcast(
                match_id,
                {
                    "type": "leaderboard",
                    "match_id": match_id,
                    "over": state["over_num"],
                    "innings": state["innings"],
                    "leaderboard": db.get_leaderboard(match_id),
                },
            )

    return saved


async def run_demo_simulator(stop_event: asyncio.Event) -> None:
    """Background loop driving the always-live demo match every SIM_INTERVAL_SECONDS."""
    logger.info("Starting demo simulator (interval=%.2fs)", config.SIM_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            await simulate_next_ball("demo")
        except Exception as exc:
            logger.exception("Simulator error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=config.SIM_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
