"""Move, game and phase accuracy, calibrated to be close to Chess.com's own scores.

Each move is judged by how much winning chance it gave away. Moves from sharp positions weigh more,
known opening moves do not count, and the game and every phase are combined in the same way.
"""

from __future__ import annotations

import math
import statistics
from typing import Any

VERSION = 2  # raise it when scores change; older games are then checked again
CP_CLAMP = 1000
BOOK_MOVES = 6  # the first six full moves are known theory and are left out
DECAY = 0.055  # Lichess uses 0.04354; this is stricter, like Chess.com
MIN_WEIGHT, MAX_WEIGHT = 0.5, 12.0  # so quiet moves still count a little and one swing is not everything


def win_pct(cp: float) -> float:
    """Expected score (0 to 100) for an evaluation in centipawns."""
    cp = max(-CP_CLAMP, min(CP_CLAMP, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def move_accuracy(win_before: float, win_after: float) -> float:
    win_diff = max(0.0, win_before - win_after)
    return max(0.0, min(100.0, 103.1668 * math.exp(-DECAY * win_diff) - 3.1669))


def volatility_weights(wins: list[tuple[float, float]]) -> list[float]:
    """How much the winning chance moved around each move: from the player's previous move to the next one."""
    out = []
    for i in range(len(wins)):
        window = [w for pair in wins[max(0, i - 1):i + 2] for w in pair]
        out.append(max(MIN_WEIGHT, min(MAX_WEIGHT, statistics.pstdev(window))))
    return out


def combine(accs: list[float], weights: list[float]) -> float | None:
    """Volatility-weighted average. A harmonic mean was tried and lands far below Chess.com's scores."""
    if not accs:
        return None
    return sum(a * w for a, w in zip(accs, weights)) / sum(weights)


def score_game(moves: list[dict[str, Any]]) -> dict[str, Any]:
    """`moves` are the player's own: fullmove, phase, cp before and after (player's side), best (played the engine's move)."""
    wins = [(win_pct(m["before"]), win_pct(m["after"])) for m in moves]
    weights = volatility_weights(wins)
    rows = [
        (m["phase"], 100.0 if m["best"] else move_accuracy(*w), weight)
        for m, w, weight in zip(moves, wins, weights) if m["fullmove"] > BOOK_MOVES
    ]

    def total(phase: str | None) -> float | None:
        part = [(a, w) for p, a, w in rows if phase in (None, p)]
        value = combine([a for a, _ in part], [w for _, w in part])
        return None if value is None else round(value, 1)

    phases = {p: total(p) for p in ("Opening", "Middlegame", "Endgame")}
    return {"accuracy": total(None), "phase_acc": {p: v for p, v in phases.items() if v is not None}}
