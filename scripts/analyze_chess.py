#!/usr/bin/env python3
"""Chess.com Leak, Clock & Stockfish Game Review Analyzer.

Pulls recent games from the public Chess.com API (or parses a local PGN file),
runs real Stockfish move-by-move analysis (Chess.com-style Accuracy %, move
classifications, exact [%clk] time-pressure diagnostics), builds Daily (24h),
Weekly (7d), and 60-Day Rolling summaries (with Vienna-time session fatigue and
time-of-day analytics), and outputs Markdown + JSON + interactive HTML trainer.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import shutil
import statistics
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import accuracy
import coaching


USER_AGENT = "chess-dashboard/3.0"
LOCAL_TZ = ZoneInfo("Europe/Vienna")
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
KEEP_GAMES = 30  # games kept with all their moves; the stats keep a small record of every game

WIN_RESULTS = {"win"}
DRAW_RESULTS = {"agreed", "repetition", "stalemate", "insufficient", "50move", "timevsinsufficient"}
LOSS_RESULTS = {"checkmated", "resigned", "timeout", "abandoned", "lose"}

MATE_CP_CAP = 1500
ENGINE_THREADS = 2
ENGINE_HASH_MB = 256
INACCURACY_CP = 100
MISTAKE_CP = 200
BLUNDER_CP = 300


def http_get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_chesscom_games(username: str, months: int) -> list[dict[str, Any]]:
    u = username.strip().lower()
    archives_data = http_get_json(f"https://api.chess.com/pub/player/{u}/games/archives")
    archives = archives_data.get("archives", [])
    if not archives:
        return []
    selected = archives[-months:] if months > 0 else archives
    all_games: list[dict[str, Any]] = []
    for url in selected:
        data = http_get_json(url)
        all_games.extend(data.get("games", []))
    return all_games


def _extract_pgn_header(pgn: str, key: str) -> str:
    m = re.search(rf'^\[{re.escape(key)}\s+"([^"]*)"\]', pgn, flags=re.MULTILINE)
    return m.group(1) if m else ""


def _count_full_moves(pgn: str) -> int:
    body = re.sub(r'^\[.*?\]\s*$', "", pgn, flags=re.MULTILINE)
    body = re.sub(r"\{[^}]*\}", " ", body)
    nums = [int(x) for x in re.findall(r"\b(\d+)\.\s", body)]
    return max(nums) if nums else 0


def _parse_base_seconds(time_control: str) -> float:
    m = re.match(r"^(\d+)", str(time_control or ""))
    return float(m.group(1)) if m else 180.0


def _opening_name_from_pgn(pgn: str) -> str:
    eco_url = _extract_pgn_header(pgn, "ECOUrl")
    eco = _extract_pgn_header(pgn, "ECO")
    if eco_url:
        slug = eco_url.rstrip("/").split("/")[-1]
        parts = slug.replace("-", " ").split()
        kept = []
        for p in parts:
            if re.match(r"^\d+\.", p):
                break
            kept.append(p)
            if len(kept) >= 6:
                break
        name = " ".join(kept) or slug
        return f"{eco} {name}".strip() if eco else name
    opening = _extract_pgn_header(pgn, "Opening")
    if opening:
        return f"{eco} {opening}".strip() if eco else opening
    return eco or "Unknown Opening"


def parse_local_pgn(pgn_path: Path, username: str) -> list[dict[str, Any]]:
    raw = pgn_path.read_text(encoding="utf-8", errors="replace")
    chunks = re.split(r'\n\n(?=\[Event\s+")', raw.strip())
    games = []
    for idx, chunk in enumerate(chunks):
        if not chunk.strip():
            continue
        white = _extract_pgn_header(chunk, "White")
        black = _extract_pgn_header(chunk, "Black")
        res = _extract_pgn_header(chunk, "Result")
        tc = _extract_pgn_header(chunk, "TimeControl")
        term = _extract_pgn_header(chunk, "Termination").lower()
        w_elo = int(_extract_pgn_header(chunk, "WhiteElo") or 0)
        b_elo = int(_extract_pgn_header(chunk, "BlackElo") or 0)

        def _map_res(side: str) -> str:
            if res == "1/2-1/2":
                return "agreed"
            won = (res == "1-0" and side == "white") or (res == "0-1" and side == "black")
            if won:
                return "win"
            if "time" in term:
                return "timeout"
            if "checkmate" in term:
                return "checkmated"
            if "abandon" in term:
                return "abandoned"
            return "resigned"

        base_sec = _parse_base_seconds(tc)
        tclass = "bullet" if base_sec < 180 else ("blitz" if base_sec < 600 else "rapid")
        games.append(
            {
                "time_class": tclass,
                "time_control": tc,
                "rules": "chess",
                "end_time": idx + 1,
                "url": _extract_pgn_header(chunk, "Link") or f"local://game/{idx+1}",
                "pgn": chunk,
                "white": {"username": white, "rating": w_elo, "result": _map_res("white")},
                "black": {"username": black, "rating": b_elo, "result": _map_res("black")},
            }
        )
    return games


def normalize_games(raw_games: list[dict[str, Any]], username: str, time_classes: set[str]) -> list[dict[str, Any]]:
    target = username.strip().lower()
    norm = []
    for g in raw_games:
        if g.get("rules", "chess") != "chess":
            continue
        tc = str(g.get("time_class", "")).lower()
        if time_classes and tc not in time_classes:
            continue
        w = g.get("white", {})
        b = g.get("black", {})
        w_name = str(w.get("username", "")).lower()
        b_name = str(b.get("username", "")).lower()
        if w_name == target:
            color, me, opp = "white", w, b
        elif b_name == target:
            color, me, opp = "black", b, w
        else:
            continue

        result_code = str(me.get("result", "")).lower()
        if result_code in WIN_RESULTS:
            outcome = "win"
        elif result_code in DRAW_RESULTS:
            outcome = "draw"
        else:
            outcome = "loss"

        pgn = g.get("pgn") or ""
        moves = _count_full_moves(pgn)
        opening = _opening_name_from_pgn(pgn)
        tc_raw = str(g.get("time_control") or _extract_pgn_header(pgn, "TimeControl") or "180")
        url = g.get("url") or f"end:{g.get('end_time', 0)}:{color}:{opp.get('username', '')}"
        norm.append(
            {
                "end_time": int(g.get("end_time") or 0),
                "time_class": tc,
                "time_control": tc_raw,
                "base_sec": _parse_base_seconds(tc_raw),
                "color": color,
                "my_rating": int(me.get("rating") or 0),
                "opp_name": str(opp.get("username") or "?"),
                "opp_rating": int(opp.get("rating") or 0),
                "outcome": outcome,
                "result_code": result_code,
                "moves": moves,
                "opening": opening,
                "url": url,
                "pgn": pgn,
            }
        )
    norm.sort(key=lambda x: x["end_time"])
    return norm


# ---------------------------------------------------------------------------
# Accuracy % + Clock Parsing + Stockfish Game Review Engine
# ---------------------------------------------------------------------------

def find_stockfish_binary(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() else None
    candidates = [
        shutil.which("stockfish"),
        "/usr/games/stockfish",
        "/usr/bin/stockfish",
        "/opt/homebrew/bin/stockfish",
        "/usr/local/bin/stockfish",
    ]
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


def open_engine(stockfish_path: str) -> Any:
    """Start Stockfish. Its evaluation network is part of the binary, so no .nnue file is needed."""
    import chess.engine

    engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
    engine.configure({"Threads": ENGINE_THREADS, "Hash": ENGINE_HASH_MB})
    return engine


def engine_name(stockfish_path: str) -> str:
    engine = open_engine(stockfish_path)
    try:
        return engine.id.get("name", "Stockfish")
    finally:
        engine.quit()


def _score_to_cp_and_label(score_obj: Any, pov_white: bool) -> tuple[int, str, int | None]:
    pov = score_obj.white() if pov_white else score_obj.black()
    if pov.is_mate():
        m = pov.mate()
        assert m is not None
        cp = MATE_CP_CAP if m > 0 else -MATE_CP_CAP
        label = f"M{m}" if m > 0 else f"-M{abs(m)}"
        return cp, label, m
    raw_cp = pov.score(mate_score=MATE_CP_CAP) or 0
    clamped = max(-MATE_CP_CAP, min(MATE_CP_CAP, raw_cp))
    return clamped, f"{raw_cp / 100:+.2f}", None


def _move_phase(fullmove_num: int) -> str:
    if fullmove_num <= 12:
        return "Opening"
    if fullmove_num <= 30:
        return "Middlegame"
    return "Endgame"


def _clock_bucket(clk_before: float | None) -> str:
    if clk_before is None:
        return "unknown"
    if clk_before < 30.0:
        return "time_trouble"
    if clk_before < 60.0:
        return "low_clock"
    return "full_clock"


def _analyze_single_game_stockfish(
    engine: Any, game_rec: dict[str, Any], nodes: int, depth: int | None = None
) -> dict[str, Any] | None:
    import chess
    import chess.engine
    import chess.pgn

    pgn_text = game_rec.get("pgn") or ""
    if not pgn_text.strip():
        return None
    pgn_game = chess.pgn.read_game(io.StringIO(pgn_text))
    if pgn_game is None:
        return None

    board = pgn_game.board()
    my_white = game_rec["color"] == "white"
    limit = chess.engine.Limit(depth=depth) if depth else chess.engine.Limit(nodes=nodes)

    cpls: list[int] = []
    scored: list[dict[str, Any]] = []
    phase_cpls: dict[str, list[int]] = defaultdict(list)
    events: list[dict[str, Any]] = []
    class_counts = Counter()
    ply_records: list[dict[str, Any]] = []

    last_white_cp = 20
    last_white_lbl = "+0.20"
    my_prev_clk: float | None = game_rec.get("base_sec", 180.0)
    clk_at_move_30: float | None = None

    node = pgn_game
    ply_idx = 0
    while node.variations:
        next_node = node.variation(0)
        move = next_node.move
        ply_idx += 1
        is_my_turn = board.turn == (chess.WHITE if my_white else chess.BLACK)
        fullmove = board.fullmove_number
        fen_before = board.fen()
        played_san = board.san(move)
        played_uci = move.uci()

        clk_after: float | None = None
        try:
            clk_after = next_node.clock()
        except Exception:
            clk_after = None

        if not is_my_turn:
            board.push(move)
            ply_records.append(
                {
                    "ply": ply_idx,
                    "fullmove": fullmove,
                    "side": "w" if not my_white else "b",
                    "mine": False,
                    "san": played_san,
                    "uci": played_uci,
                    "eval_w_cp": last_white_cp,
                    "eval_w_lbl": last_white_lbl,
                    "best_uci": "",
                    "best_san": "",
                    "pv_san": [],
                    "severity": "",
                    "cls": "",
                    "cp_loss": 0,
                    "clk": round(clk_after, 1) if clk_after is not None else None,
                    "spent": None,
                }
            )
            node = next_node
            continue

        clk_before = my_prev_clk
        spent_sec = round(max(0.0, clk_before - clk_after), 1) if (clk_before is not None and clk_after is not None) else None
        if clk_after is not None:
            my_prev_clk = clk_after
        if fullmove == 30 and clk_at_move_30 is None and clk_after is not None:
            clk_at_move_30 = round(clk_after, 1)

        info_before = engine.analyse(board, limit)
        cp_before, lbl_before, mate_before = _score_to_cp_and_label(info_before["score"], my_white)
        best_pv = info_before.get("pv") or []
        best_uci = best_pv[0].uci() if best_pv else ""
        best_san = board.san(best_pv[0]) if best_pv else "?"
        pv_san: list[str] = []
        if best_pv:
            pv_board = board.copy()
            for pv_m in best_pv[:6]:
                try:
                    pv_san.append(pv_board.san(pv_m))
                    pv_board.push(pv_m)
                except Exception:
                    break

        board.push(move)

        if board.is_checkmate():
            phase = _move_phase(fullmove)
            cpls.append(0)
            scored.append({"fullmove": fullmove, "phase": phase, "before": cp_before, "after": MATE_CP_CAP, "best": True})
            phase_cpls[phase].append(0)
            class_counts["Best"] += 1
            last_white_cp = MATE_CP_CAP if my_white else -MATE_CP_CAP
            last_white_lbl = "M0#" if my_white else "-M0#"
            ply_records.append(
                {
                    "ply": ply_idx,
                    "fullmove": fullmove,
                    "side": "w" if my_white else "b",
                    "mine": True,
                    "san": played_san,
                    "uci": played_uci,
                    "eval_w_cp": last_white_cp,
                    "eval_w_lbl": last_white_lbl,
                    "best_uci": best_uci,
                    "best_san": best_san,
                    "pv_san": pv_san,
                    "severity": "",
                    "cls": "Best",
                    "cp_loss": 0,
                    "clk": round(clk_after, 1) if clk_after is not None else None,
                    "spent": spent_sec,
                }
            )
            node = next_node
            continue

        info_after = engine.analyse(board, limit)
        cp_after, lbl_after, mate_after = _score_to_cp_and_label(info_after["score"], my_white)
        w_cp_after, w_lbl_after, _ = _score_to_cp_and_label(info_after["score"], True)
        last_white_cp, last_white_lbl = w_cp_after, w_lbl_after

        matched_best = played_san == best_san
        cp_loss = 0 if matched_best else max(0, cp_before - cp_after)
        decided = (cp_before >= 600 and cp_after >= 500) or (cp_before <= -600 and cp_after <= -600)

        phase = _move_phase(fullmove)
        cpls.append(cp_loss)
        scored.append({"fullmove": fullmove, "phase": phase, "before": cp_before, "after": cp_after, "best": matched_best})
        phase_cpls[phase].append(cp_loss)

        missed_mate = (not matched_best) and (mate_before is not None and mate_before > 0) and (mate_after is None or mate_after <= 0)
        allowed_mate = (not matched_best) and (mate_before is None or mate_before > 0) and (mate_after is not None and mate_after < 0)

        severity = ""
        if not decided:
            if missed_mate or allowed_mate or cp_loss >= BLUNDER_CP:
                severity = "Blunder"
            elif cp_loss >= MISTAKE_CP:
                severity = "Mistake"
            elif cp_loss >= INACCURACY_CP:
                severity = "Inaccuracy"

        if severity:
            mv_cls = severity
        elif matched_best or cp_loss <= 10:
            mv_cls = "Best"
        elif cp_loss <= 35:
            mv_cls = "Excellent"
        else:
            mv_cls = "Good"
        class_counts[mv_cls] += 1

        if severity in {"Blunder", "Mistake"}:
            move_tag = f"{fullmove}.{played_san}" if my_white else f"{fullmove}...{played_san}"
            note = ""
            if missed_mate:
                note = f" (missed {lbl_before})"
            elif allowed_mate:
                note = f" (allowed {lbl_after})"
            clk_bucket = _clock_bucket(clk_before)
            time_sink = bool(clk_before and spent_sec and clk_before > 20 and (spent_sec / clk_before) >= 0.22)
            events.append(
                {
                    "id": f"{game_rec['url']}#{ply_idx}",
                    "severity": severity,
                    "fullmove": fullmove,
                    "ply": ply_idx,
                    "phase": phase,
                    "move_tag": move_tag,
                    "played": played_san,
                    "played_uci": played_uci,
                    "best": best_san,
                    "best_uci": best_uci,
                    "pv_san": pv_san,
                    "fen_before": fen_before,
                    "eval_before": lbl_before,
                    "eval_after": lbl_after,
                    "cp_loss": cp_loss,
                    "note": note,
                    "clk_before": round(clk_before, 1) if clk_before is not None else None,
                    "spent_sec": spent_sec,
                    "clk_bucket": clk_bucket,
                    "time_sink": time_sink,
                    "url": game_rec["url"],
                    "color": game_rec["color"],
                    "time_class": game_rec["time_class"],
                    "outcome": game_rec["outcome"],
                    "opening": game_rec["opening"],
                    "opp_name": game_rec["opp_name"],
                    "end_time": game_rec["end_time"],
                }
            )

        ply_records.append(
            {
                "ply": ply_idx,
                "fullmove": fullmove,
                "side": "w" if my_white else "b",
                "mine": True,
                "san": played_san,
                "uci": played_uci,
                "eval_w_cp": w_cp_after,
                "eval_w_lbl": w_lbl_after,
                "best_uci": best_uci,
                "best_san": best_san,
                "pv_san": pv_san,
                "severity": severity,
                "cls": mv_cls,
                "cp_loss": cp_loss,
                "clk": round(clk_after, 1) if clk_after is not None else None,
                "spent": spent_sec,
            }
        )
        node = next_node

    if not cpls:
        return None

    return {
        "url": game_rec["url"],
        "end_time": game_rec["end_time"],
        "time_class": game_rec["time_class"],
        "time_control": game_rec.get("time_control", ""),
        "color": game_rec["color"],
        "opp_name": game_rec["opp_name"],
        "opp_rating": game_rec["opp_rating"],
        "my_rating": game_rec["my_rating"],
        "outcome": game_rec["outcome"],
        "result_code": game_rec["result_code"],
        "opening": game_rec["opening"],
        "moves": game_rec["moves"],
        **accuracy.score_game(scored),
        "scoring": accuracy.VERSION,
        # Enough to score the game again under other rules without running the engine.
        "evals": " ".join(f"{m['before']},{m['after']}{'*' if m['best'] else ''}" for m in scored),
        "acpl": round(statistics.mean(cpls), 1),
        "phase_acpl": {p: round(statistics.mean(v), 1) for p, v in phase_cpls.items() if v},
        "clk_at_30": clk_at_move_30,
        "counts": {
            "Best": class_counts["Best"],
            "Excellent": class_counts["Excellent"],
            "Good": class_counts["Good"],
            "Inaccuracy": class_counts["Inaccuracy"],
            "Mistake": class_counts["Mistake"],
            "Blunder": class_counts["Blunder"],
        },
        "inaccuracies": class_counts["Inaccuracy"],
        "mistakes": class_counts["Mistake"],
        "blunders": class_counts["Blunder"],
        "events": events,
        "plies": ply_records,
    }


# ---------------------------------------------------------------------------
# Drill Bank (permanent, verified blunder drills)
# ---------------------------------------------------------------------------

DRILL_VERIFY_DEPTH = 16
DRILL_ACCEPT_WP = 3.0  # a move this close (win %) to the best one counts as correct
DRILL_MIN_WP_DROP = 12.0  # the game move must have cost at least this much
DRILL_MAX_ACCEPTED = 3  # more good moves than this means there is nothing to find
DRILL_FIELDS = (
    "id", "severity", "phase", "color", "move_tag", "played_uci", "best", "best_uci", "fen_before",
    "eval_before", "eval_after", "opp_name", "opening", "url", "ply", "clk_before", "clk_bucket",
    "pv_san", "coach", "end_time", "cp_loss", "accept_uci", "reply_uci", "line_uci",
)


def verify_drill_event(engine: Any, event: dict[str, Any], depth: int = DRILL_VERIFY_DEPTH) -> None:
    """Add every near-best move (`accept_uci`) and whether the position is worth drilling (`drillable`)."""
    import chess
    import chess.engine

    board = chess.Board(event["fen_before"])
    me_white = board.turn == chess.WHITE
    limit = chess.engine.Limit(depth=depth)
    lines = [
        (info["pv"][0].uci(), _score_to_cp_and_label(info["score"], me_white)[0])
        for info in engine.analyse(board, limit, multipv=5)
        if info.get("pv")
    ]
    if not lines:
        return
    played = engine.analyse(board, limit, root_moves=[chess.Move.from_uci(event["played_uci"])])
    played_cp = _score_to_cp_and_label(played["score"], me_white)[0]
    best_cp = max(cp for _, cp in lines)
    drop = accuracy.win_pct(best_cp) - accuracy.win_pct(played_cp)

    accept = [uci for uci, cp in lines if accuracy.win_pct(best_cp) - accuracy.win_pct(cp) <= DRILL_ACCEPT_WP]
    best_known = event["best_uci"] in accept
    if best_known:
        accept.remove(event["best_uci"])
    # The stored best move carries the coach text and line, so it always stays correct.
    accept.insert(0, event["best_uci"])
    event["accept_uci"] = [uci for uci in accept if uci != event["played_uci"]]
    already_lost = best_cp <= -500
    still_winning = played_cp >= 400
    event["drillable"] = bool(
        best_known
        and drop >= DRILL_MIN_WP_DROP
        and len(accept) <= DRILL_MAX_ACCEPTED
        and not already_lost
        and not still_winning
    )


def verify_new_drills(games: list[dict[str, Any]], stockfish_path: str) -> None:
    """Verify events that have not been checked yet, including ones cached by earlier runs."""
    import chess.engine

    todo = [
        e for g in games for e in g.get("events", [])
        if e.get("fen_before") and e.get("best_uci") and "drillable" not in e
    ]
    if not todo:
        return
    engine = open_engine(stockfish_path)
    try:
        for event in todo:
            verify_drill_event(engine, event)
    finally:
        engine.quit()


def merge_drill_bank(*sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Combine drill lists by id (later sources win), newest game first. Nothing is ever dropped."""
    bank: dict[str, dict[str, Any]] = {}
    for source in sources:
        for drill in source:
            bank[drill["id"]] = {k: drill.get(k) for k in DRILL_FIELDS}
    return sorted(bank.values(), key=lambda d: (-(d.get("end_time") or 0), d.get("ply") or 0))


