"""Plain-English coaching built from engine lines, plus the long-term history behind the stats.

Everything said about a move here can be replayed on the board: which reply punishes it, what that
line wins, and what the better move does instead.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date, datetime
from typing import Any

VALUES = {1: 1, 2: 3, 3: 3, 4: 5, 5: 9, 6: 0}
NAMES = {1: "pawn", 2: "knight", 3: "bishop", 4: "rook", 5: "queen", 6: "king"}
LINE_PLIES = 10  # looked at
SHOWN_PLIES = 7  # quoted in a sentence
LEAD_CP = 200  # "winning" means at least two pawns ahead
LEAD_MIN_MOVES = 3  # and holding that for a few moves, so a one-move fluke is not a won game


# ---------------------------------------------------------------------------
# What a line does on the board
# ---------------------------------------------------------------------------

def _line_facts(board: Any, line: list[str]) -> dict[str, Any]:
    """Play `line` from `board` and report, for the side to move in `board`, what was won and lost.
    A capture that ends the line is ignored, because the recapture may simply be cut off."""
    import chess

    me = board.turn
    b = board.copy()
    lost: Counter = Counter()
    won: Counter = Counter()
    sans: list[str] = []
    settled = 0
    snap = (Counter(), Counter())
    moves = []
    for uci in line:
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            break
        moves.append((b.san(mv), b.is_capture(mv), b.turn, mv, b.piece_type_at(mv.to_square) or chess.PAWN))
        b.push(mv)
    for i, (san, capture, turn, mv, taken) in enumerate(moves):
        sans.append(san)
        if capture:
            (won if turn == me else lost)[taken] += 1
        if mv.promotion:
            side = won if turn == me else lost
            side[mv.promotion] += 1
        next_is_capture = i + 1 < len(moves) and moves[i + 1][1]
        if not next_is_capture and not (capture and i == len(moves) - 1 and not b.is_checkmate()):
            if (won, lost) != snap:
                snap, settled = (won.copy(), lost.copy()), i + 1
    won, lost = snap
    # Equal trades cancel out; a knight and a bishop count the same.
    for a, c in ((1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (2, 3), (3, 2)):
        n = min(won[a], lost[c])
        won[a] -= n
        lost[c] -= n
    net = sum(VALUES[k] * v for k, v in won.items()) - sum(VALUES[k] * v for k, v in lost.items())
    return {"won": +won, "lost": +lost, "net": net, "sans": sans, "settled": settled, "mate": b.is_checkmate()}


def _pieces(c: Counter) -> str:
    words = []
    for pt in sorted(c, key=lambda k: -VALUES[k]):
        n = c[pt]
        words.append(f"a {NAMES[pt]}" if n == 1 else f"{n} {NAMES[pt]}s")
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1] if words else ""


def _swap(gain: Counter, give: Counter) -> str:
    return _pieces(gain) + (f" for {_pieces(give)}" if give else "")


def _double_attack(board: Any, sq: int) -> str:
    """Names the pieces a just-moved piece attacks, when it hits two that matter."""
    mover = board.piece_at(sq)
    if not mover or (board.is_attacked_by(not mover.color, sq) and not board.is_attacked_by(mover.color, sq)):
        return ""
    hit = []
    for t in board.attacks(sq):
        p = board.piece_at(t)
        if not p or p.color == mover.color or p.piece_type == 1:
            continue
        loose = not board.is_attacked_by(p.color, t)
        if p.piece_type == 6 or VALUES[p.piece_type] > VALUES[mover.piece_type] or loose:
            hit.append(p.piece_type)
    hit.sort(key=lambda t: -(100 if t == 6 else VALUES[t]))
    return f"your {NAMES[hit[0]]} and {NAMES[hit[1]]}" if len(hit) >= 2 else ""


def _standing(label: str) -> str:
    """'+1.35' → 'ahead by 1.4'; labels are from the player's side."""
    if "M" in label:
        return "getting mated" if label.startswith("-") else "winning by force"
    try:
        v = float(label)
    except ValueError:
        return "level"
    if abs(v) < 0.3:
        return "level"
    return f"{'ahead' if v > 0 else 'behind'} by {abs(v):.1f}"


