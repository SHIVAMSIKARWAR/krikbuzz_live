"""Exact cricket scorecard & prediction bucket calculation from sequenced balls."""

from typing import Any, Dict, List, Optional, Tuple

BUCKETS = ("0-5", "6-10", "11+")


def bucket_for_runs(runs: int) -> str:
    if runs <= 5:
        return "0-5"
    if runs <= 10:
        return "6-10"
    return "11+"


def score_prediction(predicted_bucket: str, actual_runs: int) -> Tuple[int, str]:
    """10 points for exact bucket, 3 points for adjacent bucket, 0 otherwise."""
    actual = bucket_for_runs(actual_runs)
    if predicted_bucket == actual:
        return 10, actual
    pi = BUCKETS.index(predicted_bucket)
    ai = BUCKETS.index(actual)
    if abs(pi - ai) == 1:
        return 3, actual
    return 0, actual


def format_overs(legal_balls: int) -> str:
    return f"{legal_balls // 6}.{legal_balls % 6}"


def compute_innings_stats(
    balls: List[Dict[str, Any]], innings: int
) -> Dict[str, Any]:
    iballs = [b for b in balls if b["innings"] == innings]
    runs = 0
    wickets = 0
    legal_balls = 0
    extras = 0
    fours = 0
    sixes = 0
    batters: Dict[str, Dict[str, Any]] = {}
    bowlers: Dict[str, Dict[str, Any]] = {}
    over_runs: Dict[int, int] = {}
    over_legal: Dict[int, int] = {}

    for b in iballs:
        runs += b["total_runs"]
        extras += b["extras"]
        if b["is_legal"]:
            legal_balls += 1
        if b["is_wicket"]:
            wickets += 1
        if b["runs_off_bat"] == 4:
            fours += 1
        elif b["runs_off_bat"] == 6:
            sixes += 1

        ov = b["over"]
        over_runs[ov] = over_runs.get(ov, 0) + b["total_runs"]
        if b["is_legal"]:
            over_legal[ov] = over_legal.get(ov, 0) + 1

        bt = batters.setdefault(
            b["batsman"],
            {"name": b["batsman"], "runs": 0, "balls": 0, "fours": 0, "sixes": 0, "out": False},
        )
        bt["runs"] += b["runs_off_bat"]
        # Wides do not count as balls faced by the batter
        if b.get("extra_type") != "wide":
            bt["balls"] += 1
        if b["runs_off_bat"] == 4:
            bt["fours"] += 1
        elif b["runs_off_bat"] == 6:
            bt["sixes"] += 1
        if b["is_wicket"]:
            dismissed = b.get("dismissed_player") or b["batsman"]
            d_entry = batters.setdefault(
                dismissed,
                {"name": dismissed, "runs": 0, "balls": 0, "fours": 0, "sixes": 0, "out": False},
            )
            d_entry["out"] = True

        bw = bowlers.setdefault(
            b["bowler"],
            {"name": b["bowler"], "legal_balls": 0, "runs": 0, "wickets": 0},
        )
        bw["runs"] += b["total_runs"]
        if b["is_legal"]:
            bw["legal_balls"] += 1
        if b["is_wicket"] and b.get("wicket_type") != "run out":
            bw["wickets"] += 1

    run_rate = round((runs / legal_balls) * 6.0, 2) if legal_balls > 0 else 0.0

    batting_list = []
    for bt in batters.values():
        sr = round((bt["runs"] / bt["balls"]) * 100.0, 1) if bt["balls"] > 0 else 0.0
        batting_list.append({**bt, "strike_rate": sr})
    batting_list.sort(key=lambda x: (-x["runs"], x["balls"], x["name"]))

    bowling_list = []
    for bw in bowlers.values():
        econ = round((bw["runs"] / bw["legal_balls"]) * 6.0, 2) if bw["legal_balls"] > 0 else 0.0
        bowling_list.append(
            {
                "name": bw["name"],
                "overs": format_overs(bw["legal_balls"]),
                "runs": bw["runs"],
                "wickets": bw["wickets"],
                "economy": econ,
            }
        )
    bowling_list.sort(key=lambda x: (-x["wickets"], x["economy"], x["name"]))

    last_ball = iballs[-1] if iballs else None
    recent_labels = []
    for b in iballs[-12:]:
        if b["is_wicket"]:
            recent_labels.append("W")
        elif b.get("extra_type") == "wide":
            recent_labels.append(f"{b['total_runs']}Wd")
        elif b.get("extra_type") == "noball":
            recent_labels.append(f"{b['total_runs']}Nb")
        else:
            recent_labels.append(str(b["total_runs"]))

    return {
        "innings": innings,
        "runs": runs,
        "wickets": wickets,
        "legal_balls": legal_balls,
        "overs": format_overs(legal_balls),
        "run_rate": run_rate,
        "extras": extras,
        "fours": fours,
        "sixes": sixes,
        "batting": batting_list,
        "bowling": bowling_list,
        "over_runs": over_runs,
        "over_legal": over_legal,
        "last_ball": last_ball,
        "recent": recent_labels[-6:],
    }


