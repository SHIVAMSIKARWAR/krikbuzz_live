"""Grounded AI layer: commentary, Ask the Match Q&A, chat moderation, innings summaries.

Supports Gemini REST API when GEMINI_API_KEY is set, and ships with a deterministic,
strictly-grounded local engine so every feature works reliably offline with zero
hallucinated numbers.
"""

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from . import config

# Moderation patterns (word-boundary / normalized check to avoid false positives)
_ABUSIVE_PATTERNS = [
    r"\bf+u+c+k+\w*\b",
    r"\bs+h+i+t+\w*\b",
    r"\ba+s+s+h+o+l+e+\w*\b",
    r"\bb+i+t+c+h+\w*\b",
    r"\bb+a+s+t+a+r+d+\w*\b",
    r"\bi+d+i+o+t+\b",
    r"\bm+o+r+o+n+\b",
    r"\bstupid\s+(fan|idiot|loser)\b",
    r"\bkill\s+(yourself|him|her|them|you)\b",
    r"\bdie\b",
    r"\bscam(mer)?\b",
    r"\bslur\b",
    r"\bchutiya\b",
    r"\bmadarchod\b",
    r"\bbhenchod\b",
    r"\bharami\b",
    r"\bnigger\b",
    r"\bfaggot\b",
]
_COMPILED_ABUSE = [re.compile(p, re.IGNORECASE) for p in _ABUSIVE_PATTERNS]


async def _call_gemini(prompt: str, max_tokens: int = 180) -> Optional[str]:
    if not config.GEMINI_API_KEY:
        return None
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{config.GEMINI_MODEL}:generateContent?key={config.GEMINI_API_KEY}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens},
    }
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                return None
            data = resp.json()
            parts = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            if parts and "text" in parts[0]:
                return str(parts[0]["text"]).strip()
    except Exception:
        return None
    return None


def _pick_template(seed: str, options: List[str]) -> str:
    idx = int(hashlib.md5(seed.encode("utf-8")).hexdigest(), 16) % len(options)
    return options[idx]


def local_commentary(ball: Dict[str, Any]) -> str:
    over_label = f"{ball['over'] - 1}.{ball['ball_in_over']}"
    batsman = ball["batsman"]
    bowler = ball["bowler"]
    runs = ball["runs_off_bat"]
    extra = ball.get("extra_type")
    seed = f"{ball['seq']}:{batsman}:{bowler}:{ball['total_runs']}:{ball['is_wicket']}"

    if ball["is_wicket"]:
        wtype = ball.get("wicket_type") or "out"
        return _pick_template(
            seed,
            [
                f"{over_label}: WICKET! {bowler} removes {batsman} ({wtype}) — huge moment!",
                f"{over_label}: Gone! {batsman} departs ({wtype}) off {bowler}, fielders celebrate.",
                f"{over_label}: Breakthrough! {bowler} strikes as {batsman} falls ({wtype}).",
            ],
        )
    if extra == "wide":
        return f"{over_label}: Wide from {bowler}, {ball['total_runs']} extra run(s) added."
    if extra == "noball":
        return f"{over_label}: No-ball by {bowler}! {runs} off the bat, {ball['total_runs']} total."
    if runs == 6:
        return _pick_template(
            seed,
            [
                f"{over_label}: SIX! {batsman} launches {bowler} cleanly over the ropes.",
                f"{over_label}: Massive hit! {batsman} sends {bowler} soaring for 6.",
            ],
        )
    if runs == 4:
        return _pick_template(
            seed,
            [
                f"{over_label}: FOUR! {batsman} finds the gap off {bowler} with crisp timing.",
                f"{over_label}: Cracking boundary — {batsman} punches {bowler} for 4.",
            ],
        )
    if runs == 0:
        return _pick_template(
            seed,
            [
                f"{over_label}: Dot ball. Tight line from {bowler}, {batsman} defends safely.",
                f"{over_label}: No run. {bowler} keeps the pressure on {batsman}.",
            ],
        )
    if runs == 1:
        return f"{over_label}: Single taken by {batsman} off {bowler}, rotates the strike."
    return f"{over_label}: {runs} runs picked up by {batsman} off {bowler}."