def explain(
    board: Any, played_uci: str, best_uci: str, reply_line: list[str], best_line: list[str],
    eval_before: str, eval_after: str,
) -> dict[str, Any] | None:
    """Coach text for one mistake. `reply_line` starts with the opponent's best answer to the move
    played; `best_line` starts with the better move. Returns None if a move does not fit the board."""
    import chess

    try:
        played, best = chess.Move.from_uci(played_uci), chess.Move.from_uci(best_uci)
    except ValueError:
        return None
    if played not in board.legal_moves or best not in board.legal_moves:
        return None
    played_san, best_san = board.san(played), board.san(best)
    after = board.copy()
    after.push(played)
    bad = _line_facts(board, [played_uci] + reply_line)
    good = _line_facts(board, best_line or [best_uci])
    reply_san = bad["sans"][1] if len(bad["sans"]) > 1 else ""
    was, now = _standing(eval_before), _standing(eval_after)
    shift = f"You go from {was} to {now}." if was != now else ""
    missed_mate = "M" in eval_before and not eval_before.startswith("-")
    walks_into_mate = "M" in eval_after and eval_after.startswith("-")

    fork = ""
    if reply_san:
        a2 = after.copy()
        reply = chess.Move.from_uci(reply_line[0])
        a2.push(reply)
        fork = _double_attack(a2, reply.to_square)

    # Why the move was bad
    if walks_into_mate:
        motif = "Walked into mate"
        why = f"{played_san} allows {reply_san}" + (", which is mate." if reply_san.endswith("#") else ", the start of a forced mate.") if reply_san else f"{played_san} allows a forced mate."
    elif bad["net"] <= -1 and reply_san:
        motif = "Lost material"
        loss = _swap(bad["lost"], bad["won"])
        line = " ".join(bad["sans"][1:max(2, bad["settled"])]) if bad["settled"] <= SHOWN_PLIES else ""
        why = f"{played_san} allows {reply_san}" + (f", which attacks {fork} at once" if fork else "") + (f". After {line} you have lost {loss}. {shift}" if line else f". A few moves later it has cost you {loss}. {shift}")
    elif missed_mate:
        motif = "Missed mate"
        why = f"{played_san} lets a forced mate go. {shift}"
    elif good["net"] >= 1 and good["net"] > bad["net"]:
        motif = "Missed material"
        why = f"{played_san} misses the chance to win {_swap(good['won'], good['lost'])}. {shift}"
    elif reply_san:
        motif = "Gave up the initiative"
        extra = f", which attacks {fork} at once" if fork else ", with check" if reply_san.endswith("+") else ""
        why = f"The strong answer to {played_san} is {reply_san}{extra}. {shift}"
    else:
        motif = "Weaker move"
        why = f"{played_san} is much weaker than {best_san}. {shift}"

    # What the better move does
    if missed_mate:
        idea = f"{best_san} forces mate."
    elif good["net"] >= 1:
        line = " ".join(good["sans"][:good["settled"]])
        idea = f"{best_san} wins {_swap(good['won'], good['lost'])}" + (
            "." if good["settled"] <= 1 else f" after {line}." if good["settled"] <= SHOWN_PLIES else " a few moves later.")
    elif walks_into_mate:
        idea = f"{best_san} stops the mate and keeps you {was}." if was != "getting mated" else f"{best_san} holds out longest."
    elif bad["net"] <= -1 and good["net"] >= 0:
        idea = f"{best_san} avoids that loss. You stay {was}."
    else:
        idea = f"{best_san} keeps you {was}."

    # A nudge that does not name the piece to move
    them = not board.turn
    in_danger = [NAMES[p.piece_type] for sq, p in board.piece_map().items()
                 if p.color == board.turn and p.piece_type in (2, 3, 4, 5) and board.is_attacked_by(them, sq)
                 and not board.is_attacked_by(board.turn, sq)]
    if missed_mate:
        hint = "There is a forced mate here. Go through every check."
    elif board.is_check():
        hint = "You are in check. Compare every legal way out before you pick one."
    elif board.gives_check(best) and board.is_capture(best):
        hint = "Look at captures that also give check."
    elif board.gives_check(best):
        hint = "Go through your checks. One of them is strong."
    elif board.is_capture(best):
        hint = "Go through every capture, also the ones that look odd at first."
    elif in_danger:
        hint = f"Your {in_danger[0]} is attacked and nothing defends it. Deal with that first."
    elif reply_san:
        hint = f"In the game your opponent could answer with {reply_san}. Find a move that takes that away."
    else:
        hint = "Ask what your opponent wants to play next, then stop it."

    return {
        "motif": motif, "hint_idea": hint, "why_bad": why.strip(), "best_idea": idea,
        "pv_uci": (best_line or [best_uci])[:6],
    }