def compute_match_scorecard(
    match: Dict[str, Any], balls: List[Dict[str, Any]]
) -> Dict[str, Any]:
    inn1 = compute_innings_stats(balls, 1)
    inn2 = compute_innings_stats(balls, 2)
    cur_num = match["current_innings"]
    current = inn1 if cur_num == 1 else inn2

    target: Optional[int] = match.get("target")
    req_rate: Optional[float] = None
    runs_needed: Optional[int] = None
    balls_left: Optional[int] = None
    if cur_num == 2 and target is not None:
        runs_needed = max(0, target - current["runs"])
        balls_left = max(0, match["overs_limit"] * 6 - current["legal_balls"])
        req_rate = round((runs_needed / balls_left) * 6.0, 2) if balls_left > 0 else 0.0

    # Combine all batters/bowlers across both innings for match leaders
    all_batters: Dict[str, int] = {}
    all_bowlers: Dict[str, int] = {}
    for inn in (inn1, inn2):
        for bt in inn["batting"]:
            all_batters[bt["name"]] = all_batters.get(bt["name"], 0) + bt["runs"]
        for bw in inn["bowling"]:
            all_bowlers[bw["name"]] = all_bowlers.get(bw["name"], 0) + bw["wickets"]

    top_scorer = max(all_batters.items(), key=lambda x: x[1]) if all_batters else None
    top_bowler = max(all_bowlers.items(), key=lambda x: x[1]) if all_bowlers else None

    # Next over open for predictions (1-indexed over number)
    current_over = current["legal_balls"] // 6 + 1
    next_predictable_over = current_over + 1
    if current["legal_balls"] == 0:
        next_predictable_over = 1

    return {
        "match_id": match["id"],
        "title": match["title"],
        "team_a": match["team_a"],
        "team_b": match["team_b"],
        "batting_team": match["batting_team"],
        "bowling_team": match["bowling_team"],
        "status": match["status"],
        "overs_limit": match["overs_limit"],
        "current_innings": cur_num,
        "cycle": match.get("cycle", 1),
        "target": target,
        "runs_needed": runs_needed,
        "balls_left": balls_left,
        "required_rate": req_rate,
        "runs": current["runs"],
        "wickets": current["wickets"],
        "legal_balls": current["legal_balls"],
        "overs": current["overs"],
        "run_rate": current["run_rate"],
        "recent": current["recent"],
        "next_predictable_over": next_predictable_over,
        "last_seq": balls[-1]["seq"] if balls else 0,
        "top_scorer": {"name": top_scorer[0], "runs": top_scorer[1]} if top_scorer else None,
        "top_bowler": {"name": top_bowler[0], "wickets": top_bowler[1]} if top_bowler else None,
        "innings_1": inn1,
        "innings_2": inn2,
    }
