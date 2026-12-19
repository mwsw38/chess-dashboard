# Chess Insights & Game Review (`go_lose_fast`)

Automated Daily & Weekly Stockfish 16 Chess.com analyzer, Game Review replayer, clock-pressure diagnostic, and interactive blunder simulator.

- **Live dashboard:** https://mwsw38.github.io/chess-dashboard/
- **Schedule:** Automatically refreshed every evening at 21:30 CET (`20:30 UTC`) via GitHub Actions with Stockfish 16.
- **Features:** Daily (24h) / Weekly (7d) / 60-Day switcher with Week-over-Week deltas, Honest Bullet Volume & Screen-Time mirror, Opening First-Mistake audit (moves 1–20), Accuracy %, `[%clk]` time-trouble blunder detection, session fatigue & time-of-day charts, Chess.com-style Game Review with live in-browser **Stockfish 19 WASM** simulator (selectable 1400/1600/1800/Max Elo + live eval bar & best-move arrow), and cross-device `SFM1:` blunder queue sync.