def engine_lines(engine: Any, board: Any, played_uci: str, best_uci: str, depth: int) -> tuple[list[str], list[str]]:
    """The opponent's best line after the move played, and the best line after the better move."""
    import chess
    import chess.engine

    limit = chess.engine.Limit(depth=depth)
    out = []
    for uci in (played_uci, best_uci):
        b = board.copy()
        b.push(chess.Move.from_uci(uci))
        pv = [] if b.is_game_over() else engine.analyse(b, limit).get("pv") or []
        out.append([m.uci() for m in pv[:LINE_PLIES]])
    return out[0], [best_uci] + out[1][: LINE_PLIES - 1]


# ---------------------------------------------------------------------------
# Threats: what the opponent could do two or three moves ahead
# ---------------------------------------------------------------------------

def _balance_path(board: Any, line: list[str]) -> list[int]:
    """Material compared with the start after each half-move of `line`, for the side to move."""
    import chess

    me, b = board.turn, board.copy()

    def total() -> int:
        return sum(VALUES[p.piece_type] * (1 if p.color == me else -1) for p in b.piece_map().values())

    start, out = total(), []
    for uci in line:
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            break
        b.push(mv)
        out.append(total() - start)
    return out


def punished_after(board: Any, played_uci: str, reply_line: list[str], eval_after: str) -> int | None:
    """How many opponent moves it takes until the mistake has cost material or allowed mate; None if it does not."""
    if eval_after.startswith("-M"):
        return int(re.sub(r"\D", "", eval_after) or 1)
    line = [played_uci] + reply_line
    if _line_facts(board, line)["net"] > -1:
        return None
    path = _balance_path(board, line)
    # Look after each of the player's own answers, so a normal recapture is not a loss.
    mine = range(2, len(path), 2)
    first = next((i for i in mine if all(path[k] <= -1 for k in mine if k >= i)), None)
    return first // 2 if first else None


def find_threat(e: dict[str, Any]) -> dict[str, Any] | None:
    """A 'what does your opponent threaten?' drill from a mistake that was punished two or three moves later."""
    import chess

    if not e.get("reply_uci"):
        return None
    board = chess.Board(e["fen_before"])
    after = punished_after(board, e["played_uci"], e["reply_uci"], e["eval_after"])
    if after not in (2, 3) or e["reply_uci"][0][2:4] == e["played_uci"][2:4]:
        return None  # simply taking the piece that just moved is not a hidden threat
    note = explain(board, e["played_uci"], e["best_uci"], e["reply_uci"], e["line_uci"], e["eval_before"], e["eval_after"])
    if not note:
        return None
    best_san = board.san(chess.Move.from_uci(e["best_uci"]))
    board.push(chess.Move.from_uci(e["played_uci"]))
    reply = chess.Move.from_uci(e["reply_uci"][0])
    hint = ("It starts with a check." if board.gives_check(reply) else "It starts with a capture." if board.is_capture(reply)
            else "It starts with a quiet move: no check, no capture. Look for a move that attacks something.")
    fen, sans = board.fen(), []
    for uci in e["reply_uci"][:6]:
        mv = chess.Move.from_uci(uci)
        sans.append(board.san(mv))
        board.push(mv)
    return {
        "id": e["id"] + "t", "url": e["url"], "ply": e["ply"], "end_time": e.get("end_time"), "fen": fen, "color": e["color"],
        "move_tag": e["move_tag"], "played_uci": e["played_uci"], "opp_name": e["opp_name"], "clk": e.get("clk_before"),
        "line_uci": e["reply_uci"][:6], "line_san": sans, "hint": hint,
        "why": f"{note['why_bad']} Better was {best_san}.",
    }


def verify_threat(engine: Any, t: dict[str, Any], depth: int, win_prob: Any) -> bool:
    """Keep it only if few replies punish the move, and store all of those that do."""
    import chess
    import chess.engine

    infos = engine.analyse(chess.Board(t["fen"]), chess.engine.Limit(depth=depth), multipv=5)
    moves = [(i["pv"][0].uci(), win_prob(i["score"].relative.score(mate_score=1500))) for i in infos if i.get("pv")]
    good = [m for m, wp in moves if moves[0][1] - wp <= 5]
    t["accept"] = [t["line_uci"][0]] + [m for m in good if m != t["line_uci"][0]]
    return t["line_uci"][0] in good and len(good) <= 2


