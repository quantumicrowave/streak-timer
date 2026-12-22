# Streak Timer

An Anki add-on that turns reviewing into a streak game: answer in time to keep the streak, answer quickly and consistently to score points.

- A timer bar counts down the time to reveal each answer. It shrinks as your streak grows, with a small allowance for longer cards.
- Each card scores 1 to 100 points: a base for answering in time, a difficulty share, a Good/Easy chain bonus and a quick-answer chain bonus that needs both a quick reveal and a quick rating.
- Two small dots beside the streak show your quick chain and Good/Easy chain. The points of the card you just rated appear briefly beside the score.
- The high score is the best score within a single streak. Beating your longest streak makes the dots hop; beating your high score makes the star pulse.
- Leaving the review screen, missing a deadline or finishing a deck ends the streak. Undo restores the streak, score and chains without giving extra time.

The full rules are in the **Streak Timer > About** menu inside Anki and in [`config.md`](config.md). All scoring constants are at the top of `__init__.py`.

## Install

Download `streak_timer.ankiaddon` from the latest release and open it, or copy `__init__.py`, `manifest.json`, `config.json` and `config.md` into a folder named `streak_timer` inside your Anki `addons21` folder. Restart Anki.

Requires Anki 23.10 or newer (`min_point_version` 231000).

## License

[The Unlicense](LICENSE): public domain, no conditions.