async def generate_commentary(ball: Dict[str, Any]) -> str:
    prompt = (
        "Write exactly ONE energetic cricket commentary sentence (max 18 words). "
        "Use ONLY the facts in this JSON; do NOT invent players, speeds, shot zones, or totals.\n"
        f"Data: over={ball['over'] - 1}.{ball['ball_in_over']}, batsman={ball['batsman']}, "
        f"bowler={ball['bowler']}, runs_off_bat={ball['runs_off_bat']}, extras={ball['extras']}, "
        f"extra_type={ball.get('extra_type')}, total_runs={ball['total_runs']}, "
        f"is_wicket={ball['is_wicket']}, wicket_type={ball.get('wicket_type')}."
    )
    llm_text = await _call_gemini(prompt, max_tokens=60)
    if llm_text:
        return llm_text.replace("\n", " ").strip()
    return local_commentary(ball)


async def moderate_chat(text: str) -> Tuple[bool, Optional[str]]:
    """Return (allowed, reason). Blocks abusive/hateful/harassing messages."""
    cleaned = text.strip()
    if not cleaned:
        return False, "Message cannot be empty."
    for pat in _COMPILED_ABUSE:
        if pat.search(cleaned):
            return False, "Message blocked by AI moderation for abusive or disrespectful language."

    if config.GEMINI_API_KEY:
        prompt = (
            "You are a strict live sports chat moderator. Reply ONLY 'ALLOW' or 'BLOCK: <short reason>'. "
            "Block profanity, slurs, harassment, threats, spam, or personal attacks. "
            "Allow normal cricket banter and cheering.\n"
            f"Message: {cleaned}"
        )
        verdict = await _call_gemini(prompt, max_tokens=30)
        if verdict and verdict.upper().startswith("BLOCK"):
            reason = verdict.split(":", 1)[1].strip() if ":" in verdict else "Abusive content detected."
            return False, f"Message blocked by AI moderation: {reason}"

    return True, None


def _grounded_answer_local(question: str, scorecard: Dict[str, Any]) -> str:
    q = question.lower().strip()
    inn = scorecard["innings_1"] if scorecard["current_innings"] == 1 else scorecard["innings_2"]
    all_bat = scorecard["innings_1"]["batting"] + scorecard["innings_2"]["batting"]
    all_bowl = scorecard["innings_1"]["bowling"] + scorecard["innings_2"]["bowling"]

    # Refuse questions outside the stored match telemetry
    unanswerable_triggers = [
        "weather", "rain", "pitch report", "salary", "price", "contract",
        "ticket", "stadium", "umpire", "toss", "tomorrow", "next match",
        "world cup", "ranking", "career", "age", "birthday", "wife", "coach",
        "who won the match yesterday", "forecast", "win probability",
    ]
    if any(t in q for t in unanswerable_triggers):
        return (
            "I don't have that data in the match record. I can only answer questions "
            "from the stored ball-by-ball scoreboard, batters, bowlers, run rate, and recent deliveries."
        )

    if scorecard["last_seq"] == 0:
        return "No balls have been bowled yet, so there are no match stats to report."

    if any(k in q for k in ["top scorer", "highest scorer", "most runs", "leading run", "best batter", "best batsman"]):
        top = scorecard.get("top_scorer")
        if top:
            return f"The top scorer so far is {top['name']} with {top['runs']} runs."
        return "No batting data is recorded yet."

    if any(k in q for k in ["top wicket", "most wickets", "leading wicket", "best bowler", "top bowler"]):
        top = scorecard.get("top_bowler")
        if top and top["wickets"] > 0:
            return f"The leading wicket-taker so far is {top['name']} with {top['wickets']} wicket(s)."
        return "No wickets have fallen yet in the stored match data."

    if any(k in q for k in ["run rate", "crr", "rrr", "required rate"]):
        ans = f"The current run rate is {scorecard['run_rate']} ({scorecard['runs']}/{scorecard['wickets']} in {scorecard['overs']} overs)."
        if scorecard.get("required_rate") is not None:
            ans += f" Required rate is {scorecard['required_rate']} to chase {scorecard['target']}."
        return ans

    if any(k in q for k in ["score", "how many runs", "wickets", "over", "status", "target"]):
        ans = (
            f"{scorecard['batting_team']} are {scorecard['runs']}/{scorecard['wickets']} "
            f"in {scorecard['overs']} overs (run rate {scorecard['run_rate']})."
        )
        if scorecard.get("target") is not None:
            ans += (
                f" Target: {scorecard['target']}; need {scorecard['runs_needed']} "
                f"off {scorecard['balls_left']} ball(s)."
            )
        return ans

    if any(k in q for k in ["six", "6s", "four", "4s", "boundar"]):
        return (
            f"In the current innings, there have been {inn['fours']} four(s) and "
            f"{inn['sixes']} six(es)."
        )

    if any(k in q for k in ["extra", "wide", "no ball", "noball"]):
        return f"Extras in the current innings total {inn['extras']} run(s)."

    if any(k in q for k in ["last ball", "recent", "latest"]):
        lb = inn.get("last_ball")
        if lb:
            return (
                f"Last ball (seq {lb['seq']}, over {lb['over'] - 1}.{lb['ball_in_over']}): "
                f"{lb['commentary'] or local_commentary(lb)}"
            )

    # Check if a specific player name was asked about
    for bt in all_bat:
        last_name = bt["name"].lower().split()[-1]
        if bt["name"].lower() in q or (len(last_name) > 2 and last_name in q):
            status = "out" if bt["out"] else "not out"
            return (
                f"{bt['name']}: {bt['runs']} runs off {bt['balls']} balls "
                f"({bt['fours']} fours, {bt['sixes']} sixes, SR {bt['strike_rate']}, {status})."
            )
    for bw in all_bowl:
        last_name = bw["name"].lower().split()[-1]
        if bw["name"].lower() in q or (len(last_name) > 2 and last_name in q):
            return (
                f"{bw['name']}: {bw['wickets']} wicket(s) for {bw['runs']} runs "
                f"in {bw['overs']} overs (economy {bw['economy']})."
            )

    # Default honest refusal for unknown/unverified queries
    return (
        "I can't answer that from the stored match data. Try asking about the score, "
        "top scorer, leading wicket-taker, run rate, boundaries, extras, last ball, or a player's stats."
    )