# ---------------------------------------------------------------------------
# Long-term history: a small record per checked game, kept for good
# ---------------------------------------------------------------------------

STAT_FIELDS = ("url", "end_time", "time_class", "color", "outcome", "result_code", "accuracy", "acpl",
               "phase_acc", "phase_acpl", "clk_at_30", "scoring", "evals")


def _bucket(v: float, edges: tuple[tuple[float, str], ...], last: str) -> str:
    return next((name for edge, name in edges if v <= edge), last)


def lead_runs(g: dict[str, Any], evals_white: list[int]) -> list[tuple[int, int]]:
    """Stretches of the player's own turns with a winning lead, as (first ply index, number of moves)."""
    sign = 1 if g["color"] == "white" else -1
    runs: list[tuple[int, int]] = []
    start, n = None, 0
    for i, p in enumerate(g["plies"]):
        if not p["mine"]:
            continue
        if i and sign * evals_white[i - 1] >= LEAD_CP:
            start, n = (i, 1) if start is None else (start, n + 1)
        elif start is not None:
            runs.append((start, n))
            start, n = None, 0
    if start is not None:
        runs.append((start, n))
    return [r for r in runs if r[1] >= LEAD_MIN_MOVES]


def game_stat(g: dict[str, Any], evals_white: list[int]) -> dict[str, Any]:
    """Everything the stats need from a checked game, without its moves."""
    by_clock: dict[str, list[int]] = {}
    by_think: dict[str, list[int]] = {}
    prev = None
    for p in g["plies"]:
        if not p["mine"]:
            continue
        bad = p.get("cls") in ("Blunder", "Mistake")
        if prev is not None:
            cell = by_clock.setdefault(_bucket(prev, ((30, "low"), (60, "mid")), "full"), [0, 0])
            cell[0] += bad
            cell[1] += 1
        if p.get("spent") is not None and p["fullmove"] > 8:
            cell = by_think.setdefault(_bucket(p["spent"], ((2, "2"), (5, "5"), (10, "10")), "more"), [0, 0])
            cell[0] += bad
            cell[1] += 1
        prev = p.get("clk") if p.get("clk") is not None else prev
    return {
        **{k: g.get(k) for k in STAT_FIELDS},
        "events": [{k: e.get(k) for k in ("severity", "phase", "clk_bucket", "time_sink")} for e in g.get("events", [])],
        "by_clock": by_clock, "by_think": by_think, "had_lead": bool(lead_runs(g, evals_white)),
    }


def find_won_position(g: dict[str, Any], evals_white: list[int]) -> dict[str, Any] | None:
    """Where a game that was not won turned winning: the start of the longest lead."""
    import chess

    runs = lead_runs(g, evals_white)
    if g["outcome"] == "win" or not runs:
        return None
    at, moves = max(runs, key=lambda r: r[1])
    board = chess.Board()
    clk = None
    for p in g["plies"][:at]:
        board.push(chess.Move.from_uci(p["uci"]))
        if p["mine"] and p.get("clk") is not None:
            clk = p["clk"]
    return {
        "id": f"{g['url']}#w{at + 1}", "url": g["url"], "ply": at + 1, "fen": board.fen(), "color": g["color"],
        "opp_name": g["opp_name"], "outcome": g["outcome"], "result_code": g["result_code"],
        "end_time": g["end_time"], "clk": clk, "lead_moves": moves,
        "lead_cp": (1 if g["color"] == "white" else -1) * evals_white[at - 1],
    }


def verify_won_position(engine: Any, pos: dict[str, Any], depth: int) -> bool:
    """Confirm the lead with a deeper look, and drop positions that are simply mate in a few."""
    import chess
    import chess.engine

    score = engine.analyse(chess.Board(pos["fen"]), chess.engine.Limit(depth=depth))["score"].relative
    if score.is_mate() and 0 < score.mate() <= 3:
        return False
    cp = score.score(mate_score=1500)
    pos["lead_cp"] = max(-1500, min(1500, cp))
    return cp >= LEAD_CP


# ---------------------------------------------------------------------------
# Openings by family, and how sure a difference is
# ---------------------------------------------------------------------------

