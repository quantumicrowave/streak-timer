**answer_timeout_ms**: the streak breaks if this long passes between revealing the answer and rating it (default 40000). The clock starts when the answer is revealed and does not include the question time. It applies from the first card, including when no streak is running yet; a card rated after the limit does not count as on time. 0 disables.

**answer_warning_ms**: a red line pulses along the top of the window this long before the answer time limit ends (default 5000). Not shown when the bar is shown on the answer side.

**bar_position**: `bottom` (fixed to the bottom of the window) or `inline` (directly under the card).

**bar_width_percent**: width of the display relative to the window, 10 to 100.

**flash_percent**: the bar starts pulsing when this percent of the question time is left, after it has already turned red (default 15, never higher than warning_percent). On the answer side the same two stages follow answer_warning_ms, scaled by the ratio of flash_percent to warning_percent.

**min_question_threshold_ms**: the question timer never goes below this (default 6000). If the question time is set lower than this, the question time is used and the minimum is lowered to match.

**question_threshold_ms**: starting time allowed to reveal the answer, in milliseconds.

**session_break_minutes**: leaving the reviewer longer than this starts a new session for Session Stats. Leaving the reviewer always ends the streak, however briefly. 0 disables.

**show_on_answer**: keep the bar visible on the answer side. It then drains over the answer time limit.

**skip_cards_with_audio**: no timer and no streak effect for cards containing [sound:] tags.

**timer_reach_floor_cards**: streak length at which the question timer reaches the minimum. The timer follows a logarithmic curve: it shrinks on every card, by a smaller amount each time. 0 keeps the timer constant (default 40).

**visual_timer_enabled**: show the bar and score. Tracking continues when hidden.

**warning_percent**: the bar outline turns red when this percent of the question time is left (default 30).

The score belongs to the current streak and resets to zero when the streak breaks (timeout, answer timeout, or leaving the reviewer, finishing a deck included). The high score is the best single streak score. Session totals appear under Session Stats.

**Points** for an on-time card range from 1 to 100. Again scores 1; a card answered late scores 0 and breaks the streak. Any other card adds up:

- 20 for answering in time
- up to 15 for difficulty (the card's lapses and interval)
- 25 for Good or Easy from the third in a row
- up to 20 for a card with both a quick reveal and a quick rating, or up to 40 from the third such card in a row. The bonus is full for an instant response and falls steadily to a fifth at the limits.

Again leaves the quick chain unchanged and ends the Good/Easy chain. Hard ends only the Good/Easy chain. A card that is not quick on both sides ends the quick chain. Breaking the streak ends both chains.

**Indicator** (beside the streak): two dots for the quick chain and the Good/Easy chain, empty without a chain, half while building, solid once chained. After each rating the points it earned appear briefly beside the score. Beating your longest streak makes the dots hop; beating your high score makes the star pulse (neither happens while the record is still zero).

**Quick** depends on text length, L = answer characters + 0.3 x question characters (at most 300): reveal within 1.5 s + 0.04 s x L, rate within 0.7 s + 0.02 s x L. Both limits shrink to 60% along the same curve as the question timer (constant if `timer_reach_floor_cards` is 0). Neither limit is ever more than half of its deadline (question time or answer time limit). The constants are at the top of `__init__.py`.

Longer cards get up to 30% more question time, reached at a weighted length of 150.

The high score from earlier scoring systems is kept in `user_files/stats.json` as `legacy_best_run`, and the high score starts again from zero. The longest streak is kept.

Undo restores the streak and score, and the card resumes with the time it had left when it was graded: the question and answer clocks keep running, so undoing with little time left can cost the streak. The card is scored and recorded with the time of the first attempt plus the redo: the clocks continue from where they were when it was graded, and Anki records the same total review time.

A card that leaves the screen unanswered (for example when you undo several cards in a row, or the card is redrawn after an edit) keeps its clocks and timing and resumes where it stopped when it comes back. Leaving the reviewer clears this.