def read_previous(path: Path | None) -> dict[str, Any]:
    """What the last run published, or nothing if there is no usable file."""
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_seed(name: str) -> Any:
    """Records recovered from dashboards published before they were kept for good."""
    path = DATA_DIR / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def merge_by(key: str, *sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Combine records (later sources win), newest game first. Nothing is ever dropped."""
    out: dict[str, dict[str, Any]] = {}
    for source in sources:
        out.update({r[key]: r for r in source})
    return sorted(out.values(), key=lambda r: -(r.get("end_time") or 0))


def run_stockfish_batch(
    games: list[dict[str, Any]],
    stockfish_path: str,
    nodes: int,
    max_games: int,
    depth: int | None = None,
) -> list[dict[str, Any]]:
    import chess.engine

    target_games = games[-max_games:] if max_games > 0 else games
    results: list[dict[str, Any]] = []
    engine = open_engine(stockfish_path)
    try:
        for idx, g in enumerate(target_games, 1):
            print(
                f"  [Stockfish {idx}/{len(target_games)}] {g['time_class']} {g['color']} vs {g['opp_name']} ({g['outcome']}, {g['moves']}m)...",
                file=sys.stderr,
                flush=True,
            )
            res = _analyze_single_game_stockfish(engine, g, nodes=nodes, depth=depth)
            if res:
                results.append(res)
    finally:
        engine.quit()
    return results


# ---------------------------------------------------------------------------
# Incremental State Tracking
# ---------------------------------------------------------------------------

def load_state(state_path: Path | None) -> dict[str, Any]:
    if not state_path or not state_path.exists():
        return {"seen_urls": [], "last_run_utc": None, "history": []}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"seen_urls": [], "last_run_utc": None, "history": []}


def save_state(state_path: Path | None, state: dict[str, Any]) -> None:
    if not state_path:
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["seen_urls"] = state.get("seen_urls", [])[-1200:]
    state["history"] = state.get("history", [])[-150:]
    state["last_run_utc"] = datetime.now(timezone.utc).isoformat()
    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Period & Habit Analytics (Daily / Weekly / 60-Day + Session Fatigue + Vienna TOD)
# ---------------------------------------------------------------------------

def _score_rate(subset: list[dict[str, Any]]) -> float:
    if not subset:
        return 0.0
    w = sum(1 for x in subset if x["outcome"] == "win")
    d = sum(1 for x in subset if x["outcome"] == "draw")
    return ((w + 0.5 * d) / len(subset)) * 100.0


def _compute_period_stats(
    games: list[dict[str, Any]], sf_games: list[dict[str, Any]], label: str
) -> dict[str, Any]:
    total = len(games)
    wins = sum(1 for g in games if g["outcome"] == "win")
    draws = sum(1 for g in games if g["outcome"] == "draw")
    losses = sum(1 for g in games if g["outcome"] == "loss")
    rated = [g["my_rating"] for g in games if g["my_rating"] > 0]
    rating_latest = rated[-1] if rated else 0
    rating_delta = (rated[-1] - rated[0]) if len(rated) >= 2 else 0

    by_color = {"white": [g for g in games if g["color"] == "white"], "black": [g for g in games if g["color"] == "black"]}
    loss_games = [g for g in games if g["outcome"] == "loss"]
    loss_mech = Counter(g["result_code"] for g in loss_games)

    # Averages of 20 games, so the trend does not hang on two single games.
    avgs = coaching.rolling_average(rated)
    known = [a for a in avgs if a is not None]
    trend = round(known[-1] - known[0]) if len(rated) >= 2 * coaching.AVG_N else None

    # Tilt check
    after_win, after_loss = [], []
    # Session fatigue (game # in a ≤30m session)
    sess_buckets: dict[str, list[dict[str, Any]]] = {"1-3": [], "4-6": [], "7+": []}
    # Vienna time-of-day
    tod_buckets: dict[str, list[dict[str, Any]]] = {
        "Morning (06-12)": [],
        "Afternoon (12-18)": [],
        "Evening (18-23)": [],
        "Late Night (23-06)": [],
    }
    sess_pos = 0
    prev_end = 0
    for i, g in enumerate(games):
        et = g["end_time"]
        if i > 0 and et > 0 and prev_end > 0 and (et - prev_end) <= 1800:
            sess_pos += 1
            if games[i - 1]["outcome"] == "win":
                after_win.append(g)
            elif games[i - 1]["outcome"] == "loss":
                after_loss.append(g)
        else:
            sess_pos = 1
        prev_end = et

        if sess_pos <= 3:
            sess_buckets["1-3"].append(g)
        elif sess_pos <= 6:
            sess_buckets["4-6"].append(g)
        else:
            sess_buckets["7+"].append(g)

        if et > 0:
            hr = datetime.fromtimestamp(et, tz=LOCAL_TZ).hour
            if 6 <= hr < 12:
                tod_buckets["Morning (06-12)"].append(g)
            elif 12 <= hr < 18:
                tod_buckets["Afternoon (12-18)"].append(g)
            elif 18 <= hr < 23:
                tod_buckets["Evening (18-23)"].append(g)
            else:
                tod_buckets["Late Night (23-06)"].append(g)

    # Stockfish + clock aggregates for this period
    sf_events = [e for r in sf_games for e in r.get("events", [])]
    blunders = [e for e in sf_events if e["severity"] == "Blunder"]
    bl_phase = Counter(e["phase"] for e in blunders)
    bl_clk = Counter(e.get("clk_bucket", "unknown") for e in blunders)
    time_sinks = sum(1 for e in sf_events if e.get("time_sink"))
    by_clock: Counter = Counter()
    by_think: Counter = Counter()
    for r in sf_games:
        for total_by, field in ((by_clock, "by_clock"), (by_think, "by_think")):
            for k, (bad, n) in r.get(field, {}).items():
                total_by[k, "bad"] += bad
                total_by[k, "n"] += n
    clk30_vals = [r["clk_at_30"] for r in sf_games if r.get("clk_at_30") is not None]

    rated_acc = [r["accuracy"] for r in sf_games if r["accuracy"] is not None]  # very short games have none
    phase_acc = {}
    phase_acpl = {}
    for ph in ("Opening", "Middlegame", "Endgame"):
        va = [r["phase_acc"][ph] for r in sf_games if ph in r.get("phase_acc", {})]
        vc = [r["phase_acpl"][ph] for r in sf_games if ph in r.get("phase_acpl", {})]
        if va:
            phase_acc[ph] = round(statistics.mean(va), 1)
        if vc:
            phase_acpl[ph] = round(statistics.mean(vc), 1)

    # Openings by family, so that many small variations add up to one picture
    op_map: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for g in games:
        op_map[(g["color"], coaching.opening_family(g["opening"]))].append(g)
    openings = []
    for (col, op), gs in op_map.items():
        if len(gs) < (3 if total < 100 else 5):
            continue
        rest = [g for g in by_color[col] if coaching.opening_family(g["opening"]) != op]
        openings.append(
            {
                "color": col,
                "opening": op,
                "games": len(gs),
                "score_pct": round(_score_rate(gs), 1),
                "wins": sum(1 for x in gs if x["outcome"] == "win"),
                "draws": sum(1 for x in gs if x["outcome"] == "draw"),
                "losses": sum(1 for x in gs if x["outcome"] == "loss"),
                "sure": len(gs) >= 10 and coaching.gap_is_real(_score_rate(gs), len(gs), _score_rate(rest), len(rest)),
            }
        )
    openings.sort(key=lambda x: (x["score_pct"], -x["games"]))

    # Rating curve downsampled
    rated_games = [g for g in games if g["my_rating"] > 0]
    step = max(1, len(rated_games) // 90)
    rcurve = []
    for i in range(0, len(rated_games), step):
        g = rated_games[i]
        dt = datetime.fromtimestamp(g["end_time"], tz=LOCAL_TZ).strftime("%b %d %H:%M") if g["end_time"] else f"#{i+1}"
        rcurve.append([dt, g["my_rating"], g["time_class"][0], avgs[i] and round(avgs[i])])
    if rated_games and (not rcurve or rcurve[-1][1] != rated_games[-1]["my_rating"]):
        g = rated_games[-1]
        dt = datetime.fromtimestamp(g["end_time"], tz=LOCAL_TZ).strftime("%b %d %H:%M") if g["end_time"] else f"#{len(rated_games)}"
        rcurve.append([dt, g["my_rating"], g["time_class"][0], avgs[-1] and round(avgs[-1])])

    return {
        "label": label,
        "total_games": total,
        "wins": wins,
        "draws": draws,
        "losses": losses,
        "score_pct": round(_score_rate(games), 1),
        "rating_latest": rating_latest,
        "rating_delta": rating_delta,
        "rating_trend": trend,
        "rating_avg": round(known[-1]) if known else None,
        "rating_min": min(rated) if rated else 0,
        "rating_max": max(rated) if rated else 0,
        "white_score_pct": round(_score_rate(by_color["white"]), 1) if by_color["white"] else None,
        "black_score_pct": round(_score_rate(by_color["black"]), 1) if by_color["black"] else None,
        "white_games": len(by_color["white"]),
        "black_games": len(by_color["black"]),
        "color_gap_sure": coaching.gap_is_real(
            _score_rate(by_color["white"]), len(by_color["white"]), _score_rate(by_color["black"]), len(by_color["black"])
        ),
        "sf_games_n": len(sf_games),
        "errors_by_clock": {k: [by_clock[k, "bad"], by_clock[k, "n"]] for k in ("low", "mid", "full")},
        "errors_by_think": {k: [by_think[k, "bad"], by_think[k, "n"]] for k in ("2", "5", "10", "more")},
        "avg_accuracy": round(statistics.mean(rated_acc), 1) if rated_acc else None,
        "avg_acpl": round(statistics.mean(r["acpl"] for r in sf_games), 1) if sf_games else None,
        "phase_acc": phase_acc,
        "phase_acpl": phase_acpl,
        "blunders_total": len(blunders),
        "blunders_by_phase": {
            "Opening": bl_phase.get("Opening", 0),
            "Middlegame": bl_phase.get("Middlegame", 0),
            "Endgame": bl_phase.get("Endgame", 0),
        },
        "clock": {
            "time_trouble_blunders": bl_clk.get("time_trouble", 0),
            "low_clock_blunders": bl_clk.get("low_clock", 0),
            "full_clock_blunders": bl_clk.get("full_clock", 0),
            "time_sink_errors": time_sinks,
            "avg_clk_at_30": round(statistics.mean(clk30_vals), 1) if clk30_vals else None,
        },
        "loss_mechanisms": dict(loss_mech.most_common()),
        "tilt": {
            "after_win_pct": round(_score_rate(after_win), 1) if after_win else None,
            "after_win_n": len(after_win),
            "after_loss_pct": round(_score_rate(after_loss), 1) if after_loss else None,
            "after_loss_n": len(after_loss),
        },
        "session_fatigue": [
            {"bucket": k, "games": len(v), "score_pct": round(_score_rate(v), 1) if v else None}
            for k, v in sess_buckets.items()
        ],
        "time_of_day": [
            {"slot": k, "games": len(v), "score_pct": round(_score_rate(v), 1) if v else None}
            for k, v in tod_buckets.items()
        ],
        "openings": openings[:24],
        "rating_curve": rcurve,
    }


def _estimate_game_minutes(raw_game: dict[str, Any]) -> float:
    pgn = raw_game.get("pgn") or ""
    st = _extract_pgn_header(pgn, "StartTime")
    et = _extract_pgn_header(pgn, "EndTime")
    if st and et:
        try:
            t1 = datetime.strptime(st, "%H:%M:%S")
            t2 = datetime.strptime(et, "%H:%M:%S")
            diff = (t2 - t1).total_seconds()
            if diff < 0:
                diff += 86400
            if 10 <= diff <= 3600:
                return diff / 60.0
        except ValueError:
            pass
    base = _parse_base_seconds(str(raw_game.get("time_control") or "180"))
    return max(0.8, (base * 1.35) / 60.0)


def _daily_volume_bars(
    games: list[dict[str, Any]], raw_all_games: list[dict[str, Any]] | None = None, days: int = 14
) -> list[dict[str, Any]]:
    now_local = datetime.now(LOCAL_TZ).date()
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in games:
        if g["end_time"] > 0:
            d = datetime.fromtimestamp(g["end_time"], tz=LOCAL_TZ).date().isoformat()
            by_day[d].append(g)

    bullet_by_day: dict[str, int] = defaultdict(int)
    min_by_day: dict[str, float] = defaultdict(float)
    for rg in (raw_all_games or []):
        if rg.get("rules", "chess") != "chess":
            continue
        et = int(rg.get("end_time") or 0)
        if et <= 0:
            continue
        d = datetime.fromtimestamp(et, tz=LOCAL_TZ).date().isoformat()
        if str(rg.get("time_class", "")).lower() == "bullet":
            bullet_by_day[d] += 1
        min_by_day[d] += _estimate_game_minutes(rg)

    out = []
    for off in range(days - 1, -1, -1):
        d = now_local - timedelta(days=off)
        iso = d.isoformat()
        gs = by_day.get(iso, [])
        b_cnt = bullet_by_day.get(iso, 0)
        est_m = round(min_by_day.get(iso, 0.0), 1)
        out.append(
            {
                "date": d.strftime("%b %d"),
                "dow": d.strftime("%a"),
                "games": len(gs),
                "bullet": b_cnt,
                "est_min": est_m,
                "score_pct": round(_score_rate(gs), 1) if gs else None,
            }
        )
    return out


def _extract_opening_first_mistakes(analyzed_games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find the earliest opening/early-middlegame mistake (move <= 20, cp_loss >= 120) per Stockfish game."""
    items = []
    for g in analyzed_games:
        for pl in g.get("plies", []):
            if not pl.get("mine"):
                continue
            if pl.get("fullmove", 99) > 20:
                break
            if pl.get("cp_loss", 0) >= 120 or pl.get("cls") in ("Inaccuracy", "Mistake", "Blunder"):
                mv_tag = f"{pl['fullmove']}.{pl['san']}" if pl["side"] == "w" else f"{pl['fullmove']}...{pl['san']}"
                items.append(
                    {
                        "opening": g["opening"],
                        "color": g["color"],
                        "move_tag": mv_tag,
                        "best": pl.get("best_san") or "?",
                        "cp_loss": pl.get("cp_loss", 0),
                        "cls": pl.get("cls", ""),
                        "eval_lbl": pl.get("eval_w_lbl", ""),
                        "opp_name": g["opp_name"],
                        "url": g["url"],
                        "ply": pl["ply"],
                        "clk": pl.get("clk"),
                    }
                )
                break
    items.sort(key=lambda x: -x["cp_loss"])
    return items[:10]


def add_engine_lines(items: list[dict[str, Any]], stockfish_path: str) -> None:
    """Store what punishes each mistake and how the better move continues; the coach text is built from it."""
    import chess
    import chess.engine

    todo = [e for e in items if e.get("fen_before") and e.get("best_uci") and e.get("played_uci") and e.get("reply_uci") is None]
    if not todo:
        return
    engine = open_engine(stockfish_path)
    try:
        for e in todo:
            e["reply_uci"], e["line_uci"] = coaching.engine_lines(
                engine, chess.Board(e["fen_before"]), e["played_uci"], e["best_uci"], DRILL_VERIFY_DEPTH
            )
    finally:
        engine.quit()


def coach_event(e: dict[str, Any]) -> None:
    """Write the coach text of a mistake, and keep its named line in step with the one that is played back."""
    import chess

    if e.get("reply_uci") is None:
        return
    board = chess.Board(e["fen_before"])
    note = coaching.explain(
        board, e["played_uci"], e["best_uci"], e["reply_uci"], e["line_uci"], e["eval_before"], e["eval_after"]
    )
    if not note:
        return
    e["coach"] = note
    e["pv_san"] = []
    for uci in note["pv_uci"]:
        mv = chess.Move.from_uci(uci)
        e["pv_san"].append(board.san(mv))
        board.push(mv)


def _enrich_games_with_coach_notes(analyzed_games: list[dict[str, Any]]) -> None:
    """Attach coach texts to every mistake and inaccuracy (works on cached games too)."""
    import chess

    for g in analyzed_games:
        events = {e["ply"]: e for e in g.get("events", [])}
        for e in events.values():
            coach_event(e)
        me = chess.WHITE if g["color"] == "white" else chess.BLACK
        board = chess.Board()
        evals = evals_after_each_ply(g)
        for i, pl in enumerate(g.get("plies") or []):
            e = events.get(pl["ply"])
            if e:
                pl["coach"], pl["pv_san"] = e.get("coach"), e.get("pv_san")
            elif pl.get("mine") and pl.get("cls") == "Inaccuracy" and pl.get("best_uci"):
                sign = 1 if me == chess.WHITE else -1
                before = sign * (evals[i - 1] if i else 20)
                pl["coach"] = coaching.explain(
                    board, pl["uci"], pl["best_uci"], [], [pl["best_uci"]], f"{before / 100:+.2f}", f"{sign * evals[i] / 100:+.2f}"
                )
            mv = chess.Move.from_uci(pl["uci"])
            if mv not in board.legal_moves:
                break
            board.push(mv)


def _build_coach_plan(
    rolling: dict[str, Any],
    game_stats: list[dict[str, Any]],
    analyzed_games: list[dict[str, Any]],
    puzzles: list[dict[str, Any]],
) -> dict[str, Any]:
    """The three things most worth fixing, a game to walk through and three turning points.

    Built on 60 days of games, and a difference is only named when chance does not explain it,
    so the advice does not flip from week to week."""
    candidates: list[tuple[float, dict[str, Any]]] = []

    def add(weight: float, title: str, summary: str, tips: list[str], label: str, kind: str, target: Any) -> None:
        candidates.append((weight, {
            "title": title, "summary": summary, "what_to_look_for": tips,
            "action_label": label, "action_type": kind, "action_target": target,
        }))

    # Won games that were not won
    leads = [s for s in game_stats if s.get("had_lead")][:300]
    slipped = [s for s in leads if s["outcome"] != "win"]
    if len(leads) >= 10 and len(slipped) >= 3:
        on_time = sum(s["result_code"] == "timeout" for s in slipped)
        drawn = sum(s["outcome"] == "draw" for s in slipped)
        add(
            100 * len(slipped) / len(leads) + 40,
            "Win the games you are winning",
            f"In {len(leads)} checked games you were clearly ahead for a while. {len(slipped)} of them you did not win"
            + f": {drawn} ended in a draw and {len(slipped) - drawn} were lost, {on_time} of those on time.",
            ["Trade pieces when you are ahead, not pawns.",
             "Before each move, look at what your opponent threatens, and that they still have a legal move.",
             "Keep 30 seconds in hand. A simple good move beats a slow perfect one."],
            "Play a won position", "won", "",
        )

    # Losses on time
    recent = [s for s in game_stats[:100] if s["outcome"] == "loss"]
    losses, flagged = len(recent), sum(s["result_code"] == "timeout" for s in recent)
    if losses >= 20 and flagged / losses >= 0.1:
        add(
            100 * flagged / losses + 30,
            "Stop losing on time",
            f"{flagged} of the {losses} losses in your last 100 games were on the clock, whatever the position was.",
            ["Play 3+2 or 5+3 instead of 3+0. Two seconds a move is enough to finish a won game.",
             "Play the first eight moves in under 30 seconds.",
             "Under 30 seconds, take the safe move you see first."],
            "See your clock stats", "deep_stats", "timing",
        )

    # The phase with the most blunders
    phases = rolling.get("blunders_by_phase") or {}
    total = sum(phases.values())
    if total >= 10:
        worst, n = max(phases.items(), key=lambda kv: kv[1])
        tips = {
            "Endgame": ["Bring your king to the centre once the queens are off.",
                        "Before you push a pawn, count who promotes first.",
                        "Put rooks behind passed pawns."],
            "Middlegame": ["Before every move look at checks, captures and threats, yours and theirs.",
                           "After each opponent move, ask what it attacks and what it stopped defending.",
                           "Finish developing and castle before you attack."],
            "Opening": ["Develop a new piece each move unless something is hanging.",
                        "Check pawn captures in the centre before you push past them.",
                        "Castle before you start anything."],
        }[worst]
        add(
            100 * n / total,
            f"Fewer blunders in the {worst.lower()}",
            f"{n} of your {total} blunders in {rolling['sf_games_n']} checked games came in the {worst.lower()}.",
            tips, f"Drill {worst.lower()} mistakes", "drills_phase", worst,
        )

    # Threats that were visible two or three moves ahead
    import chess

    costly = [e for g in analyzed_games for e in g.get("events", []) if e.get("reply_uci")]
    ahead = sum(coaching.punished_after(chess.Board(e["fen_before"]), e["played_uci"], e["reply_uci"], e["eval_after"]) in (2, 3) for e in costly)
    if len(costly) >= 20 and ahead >= 5:
        add(
            60 + 100 * ahead / len(costly),
            "See the threat before it lands",
            f"{ahead} of the {len(costly)} mistakes in your last {len(analyzed_games)} checked games were punished two or three moves later.",
            ["After every opponent move ask: what would they play if they could move again?",
             "Look at quiet moves too. A pawn push that attacks a piece is the one that slips through.",
             "If you see a threat, deal with it now, not next move."],
            "Drill threats", "drills_phase", "Threats",
        )

    # An opening family that clearly scores worse than the rest
    leak = next((o for o in rolling.get("openings") or [] if o["sure"] and o["score_pct"] < 45 and o["games"] >= 10), None)
    if leak:
        colour = leak["color"].title()
        add(
            75, f"{leak['opening']} as {colour}",
            f"You score {leak['score_pct']:.0f}% over {leak['games']} games, clearly below your other games as {colour}.",
            ["Look up the main plan for the first eight moves, not just the moves.",
             "After each loss in it, find the first move that went wrong.",
             "If it stays this low for another month, switch to something simpler."],
            "See your openings", "deep_stats", "openings",
        )

    # A colour that clearly scores worse
    if rolling.get("color_gap_sure"):
        w, b = rolling["white_score_pct"], rolling["black_score_pct"]
        weak = "Black" if b < w else "White"
        add(
            70, f"Your games as {weak}",
            f"Over 60 days you score {w:.0f}% as White and {b:.0f}% as Black.",
            [f"Play the same setup as {weak} every time, so you know the plans.",
             "Go for a safe king and all pieces out before anything sharp.",
             "Review one of these losses a day."],
            "See your openings", "deep_stats", "openings",
        )

    candidates.sort(key=lambda x: -x[0])
    priorities = [c[1] for c in candidates[:3]]

    # Pick the single best game for today's Guided Walkthrough (recent, 2-6 critical moments)
    featured_game = None
    if analyzed_games:
        scored_games = []
        for idx, g in enumerate(analyzed_games[:8]):
            crit = sum(1 for p in g.get("plies", []) if p.get("mine") and p.get("cls") in ("Blunder", "Mistake"))
            recency_bonus = max(0, 8 - idx) * 2
            ideal_crit_score = 20 if 2 <= crit <= 5 else (12 if crit >= 1 else 0)
            loss_bonus = 5 if g.get("outcome") == "loss" else 0
            scored_games.append((ideal_crit_score + recency_bonus + loss_bonus, crit, g))
        scored_games.sort(key=lambda x: -x[0])
        fg = scored_games[0][2]
        fg_crit = scored_games[0][1]
        featured_game = {
            "url": fg["url"],
            "opp_name": fg["opp_name"],
            "opp_rating": fg["opp_rating"],
            "color": fg["color"],
            "outcome": fg["outcome"],
            "opening": fg["opening"],
            "accuracy": fg["accuracy"],
            "key_moments_n": fg_crit,
        }

    # Pick Top 3 Most Educational Turning Points (prefer >15s on clock over 0.2s scrambles, diverse games)
    key_moments = []
    seen_urls: set[str] = set()
    ordered_puzzles = sorted(
        puzzles,
        key=lambda p: (
            0 if (p.get("clk_before") is None or p.get("clk_before", 0) >= 15) else 1,
            p["severity"] != "Blunder",
            -(p.get("cp_loss") or 0),
        ),
    )
    for p in ordered_puzzles:
        if len(key_moments) >= 3:
            break
        if p["url"] in seen_urls and len(puzzles) > 6:
            continue
        seen_urls.add(p["url"])
        coach = p.get("coach") or {}
        key_moments.append({
            "id": p.get("id") or f"{p['url']}#{p['ply']}",
            "url": p["url"],
            "ply": p["ply"],
            "phase": p["phase"],
            "severity": p["severity"],
            "color": p["color"],
            "move_tag": p["move_tag"],
            "best": p["best"],
            "opp_name": p["opp_name"],
            "opening": p["opening"],
            "eval_before": p["eval_before"],
            "eval_after": p["eval_after"],
            "clk_before": p.get("clk_before"),
            "motif": coach.get("motif", p["phase"]),
            "why_bad": coach.get("why_bad", f"{p['move_tag']} shifted eval {p['eval_before']} → {p['eval_after']}."),
            "hint_idea": coach.get("hint_idea", "Scan checks, captures, and undefended pieces."),
        })

    return {"priorities": priorities, "featured_game": featured_game, "key_moments": key_moments}


# ---------------------------------------------------------------------------
# Markdown Report Builder
# ---------------------------------------------------------------------------

def build_report(
    username: str,
    all_games: list[dict[str, Any]],
    time_classes: set[str],
    sf_results: list[dict[str, Any]] | None = None,
    engine_label: str = "Stockfish",
    only_new_count: int | None = None,
    raw_all_games: list[dict[str, Any]] | None = None,
) -> str:
    if not all_games:
        return f"# Chess.com Analysis — `{username}`\n\nNo matching standard chess games found.\n"

    sf_results = sf_results or []
    now_ts = int(datetime.now(timezone.utc).timestamp())
    daily_games = [g for g in all_games if g["end_time"] >= now_ts - 86400]
    weekly_games = [g for g in all_games if g["end_time"] >= now_ts - 7 * 86400]
    daily_sf = [r for r in sf_results if r["end_time"] >= now_ts - 86400]
    weekly_sf = [r for r in sf_results if r["end_time"] >= now_ts - 7 * 86400]

    p_day = _compute_period_stats(daily_games, daily_sf, "Last 24h")
    p_week = _compute_period_stats(weekly_games, weekly_sf, "Last 7 Days")
    p_roll = _compute_period_stats(all_games, sf_results, "60-Day Rolling")

    vol = _daily_volume_bars(all_games, raw_all_games=raw_all_games, days=14)
    w_bullet = sum(d["bullet"] for d in vol[-7:])
    w_mins = round(sum(d["est_min"] for d in vol[-7:]))

    now_vienna = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M %Z")
    new_note = f" · New Stockfish games this run: **{only_new_count}**" if only_new_count is not None else ""
    lines = [
        f"# Chess.com Daily & Weekly Stockfish Report — `{username}`",
        "",
        f"*Updated {now_vienna} · Time classes: {', '.join(sorted(time_classes))} · Rolling window: **{p_roll['total_games']} games**{new_note}*",
        f"*Honest 7-day volume (incl. bullet): **{p_week['total_games']} rapid/blitz + {w_bullet} bullet** (~**{w_mins} min** / {w_mins/60:.1f}h)*",
        "",
        "## Daily vs. Weekly Snapshot",
        "| Window | Games | Record | Score % | Rating (Δ) | Avg Accuracy | Blunders (<30s / Full) |",
        "|---|---:|---|---:|---:|---:|---|",
    ]
    for p in (p_day, p_week, p_roll):
        acc_s = f"{p['avg_accuracy']}%" if p["avg_accuracy"] is not None else "—"
        delta_s = f"{p['rating_delta']:+d}" if p["total_games"] >= 2 else "0"
        clk = p["clock"]
        bl_s = f"{p['blunders_total']} ({clk['time_trouble_blunders']} / {clk['full_clock_blunders']})" if p["sf_games_n"] else "—"
        lines.append(
            f"| **{p['label']}** | {p['total_games']} | {p['wins']}W-{p['draws']}D-{p['losses']}L | "
            f"{p['score_pct']}% | {p['rating_latest']} ({delta_s}) | {acc_s} | {bl_s} |"
        )

    if sf_results:
        all_events = [e for r in sf_results for e in r.get("events", [])]
        all_events.sort(key=lambda e: (e["severity"] != "Blunder", -e["cp_loss"]))
        lines.extend(
            [
                "",
                f"## Stockfish Game Review ({engine_label}, {len(sf_results)} games)",
                "| Date | Color | vs Opponent | Result | Accuracy | ACPL | Move-30 Clock | ?? / ? | Link |",
                "|---|---|---|---|---:|---:|---:|---:|---|",
            ]
        )
        for r in reversed(sf_results):
            dt = datetime.fromtimestamp(r["end_time"], tz=LOCAL_TZ).strftime("%Y-%m-%d") if r["end_time"] else "—"
            c30 = f"{int(r['clk_at_30'])}s" if r.get("clk_at_30") is not None else "—"
            link = f"[Game]({r['url']})" if r["url"].startswith("http") else "—"
            lines.append(
                f"| {dt} | {r['color']} | {r['opp_name']} ({r['opp_rating']}) | {r['outcome']} ({r['result_code']}) | "
                f"**{r['accuracy']}%** | {r['acpl']:.0f} | {c30} | {r['blunders']} / {r['mistakes']} | {link} |"
            )

        if all_events:
            lines.extend(
                [
                    "",
                    "### Top Blunders & Clock Context",
                    "| Severity | Phase | Move | Best | Eval Swing | Clock Left | Opponent | Link |",
                    "|---|---|---|---|---|---:|---|---|",
                ]
            )
            for e in all_events[:10]:
                clk_s = f"{int(e['clk_before'])}s" if e.get("clk_before") is not None else "—"
                flag = " ⏱" if e.get("clk_bucket") == "time_trouble" else ""
                link = f"[Review]({e['url']})" if e["url"].startswith("http") else "—"
                lines.append(
                    f"| **{e['severity']}** | {e['phase']} | `{e['move_tag']}` | `{e['best']}` | "
                    f"`{e['eval_before']} → {e['eval_after']}`{e['note']} | {clk_s}{flag} | {e['opp_name']} | {link} |"
                )

    lines.extend(["", "## Session Fatigue & Time-of-Day (Rolling)", "| Session Game # | Games | Score % |", "|---|---:|---:|"])
    for b in p_roll["session_fatigue"]:
        sc = f"{b['score_pct']}%" if b["score_pct"] is not None else "—"
        lines.append(f"| Games {b['bucket']} | {b['games']} | {sc} |")

    lines.extend(["", "| Time of Day (Vienna) | Games | Score % |", "|---|---:|---:|"])
    for b in p_roll["time_of_day"]:
        sc = f"{b['score_pct']}%" if b["score_pct"] is not None else "—"
        lines.append(f"| {b['slot']} | {b['games']} | {sc} |")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Compact Dashboard Payload + Interactive HTML Renderer
# ---------------------------------------------------------------------------

def build_dashboard_payload(
    username: str,
    all_games: list[dict[str, Any]],
    time_classes: set[str],
    sf_results: list[dict[str, Any]],
    engine_label: str,
    existing_json: Path | None = None,
    raw_all_games: list[dict[str, Any]] | None = None,
    stockfish_path: str | None = None,
    backfill: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    prev: dict[str, Any] = {}
    merged_by_url: dict[str, dict[str, Any]] = {}
    if existing_json and existing_json.exists():
        try:
            prev = json.loads(existing_json.read_text(encoding="utf-8"))
            for g in prev.get("analyzed_games", []):
                if g.get("url") and "accuracy" in g:
                    merged_by_url[g["url"]] = g
        except Exception:
            pass
    for r in sf_results:
        merged_by_url[r["url"]] = r
    all_analyzed = sorted(merged_by_url.values(), key=lambda x: x.get("end_time", 0), reverse=True)
    if stockfish_path:
        verify_new_drills(all_analyzed, stockfish_path)
        add_engine_lines([e for g in all_analyzed for e in g.get("events", [])], stockfish_path)
    _enrich_games_with_coach_notes(all_analyzed)
    # Bank drills before trimming, so a day with more than KEEP_GAMES games loses none.
    new_drills = [e for g in all_analyzed for e in g.get("events", []) if e.get("drillable")]
    drill_bank = merge_drill_bank(load_seed("drill-seed.json"), prev.get("drill_bank", []), new_drills)
    if stockfish_path:
        add_engine_lines(drill_bank, stockfish_path)
    for d in drill_bank:
        coach_event(d)
    analyzed_games = all_analyzed[:KEEP_GAMES]

    # Older games are only checked for the stats and for won positions, so they add no drills.
    fresh = [g for g in all_analyzed + (backfill or []) if g.get("plies")]
    seed = load_seed("history-seed.json") or {"game_stats": [], "won_positions": []}
    current = lambda rows: [r for r in rows if r.get("scoring") == accuracy.VERSION]  # never mix two ways of scoring
    game_stats = merge_by("url", current(seed["game_stats"]), current(prev.get("game_stats", [])),
                          current([coaching.game_stat(g, evals_after_each_ply(g)) for g in fresh]))
    known_threats = merge_by("id", seed.get("threats", []), prev.get("threats", []))
    events = {e["id"]: e for e in drill_bank + [e for g in all_analyzed for e in g.get("events", [])]}
    threats = merge_by("id", known_threats, find_threats(list(events.values()), known_threats, stockfish_path))
    known_won = merge_by("id", seed["won_positions"], prev.get("won_positions", []))
    won_positions = merge_by("id", known_won, find_won_positions(fresh, {w["url"] for w in known_won}, stockfish_path))

    now_ts = int(datetime.now(timezone.utc).timestamp())
    cutoff_24h = now_ts - 86400
    cutoff_7d = now_ts - 7 * 86400
    cutoff_14d = now_ts - 14 * 86400

    daily_games = [g for g in all_games if g["end_time"] >= cutoff_24h]
    daily_label = "Last 24h"
    if not daily_games and all_games:
        latest_day = datetime.fromtimestamp(all_games[-1]["end_time"], tz=LOCAL_TZ).date()
        daily_games = [
            g for g in all_games
            if g["end_time"] > 0 and datetime.fromtimestamp(g["end_time"], tz=LOCAL_TZ).date() == latest_day
        ]
        daily_label = f"Latest Day ({latest_day.strftime('%b %d')})"

    daily_urls = {g["url"] for g in daily_games}
    daily_sf = [r for r in game_stats if r["url"] in daily_urls]

    weekly_games = [g for g in all_games if g["end_time"] >= cutoff_7d]
    weekly_urls = {g["url"] for g in weekly_games}
    weekly_sf = [r for r in game_stats if r["url"] in weekly_urls]

    prev_week_games = [g for g in all_games if cutoff_14d <= g["end_time"] < cutoff_7d]
    prev_week_score = round(_score_rate(prev_week_games), 1) if prev_week_games else None

    vol = _daily_volume_bars(all_games, raw_all_games=raw_all_games, days=14)
    w_bullet = sum(d["bullet"] for d in vol[-7:])
    pw_bullet = sum(d["bullet"] for d in vol[:7])
    w_mins = round(sum(d["est_min"] for d in vol[-7:]))
    pw_mins = round(sum(d["est_min"] for d in vol[:7]))
    d_bullet = vol[-1]["bullet"] if vol else 0
    d_mins = round(vol[-1]["est_min"]) if vol else 0

    def _tc_pack(subset_games: list[dict[str, Any]], subset_sf: list[dict[str, Any]], label: str) -> dict[str, Any]:
        out: dict[str, Any] = {"all": _compute_period_stats(subset_games, subset_sf, label)}
        for tc in ("blitz", "rapid"):
            tg = [g for g in subset_games if g["time_class"] == tc]
            ts = [r for r in subset_sf if r["time_class"] == tc]
            if tg:
                out[tc] = _compute_period_stats(tg, ts, f"{label} · {tc.title()}")
        return out

    weekly_pack = _tc_pack(weekly_games, weekly_sf, "Last 7 Days")
    weekly_pack["all"]["wow"] = {
        "prev_games": len(prev_week_games),
        "games_delta": len(weekly_games) - len(prev_week_games),
        "prev_score_pct": prev_week_score,
        "score_delta": round(weekly_pack["all"]["score_pct"] - prev_week_score, 1) if prev_week_score is not None else None,
        "bullet_7d": w_bullet,
        "bullet_delta": w_bullet - pw_bullet,
        "est_min_7d": w_mins,
        "min_delta": w_mins - pw_mins,
    }
    daily_pack = _tc_pack(daily_games, daily_sf, daily_label)
    daily_pack["all"]["bullet_today"] = d_bullet
    daily_pack["all"]["est_min_today"] = d_mins
    rolling_pack = _tc_pack(all_games, [r for r in game_stats if r["url"] in {g["url"] for g in all_games}], "60-Day Rolling")

    all_events = [e for r in analyzed_games for e in r.get("events", []) if e.get("drillable")]
    all_events.sort(key=lambda e: (e["severity"] != "Blunder", -e.get("cp_loss", 0)))
    top_puzzles = all_events[:25]
    opening_fms = _extract_opening_first_mistakes(analyzed_games)
    goal_file = DATA_DIR / "goal.json"
    goal = coaching.build_goal(
        json.loads(goal_file.read_text(encoding="utf-8")), all_games, game_stats, prev.get("goal"), now_ts, LOCAL_TZ
    ) if goal_file.exists() else None
    coach_plan = _build_coach_plan(rolling_pack["all"], game_stats, analyzed_games, top_puzzles)

    return {
        "username": username,
        "generated_vienna": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        "engine": engine_label,
        "time_classes": sorted(time_classes),
        "daily_volume": vol,
        "opening_first_mistakes": opening_fms,
        "coach_plan": coach_plan,
        "periods": {
            "daily": daily_pack,
            "weekly": weekly_pack,
            "rolling": rolling_pack,
        },
        "analyzed_games": analyzed_games,
        "puzzles": top_puzzles,
        "drill_bank": drill_bank,
        "game_stats": game_stats,
        "won_positions": won_positions,
        "threats": threats,
        "goal": goal,
    }


def find_won_positions(
    games: list[dict[str, Any]], known_urls: set[str], stockfish_path: str | None
) -> list[dict[str, Any]]:
    """New training positions: games where the player was winning for a while and did not win."""
    import chess.engine

    found = [coaching.find_won_position(g, evals_after_each_ply(g)) for g in games if g["url"] not in known_urls]
    found = [w for w in found if w]
    if not found or not stockfish_path:
        return []
    engine = open_engine(stockfish_path)
    try:
        return [w for w in found if coaching.verify_won_position(engine, w, DRILL_VERIFY_DEPTH)]
    finally:
        engine.quit()


def find_threats(events: list[dict[str, Any]], known: list[dict[str, Any]], stockfish_path: str | None) -> list[dict[str, Any]]:
    """New threat drills. Missing the same reply several times in one game gives one drill, not several."""
    import chess.engine

    ids = {t["id"] for t in known}
    seen = {(t["url"], t["line_uci"][0]) for t in known}
    found = []
    for e in sorted(events, key=lambda e: e["ply"]):
        t = coaching.find_threat(e) if e["id"] + "t" not in ids else None
        if t and (t["url"], t["line_uci"][0]) not in seen:
            seen.add((t["url"], t["line_uci"][0]))
            found.append(t)
    if not found or not stockfish_path:
        return []
    engine = open_engine(stockfish_path)
    try:
        return [t for t in found if coaching.verify_threat(engine, t, DRILL_VERIFY_DEPTH, accuracy.win_pct)]
    finally:
        engine.quit()


def _pack_coach(c: dict[str, Any] | None) -> list[str] | None:
    if not c:
        return None
    return [
        c.get("motif", ""),
        c.get("hint_idea", ""),
        c.get("why_bad", ""),
        c.get("best_idea", ""),
        " ".join(c.get("pv_uci") or []),
    ]


def evals_after_each_ply(g: dict[str, Any]) -> list[int]:
    """White-POV evals per ply. Stockfish only runs on the player's own moves, so the stored
    eval of an opponent move is a stale copy; recover it from the loss of the player's reply."""
    plies = g.get("plies", [])
    evals = [p["eval_w_cp"] for p in plies]
    sign = 1 if g["color"] == "white" else -1
    for i, p in enumerate(plies):
        if i and p["mine"] and p.get("cls") and not plies[i - 1]["mine"]:
            evals[i - 1] = max(-1500, min(1500, evals[i] + sign * (p.get("cp_loss") or 0)))
    return evals


def pack_payload_for_html(payload: dict[str, Any], max_games: int = 24, max_puzzles: int = 300) -> dict[str, Any]:
    cls_code = {"Best": "S", "Excellent": "E", "Good": "G", "Inaccuracy": "I", "Mistake": "M", "Blunder": "B", "": ""}
    packed_games = []
    for g in payload.get("analyzed_games", [])[:max_games]:
        plies = []
        accept_by_ply = {e["ply"]: e.get("accept_uci") for e in g.get("events", [])}
        evals = evals_after_each_ply(g)
        for p, eval_w_cp in zip(g.get("plies", []), evals):
            is_crit = p.get("cls") in ("Blunder", "Mistake", "Inaccuracy") and p.get("mine")
            pv = " ".join(p.get("pv_san") or []) if is_crit else ""
            row = [
                p["uci"],
                p["san"],
                eval_w_cp,
                p["best_uci"] if p["mine"] else "",
                p["best_san"] if p["mine"] else "",
                cls_code.get(p.get("cls", ""), ""),
                1 if p["mine"] else 0,
                p.get("clk"),
                p.get("spent"),
                pv,
            ]
            if is_crit and p.get("coach"):
                row.append(_pack_coach(p.get("coach")))
                row.append(" ".join(accept_by_ply.get(p["ply"]) or []))
            plies.append(row)
        packed_games.append({
            "u": g["url"],
            "t": g["end_time"],
            "tc": g["time_class"],
            "c": g["color"][0],
            "on": g["opp_name"],
            "or": g["opp_rating"],
            "mr": g["my_rating"],
            "o": g["outcome"],
            "rc": g["result_code"],
            "op": g["opening"],
            "acc": g["accuracy"],
            "ac": g["acpl"],
            "c30": g.get("clk_at_30"),
            "cnt": g.get("counts", {}),
            "pl": plies,
        })

    packed_puzzles = []
    # Newest drills only, to bound page size. The page keeps its own copy of any drill already started.
    for p in payload.get("drill_bank", [])[:max_puzzles]:
        packed_puzzles.append([
            p.get("id") or f"{p['url']}#{p['ply']}",
            p["severity"][0],
            p["phase"],
            p["color"][0],
            p["move_tag"],
            p["played_uci"],
            p["best"],
            p["best_uci"],
            p["fen_before"],
            p["eval_before"],
            p["eval_after"],
            p["opp_name"],
            p["opening"],
            p["url"],
            p["ply"],
            p.get("clk_before"),
            p.get("clk_bucket", "unknown"),
            " ".join((p.get("pv_san") or [])[:5]),
            _pack_coach(p.get("coach")),
            " ".join(p.get("accept_uci") or []),
        ])

    return {
        "username": payload["username"],
        "generated_vienna": payload["generated_vienna"],
        "engine": payload["engine"],
        "daily_volume": payload["daily_volume"],
        "opening_first_mistakes": payload.get("opening_first_mistakes", []),
        "coach_plan": payload.get("coach_plan", {}),
        "periods": payload["periods"],
        "games": packed_games,
        "goal": payload.get("goal"),
        "threats": [
            [t["id"], t["fen"], t["color"][0], t["move_tag"], t["played_uci"], t["opp_name"], t["url"], t["ply"], t["clk"],
             " ".join(t["accept"]), " ".join(t["line_uci"]), " ".join(t["line_san"]), t["hint"], t["why"]]
            for t in payload.get("threats", [])[:120]
        ],
        "won": [
            [w["id"], w["fen"], w["color"][0], w["opp_name"], w["outcome"], w["result_code"], w["lead_cp"], w["lead_moves"], w["clk"], w["url"]]
            for w in payload.get("won_positions", [])[:60]
        ],
        "puzzles": packed_puzzles,
    }


def render_trainer_html(
    payload: dict[str, Any],
    output_html: Path,
    max_games: int = 24,
    max_puzzles: int = 300,
) -> None:
    tpl_path = Path(__file__).parent / "chess_trainer_template.html"
    if not tpl_path.exists():
        raise FileNotFoundError(f"Missing HTML template: {tpl_path}")
    tpl = tpl_path.read_text(encoding="utf-8")
    packed = pack_payload_for_html(payload, max_games=max_games, max_puzzles=max_puzzles)
    safe_json = json.dumps(packed, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    html_out = tpl.replace("__CHESS_DATA_JSON__", safe_json)
    output_html.parent.mkdir(parents=True, exist_ok=True)
    output_html.write_text(html_out, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze Chess.com games for Daily/Weekly leaks, clock pressure & Stockfish blunders.")
    parser.add_argument("--username", required=True, help="Chess.com username")
    parser.add_argument("--months", type=int, default=2, help="Number of recent monthly archives to pull (default: 2)")
    parser.add_argument("--time-class", default="rapid,blitz", help="Comma-separated time classes (rapid,blitz,bullet)")
    parser.add_argument("--pgn", type=Path, default=None, help="Analyze a local PGN file instead of fetching live")
    parser.add_argument("--stockfish", action="store_true", help="Run real Stockfish move-by-move blunder analysis")
    parser.add_argument("--stockfish-bin", default=None, help="Explicit path to stockfish binary")
    parser.add_argument("--nodes", type=int, default=150_000, help="Positions Stockfish looks at per move (default: 150000)")
    parser.add_argument("--depth", type=int, default=None, help="Use a fixed search depth instead of --nodes")
    parser.add_argument("--max-sf-games", type=int, default=10, help="Max games to run through Stockfish per run (default: 10)")
    parser.add_argument("--backfill", type=int, default=0, help="Also check older games for the stats, up to this many games per run in total")
    parser.add_argument("--state-file", type=Path, default=None, help="JSON state file to track already-analyzed game URLs")
    parser.add_argument("--only-new", action="store_true", help="With --state-file, only run Stockfish on unseen games")
    parser.add_argument("--output", type=Path, default=None, help="Optional Markdown output file path")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional structured dashboard JSON output path")
    parser.add_argument("--html-out", type=Path, default=None, help="Optional interactive HTML trainer output path")
    args = parser.parse_args(argv)

    tclasses = {x.strip().lower() for x in args.time_class.split(",") if x.strip()}
    try:
        if args.pgn:
            raw = parse_local_pgn(args.pgn, args.username)
        else:
            raw = fetch_chesscom_games(args.username, args.months)
    except urllib.error.HTTPError as e:
        print(f"ERROR: Chess.com API returned HTTP {e.code} for user '{args.username}'.", file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print(f"ERROR: Could not reach Chess.com API ({e.reason}). Pass --pgn for offline analysis.", file=sys.stderr)
        return 1

    games = normalize_games(raw, args.username, tclasses)
    state = load_state(args.state_file)
    seen_set = set(state.get("seen_urls", []))

    new_games = [g for g in games if g["url"] not in seen_set]
    sf_results: list[dict[str, Any]] = []
    sf_bin: str | None = None
    backfill: list[dict[str, Any]] = []

    if args.stockfish:
        try:
            import chess  # noqa: F401
        except ImportError:
            print("ERROR: --stockfish requires 'python-chess'. Install with: pip install chess", file=sys.stderr)
            return 2
        sf_bin = find_stockfish_binary(args.stockfish_bin)
        if not sf_bin:
            print("ERROR: Stockfish binary not found. Install with 'brew install stockfish' or 'apt install stockfish'.", file=sys.stderr)
            return 2

        sf_targets = new_games if (args.only_new and args.state_file) else games
        if sf_targets is new_games:
            # The replayable games need their moves scored again when the scoring changes.
            done = {g["url"]: g.get("scoring") for g in read_previous(args.json_out).get("analyzed_games", [])}
            stale = [g for g in games[-KEEP_GAMES:] if g["url"] in done and done[g["url"]] != accuracy.VERSION]
            sf_targets = sorted(new_games + stale, key=lambda g: g["end_time"])
        is_initial_seed = bool(args.state_file) and len(seen_set) == 0
        if sf_targets:
            sf_results = run_stockfish_batch(
                sf_targets, stockfish_path=sf_bin, nodes=args.nodes, depth=args.depth, max_games=args.max_sf_games
            )
            if is_initial_seed:
                for g in games:
                    if g["url"] not in seen_set:
                        state.setdefault("seen_urls", []).append(g["url"])
                        seen_set.add(g["url"])
            for r in sf_results:
                if r["url"] not in seen_set:
                    state.setdefault("seen_urls", []).append(r["url"])
                    seen_set.add(r["url"])
                state.setdefault("history", []).append(
                    {
                        "url": r["url"],
                        "end_time": r["end_time"],
                        "tc": r["time_class"],
                        "outcome": r["outcome"],
                        "accuracy": r["accuracy"],
                        "acpl": r["acpl"],
                        "blunders": r["blunders"],
                        "mistakes": r["mistakes"],
                    }
                )
            save_state(args.state_file, state)
        else:
            save_state(args.state_file, state)
    elif args.state_file:
        for g in new_games:
            state.setdefault("seen_urls", []).append(g["url"])
        save_state(args.state_file, state)

    label = (engine_name(sf_bin) if sf_bin else "Stockfish") + (f" at depth {args.depth}" if args.depth else f" with {args.nodes:,} positions per move")

    if args.stockfish and args.json_out and args.backfill > 0:
        # Quiet days leave room to check older games, until the 60-day stats rest on all of them.
        have = {r["url"] for r in sf_results}
        if args.json_out.exists():
            have |= {r["url"] for r in read_previous(args.json_out).get("game_stats", []) if r.get("scoring") == accuracy.VERSION}
        have |= {r["url"] for r in (load_seed("history-seed.json") or {"game_stats": []})["game_stats"] if r.get("scoring") == accuracy.VERSION}
        older = [g for g in games if g["url"] in seen_set and g["url"] not in have]
        room = max(0, args.backfill - len(sf_results))
        if older and room:
            backfill = run_stockfish_batch(older, stockfish_path=sf_bin, nodes=args.nodes, depth=args.depth, max_games=room)

    payload = build_dashboard_payload(
        args.username,
        games,
        tclasses,
        sf_results,
        engine_label=label,
        existing_json=args.json_out,
        raw_all_games=raw,
        stockfish_path=sf_bin,
        backfill=backfill,
    )

    if args.output:
        only_new_cnt = len(sf_results) if (args.only_new and args.state_file) else None
        report = build_report(
            args.username,
            games,
            tclasses,
            sf_results=payload["analyzed_games"],
            engine_label=label,
            only_new_count=only_new_cnt,
            raw_all_games=raw,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.html_out:
        render_trainer_html(payload, args.html_out)

    if args.output or args.json_out or args.html_out:
        print(f"OK: rolling={len(games)} new_sf={len(sf_results)} -> {args.output or args.html_out}")
    else:
        print(build_report(args.username, games, tclasses, sf_results=sf_results, engine_label=label, raw_all_games=raw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