def opening_family(name: str) -> str:
    """'D07 Queens Gambit Declined Chigorin Defense' → 'Chigorin against 1.d4'."""
    plain = re.sub(r"^[A-E]\d\d\s+", "", name).split("...")[0].strip()
    if "Chigorin" in plain and plain.startswith("Queens"):
        return "Chigorin against 1.d4"
    m = re.match(r"(.+?\b(?:Defense|Opening|Game|Gambit|Attack|System))\b", plain)
    family = m.group(1) if m else plain
    return re.sub(r"\s+Opening$", "", family) if family.startswith("Ruy Lopez") else family


def gap_is_real(p1: float | None, n1: int, p2: float | None, n2: int) -> bool:
    """Whether two score percentages differ by more than chance would explain (about 95% sure)."""
    if p1 is None or p2 is None or not n1 or not n2:
        return False
    return abs(p1 - p2) / 100 / math.sqrt(0.25 / n1 + 0.25 / n2) >= 1.96


# ---------------------------------------------------------------------------
# The rating goal
# ---------------------------------------------------------------------------

AVG_N = 20


def rolling_average(ratings: list[int], n: int = AVG_N) -> list[float | None]:
    return [sum(ratings[i - n + 1:i + 1]) / n if i >= n - 1 else None for i in range(len(ratings))]


def build_goal(
    goal: dict[str, Any], games: list[dict[str, Any]], stats: list[dict[str, Any]],
    previous: dict[str, Any] | None, now_ts: int, tz: Any,
) -> dict[str, Any]:
    """Progress towards the goal, judged by the average of the last 20 games so one peak means nothing."""
    mine = [g for g in games if g["time_class"] == goal["time_class"] and g["my_rating"] > 0]
    avgs = rolling_average([g["my_rating"] for g in mine])
    # Only two months of games are downloaded, so older points come from the last run.
    points = {d: v for d, v in (previous or {}).get("points", [])}
    for g, a in zip(mine, avgs):
        day = datetime.fromtimestamp(g["end_time"], tz=tz).date().isoformat()
        if a is not None and day >= goal["start_date"]:
            points[day] = round(a)
    current = next((round(a) for a in reversed(avgs) if a is not None), None)

    week = [g for g in mine if g["end_time"] >= now_ts - 7 * 86400]
    longest = run = 0
    prev_end = 0
    for g in week:
        run = run + 1 if g["end_time"] - prev_end <= 1800 else 1
        longest, prev_end = max(longest, run), g["end_time"]
    flagged = sum(g["outcome"] == "loss" and g["result_code"] == "timeout" for g in week)
    incr = sum("+" in str(g["time_control"]) for g in week)
    recent = sorted(stats, key=lambda s: -s["end_time"])
    leads = [s for s in recent if s.get("had_lead")][:30]
    kept = sum(s["outcome"] == "win" for s in leads)
    last20 = recent[:AVG_N]
    blunders = sum(e["severity"] == "Blunder" for s in last20 for e in s["events"])

    checks = []

    def check(name: str, value: str, aim: str, ok: bool) -> None:
        checks.append({"name": name, "value": value, "aim": aim, "ok": ok})

    if leads:
        check("Win your won games", f"{kept} of your last {len(leads)}", "aim for 8 in 10", kept >= 0.8 * len(leads))
    if last20:
        check("Blunders per game", f"{blunders / len(last20):.1f}", "aim for 1 or fewer", blunders <= len(last20))
    if week:
        check("Losses on time this week", f"{flagged} of {len(week)} games", "aim for 1 in 20 at most", flagged * 20 <= len(week))
        check("Games with an increment", f"{incr} of {len(week)}", "aim for at least half, like 3+2", incr * 2 >= len(week))
        check("Longest sitting", f"{longest} {'game' if longest == 1 else 'games'}", "aim for 6 or fewer", longest <= 6)
    return {**goal, "current": current, "points": sorted(points.items()), "checks": checks}


def on_track_rating(goal: dict[str, Any], day: date) -> float:
    """The straight line from the start to the target, for a given day."""
    a, b = date.fromisoformat(goal["start_date"]), date.fromisoformat(goal["end_date"])
    share = min(1.0, max(0.0, (day - a).days / max(1, (b - a).days)))
    return goal["start"] + share * (goal["target"] - goal["start"])
