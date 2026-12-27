# Chess Insights & Game Review (`go_lose_fast`)

Automated Daily & Weekly Stockfish Chess.com analyzer, Game Review replayer, clock-pressure diagnostic, and interactive blunder simulator.

- **Live dashboard:** https://mwsw38.github.io/chess-dashboard/
- **Schedule:** Refreshed once a day via GitHub Actions. It is queued for 20:30 UTC, but GitHub often starts it hours late, so expect new data overnight (Vienna time).
- **Today:** the next due drill on a playable board (drag or tap), a five-step daily set, upcoming reviews, the rating goal with a weekly checklist, recent games as swing graphs, turning points and top leaks.
- **Games:** move-by-move review with a scrubbable evaluation graph, "fix this move" challenges, and play-on against in-browser **Stockfish 19 WASM** (1400/1600/1800/full strength).
- **Drills:** permanent drill bank, spaced repetition after 1/3/7/21 days, near-equal moves accepted, threat drills (find the reply that punishes your move two or three moves later), three levels of hints, won positions to win again against the bot, progress sent to another device as a link.
- **Stats:** rating, accuracy by phase, clock use, session and time-of-day scores, openings.
- **Design:** plain CSS inside `scripts/chess_trainer_template.html` (colours are the `:root` variables at the top), font bundled in `assets/` (SIL OFL). No external requests.
- **Goal:** set in `data/goal.json` (start, target, stretch, dates). Progress is the average of the last 20 games.
- **Coach texts:** `scripts/coaching.py` builds them from engine lines, so every claim can be replayed on the board.
- **History:** every checked game leaves a small record in `game_stats` (`data/chess-data.json`). Quiet nights also check older games, until the 60-day stats cover all of them. `data/history-seed.json` holds the records recovered from earlier versions.
- **Keyboard:** Tab to a board, arrows to move, Enter to pick up and put down, Escape to let go.
- **Engine:** the nightly run downloads the official Stockfish 19 (checksum verified, cached) and gives it 150,000 positions per move. Drills are verified at depth 16.
- **Accuracy:** `scripts/accuracy.py`. Calibrated against Chess.com's own scores of reviewed games: winning chance lost per move, first six moves left out, sharp moments weigh more, same method for game and phases. Raise `VERSION` there after a change and older games are checked again.