async def ask_the_match(question: str, scorecard: Dict[str, Any]) -> str:
    """Strictly grounded Q&A: never invents stats and refuses unanswerable questions."""
    local_ans = _grounded_answer_local(question, scorecard)
    if not config.GEMINI_API_KEY:
        return local_ans

    context_facts = {
        "title": scorecard["title"],
        "batting_team": scorecard["batting_team"],
        "bowling_team": scorecard["bowling_team"],
        "innings": scorecard["current_innings"],
        "runs": scorecard["runs"],
        "wickets": scorecard["wickets"],
        "overs": scorecard["overs"],
        "run_rate": scorecard["run_rate"],
        "target": scorecard.get("target"),
        "required_rate": scorecard.get("required_rate"),
        "top_scorer": scorecard.get("top_scorer"),
        "top_bowler": scorecard.get("top_bowler"),
        "innings_1_batting": scorecard["innings_1"]["batting"][:6],
        "innings_1_bowling": scorecard["innings_1"]["bowling"][:6],
        "innings_2_batting": scorecard["innings_2"]["batting"][:6],
        "innings_2_bowling": scorecard["innings_2"]["bowling"][:6],
    }
    prompt = (
        "You are Krikbuzz Live's match analyst. Answer the user's question in 1-2 concise sentences "
        "using ONLY the JSON match data below. NEVER invent any number, event, or fact. "
        "If the data cannot answer the question, reply with: "
        "'I don't have that data in the match record.'\n"
        f"Match Data: {context_facts}\n"
        f"Question: {question}"
    )
    llm_ans = await _call_gemini(prompt, max_tokens=120)
    return llm_ans if llm_ans else local_ans


def generate_innings_summary(innings_num: int, scorecard: Dict[str, Any], team: str) -> List[str]:
    """G2: Produce 3 concise, grounded innings highlights when an innings concludes."""
    inn = scorecard["innings_1"] if innings_num == 1 else scorecard["innings_2"]
    highlights = [
        f"{team} finished on {inn['runs']}/{inn['wickets']} in {inn['overs']} overs (run rate {inn['run_rate']})."
    ]
    if inn["batting"]:
        top_b = inn["batting"][0]
        highlights.append(
            f"Top bat: {top_b['name']} scored {top_b['runs']} ({top_b['balls']}b, {top_b['fours']}x4, {top_b['sixes']}x6)."
        )
    else:
        highlights.append(f"Boundary count: {inn['fours']} four(s) and {inn['sixes']} six(es).")

    if inn["bowling"]:
        top_bw = inn["bowling"][0]
        highlights.append(
            f"Pick of the bowlers: {top_bw['name']} took {top_bw['wickets']}/{top_bw['runs']} in {top_bw['overs']} overs."
        )
    else:
        highlights.append(f"Extras conceded: {inn['extras']}.")
    return highlights[:3]
