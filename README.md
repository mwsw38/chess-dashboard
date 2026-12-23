# Chess Insights & Game Review (`go_lose_fast`)

Automated Daily & Weekly Stockfish 16 Chess.com analyzer, Game Review replayer, clock-pressure diagnostic, and interactive blunder simulator.

- **Live dashboard:** https://mwsw38.github.io/chess-dashboard/
- **Schedule:** Automatically refreshed every evening at 21:30 CET (`20:30 UTC`) via GitHub Actions with Stockfish 16.
- **Today:** the next due drill on a playable board (drag or tap), a five-step daily set, upcoming reviews, recent games as swing graphs, turning points and top leaks.
- **Games:** move-by-move review with a scrubbable evaluation graph, "fix this move" challenges, and play-on against in-browser **Stockfish 19 WASM** (1400/1600/1800/full strength).
- **Drills:** permanent drill bank, spaced repetition after 1/3/7/21 days, near-equal moves accepted, three levels of hints, `SFM2:` cross-device sync.
- **Stats:** rating, accuracy by phase, clock use, session and time-of-day scores, openings.
- **Design:** plain CSS inside `scripts/chess_trainer_template.html` (colours are the `:root` variables at the top), font bundled in `assets/` (SIL OFL). No external requests.
