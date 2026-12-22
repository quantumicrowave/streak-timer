# Streak Timer
# Gamified question timer for Anki. Visual feedback only, no sound.

import html
import json
import math
import os
import re
import time
from datetime import date

from aqt import gui_hooks, mw
from aqt.qt import (
    QAction,
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLabel,
    QMenu,
    QSlider,
    QTextBrowser,
    QTimer,
    QVBoxLayout,
    Qt,
)
from aqt.utils import askUser, showInfo

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
STATS_PATH = os.path.join(ADDON_DIR, "user_files", "stats.json")

# Points per card: 1 to 100.
# Again scores 1 and a late card 0. Any other on-time card scores the sum of:
BASE_POINTS = 20  # for answering in time
DIFFICULTY_POINTS = 15  # at most, from the card's lapses and interval
GOOD_CHAIN_POINTS = 25  # from the third Good/Easy in a row
QUICK_POINTS = 20  # at most, for a card with both a quick reveal and a quick rating
QUICK_CHAIN_POINTS = 40  # at most, from the third such card in a row (replaces QUICK_POINTS)
MAX_POINTS = BASE_POINTS + DIFFICULTY_POINTS + GOOD_CHAIN_POINTS + QUICK_CHAIN_POINTS  # 100
QUICK_TAPER = 0.8  # the quick bonus shrinks linearly with time used, by this share at the limits
HISTORY_LIMIT = 200
SCORING_VERSION = 3  # best_run from another scoring version is not comparable
CHAIN_ARMS_AT = 3

# "Quick" limits: k * (base + per_char * L), L = answer chars + QUESTION_WEIGHT * question chars.
# k falls from 1 to QUICK_MIN_FACTOR along the same curve as the question timer.
REVEAL_BASE_MS, REVEAL_CHAR_MS = 1500, 40
RATE_BASE_MS, RATE_CHAR_MS = 700, 20
QUESTION_WEIGHT = 0.3
MAX_LENGTH = 300
QUICK_MIN_FACTOR = 0.6
# Longer cards get more question time: up to this share extra, reached at LENGTH_BONUS_FULL.
LENGTH_BONUS_MAX = 0.3
LENGTH_BONUS_FULL = 150
QUICK_MAX_SHARE = 0.5  # a quick limit is never more than this share of its deadline


# =========================
# CONFIG
# =========================
def get_config() -> dict:
    return mw.addonManager.getConfig(__name__)


def save_config(config: dict) -> None:
    mw.addonManager.writeConfig(__name__, config)
    QTimer.singleShot(0, rebuild_menu)


def _int(value, default: int) -> int:
    try:
        return int(value)
    except Exception:
        return default


def question_ms() -> int:
    return max(1000, _int(get_config()["question_threshold_ms"], 20000))


def answer_limit_ms() -> int:
    return max(0, _int(get_config()["answer_timeout_ms"], 40000))


def bar_width_percent() -> int:
    return min(100, max(10, _int(get_config()["bar_width_percent"], 55)))


def bar_position() -> str:
    return "bottom" if get_config()["bar_position"] == "bottom" else "inline"


def warning_percent() -> int:
    return min(90, max(5, _int(get_config()["warning_percent"], 30)))


def flash_percent() -> int:
    return min(warning_percent(), max(1, _int(get_config()["flash_percent"], 15)))


def streak_progress(streak: int) -> float:
    """0 at the start of a streak, 1 from `timer_reach_floor_cards` cards on (logarithmic):
        ln(1 + n/s) / ln(1 + N/s),   s = N/8
    """
    reach = _int(get_config()["timer_reach_floor_cards"], 40)
    if reach <= 0:
        return 0.0
    scale = reach / 8.0
    return min(1.0, math.log(1.0 + max(0, streak) / scale) / math.log(1.0 + reach / scale))


def effective_duration_ms(streak: int) -> int:
    """Question time for the next card: from the starting time down to the minimum."""
    cfg = get_config()
    base = question_ms()
    floor = min(base, max(1000, _int(cfg["min_question_threshold_ms"], 6000)))
    return int(max(floor, base - (base - floor) * streak_progress(streak)))


def length_factor(length: float) -> float:
    return 1.0 + LENGTH_BONUS_MAX * min(1.0, length / LENGTH_BONUS_FULL)


def visible_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(style|script)\b.*?</\1\s*>|<!--.*?-->", " ", markup)
    markup = re.sub(r"\[\[type:[^\]]*\]\]|\[sound:[^\]]*\]|\[anki:[^\]]*\]", " ", markup)
    markup = re.sub(r"<[^>]*>", " ", markup)
    return " ".join(html.unescape(markup).split())


def text_length(card) -> float:
    """Weighted length of the card. The answer side usually repeats the question
    (FrontSide), which is not counted a second time."""
    try:
        question = visible_text(card.question())
        full = card.answer()
        parts = re.split(r"""(?i)<hr[^>]*\bid=["']?answer\b[^>]*>""", full, maxsplit=1)
        answer = visible_text(parts[-1])
        if len(parts) == 1 and question and answer.startswith(question):
            answer = answer[len(question):].strip()
        for field in re.findall(r"\[\[type:([^\]]+)\]\]", parts[-1]):
            if "cloze:" not in field:
                answer += visible_text(card.note()[field.split(":")[-1]])
    except Exception:
        return 0.0
    return min(MAX_LENGTH, len(answer) + QUESTION_WEIGHT * len(question))


def quick_limits(length: float, streak: int):
    """(reveal limit, rating limit) in ms for counting as quick."""
    k = 1.0 - (1.0 - QUICK_MIN_FACTOR) * streak_progress(streak)
    return (int(k * (REVEAL_BASE_MS + REVEAL_CHAR_MS * length)),
            int(k * (RATE_BASE_MS + RATE_CHAR_MS * length)))


# =========================
# PERSISTENT STATS
# =========================
stats = None


def default_stats() -> dict:
    return {"best_run": 0, "best_run_date": "", "best_streak": 0,
            "scoring": SCORING_VERSION, "legacy_best_run": 0}


def load_stats() -> dict:
    global stats
    if stats is not None:
        return stats
    base = default_stats()
    try:
        with open(STATS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in base:
                if key in data:
                    base[key] = data[key]
            if data.get("scoring") != SCORING_VERSION:
                if _int(base["best_run"], 0) > 0:
                    base["legacy_best_run"] = base["best_run"]
                base["best_run"] = 0
                base["best_run_date"] = ""
                base["scoring"] = SCORING_VERSION
    except Exception:
        pass
    stats = base
    return stats


def save_stats() -> None:
    try:
        os.makedirs(os.path.dirname(STATS_PATH), exist_ok=True)
        with open(STATS_PATH, "w", encoding="utf-8") as f:
            json.dump(stats, f)
    except Exception:
        pass


# =========================
# SESSION
# =========================
class Run:
    """The streak and everything that lives and dies with it."""

    def __init__(self) -> None:
        self.streak = 0  # current streak length
        self.score = 0  # score of the current streak; resets when the streak breaks
        self.quick_chain = 0  # cards in a row with both a quick reveal and a quick rating
        self.good_chain = 0  # Good/Easy in a row
        self.beat_streak = False  # this streak already beat the longest-streak record
        self.beat_score = False  # this streak already beat the high score


class Session:
    """Statistics only. A new session never touches the streak."""

    def __init__(self) -> None:
        self.cards = 0
        self.in_time = 0
        self.late = 0
        self.again = 0
        self.best_streak = 0
        self.best_run = 0  # best streak score this session
        self.total_points = 0  # all points awarded this session
        self.think_ms = 0


run = Run()
session = Session()
history = []  # one entry per answered card, used to undo streak and score
pending = {}  # card id -> clocks and timing of a card that left the screen unanswered
left_review_at = None
undo_happened = False  # set by Anki's Undo, consumed by the next question shown


def new_session() -> None:
    global session
    session = Session()


def new_run() -> None:
    global run
    run = Run()
    del history[:]
    pending.clear()


def high_score() -> int:
    return max(_int(load_stats()["best_run"], 0), run.score)


def break_streak() -> int:
    """End the streak and reset its score. Returns the streak length that was lost."""
    lost = run.streak
    run.streak = 0
    run.score = 0
    run.quick_chain = run.good_chain = 0
    run.beat_streak = run.beat_score = False
    return lost


# =========================
# SCORING
# =========================
def advance_chains(s, ease: int, reveal_ms: int, answer_ms: int, limits) -> float:
    """Update the chains for an on-time card and return its chain points (0 to 65).

    The quick chain needs both a quick reveal and a quick rating. Again leaves it as it is and
    ends the Good/Easy chain; Hard ends only the Good/Easy chain.
    """
    if ease == 1:
        s.good_chain = 0
        return 0.0
    quick = reveal_ms <= limits[0] and answer_ms <= limits[1]
    s.quick_chain = s.quick_chain + 1 if quick else 0
    s.good_chain = s.good_chain + 1 if ease >= 3 else 0
    points = 0.0
    if quick:
        used = 0.5 * (max(0, reveal_ms) / limits[0] + max(0, answer_ms) / limits[1])
        full = QUICK_CHAIN_POINTS if s.quick_chain >= CHAIN_ARMS_AT else QUICK_POINTS
        points += full * (1.0 - QUICK_TAPER * used)
    if s.good_chain >= CHAIN_ARMS_AT:
        points += GOOD_CHAIN_POINTS
    return points


def compute_points(chain_points: float, lapses: int, ivl: int, ease: int) -> int:
    """Again 1; otherwise base + difficulty + chain points, never above MAX_POINTS."""
    if ease == 1:
        return 1
    lapse_part = min(1.0, max(0, lapses) / 5.0)
    ivl_part = min(1.0, math.log2(1.0 + max(0, ivl) / 7.0) / 5.0)
    difficulty = DIFFICULTY_POINTS * (0.55 * lapse_part + 0.45 * ivl_part)
    return max(1, min(MAX_POINTS, int(round(BASE_POINTS + difficulty + chain_points))))


# =========================
# CURRENT CARD
# =========================
class CardState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.active = False
        self.skipped = False
        self.carry = None  # clocks carried over from the attempt that was undone
        self.card_id = None
        self.reps = 0
        self.lapses = 0
        self.ivl = 0
        self.shown_at = 0.0  # when the question was really shown
        self.started = 0.0  # question clock origin (back-dated after Undo)
        self.duration_ms = 0
        self.limits = (0, 0)  # quick reveal and quick rating limits
        self.expired = False
        self.revealed = False
        self.revealed_at = 0.0
        self.reveal_ms = 0
        self.fraction = 0.0  # share of the question time left at reveal (for the bar)
        self.answer_expired = False
        self.answer_budget_ms = 0  # answer time available when the answer was revealed
        self.answer_total_ms = 0  # the full answer limit


cur = CardState()
expiry_timer = QTimer(mw)
expiry_timer.setSingleShot(True)
answer_timer = QTimer(mw)
answer_timer.setSingleShot(True)


def card_has_audio(card) -> bool:
    return bool(card.question_av_tags() or card.answer_av_tags())


def cancel_timers() -> None:
    expiry_timer.stop()
    answer_timer.stop()


# =========================
# HUD (injected into the reviewer webview)
# =========================
HUD_CSS = r"""
#st-host{
  --c:#5b8fd1; --w:0.7;
  display:flex; flex-direction:column; gap:5px;
  user-select:none; pointer-events:none; z-index:9999;
  font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; font-size:13px;
  color:inherit;
}
#st-host.bottom{
  position:fixed; left:0; right:0; bottom:14px; margin:0 auto;
  width:calc((100vw - 32px) * var(--w)); min-width:200px; max-width:calc(100vw - 32px);
}
#st-host.inline{
  position:relative; box-sizing:border-box; margin:22px auto 0;
  width:calc(100% * var(--w)); min-width:200px; max-width:100%;
}
#st-host.away{visibility:hidden}
#st-top{display:flex; align-items:baseline; justify-content:space-between; gap:12px}
#st-streak{display:flex; align-items:baseline; gap:8px}
#st-num,#st-score{font-size:15px; font-weight:600; line-height:1.2; font-variant-numeric:tabular-nums}
#st-num{color:var(--c)}
#st-pips{display:flex; align-self:center; align-items:center; gap:4px}
#st-pips i{box-sizing:border-box; width:7px; height:7px; border-radius:50%; border:1px solid rgba(128,128,128,.55)}
#st-pips i.p1{border-color:var(--c); background:linear-gradient(to top, var(--c) 50%, transparent 50%)}
#st-pips i.p2{border-color:var(--c); background:var(--c)}
#st-host.egg #st-pips i{animation:stHop .6s ease-in-out 4}
#st-host.egg #st-pips i:nth-child(2){animation-delay:.12s}
@keyframes stHop{0%,100%{transform:none; filter:none}50%{transform:translateY(-7px); filter:hue-rotate(160deg)}}
#st-scores{display:flex; align-items:baseline; gap:8px; font-variant-numeric:tabular-nums}
#st-scorebox{position:relative}
#st-gain{position:absolute; right:100%; margin-right:8px; top:0; font-size:12px; line-height:1.9; font-weight:600; white-space:nowrap; opacity:0; color:var(--c)}
#st-gain.zero{color:rgba(217,83,79,.9)}
#st-gain.show{animation:stGain 1.7s ease-out forwards}
#st-host.star #st-best{animation:stStar .7s ease-in-out 3}
@keyframes stGain{0%{opacity:0; transform:translateY(3px)}12%{opacity:.95; transform:none}70%{opacity:.95}100%{opacity:0}}
@keyframes stStar{0%,100%{transform:none; opacity:.55}50%{transform:scale(1.3); opacity:1; color:var(--c)}}
#st-best{display:inline-block; transform-origin:right center; font-size:12px; opacity:.55}
#st-track{
  position:relative; height:6px; border-radius:3px;
  background:rgba(128,128,128,.25);
  box-shadow:inset 0 0 0 1px rgba(128,128,128,.2);
}
#st-fill{position:absolute; left:0; top:0; bottom:0; width:100%; border-radius:3px; background:var(--c)}
#st-host.answer #st-fill{opacity:.55}
#st-host.danger #st-track{box-shadow:inset 0 0 0 1px rgba(255,80,80,.75), 0 0 12px rgba(255,60,60,.8)}
#st-host.flash #st-track{animation:stPulse .6s infinite}
#st-host.expired #st-track{background:rgba(217,83,79,.25); box-shadow:inset 0 0 0 1px rgba(217,83,79,.8)}
#st-alert{position:fixed; left:0; right:0; top:0; height:4px; background:#d9534f; z-index:10000; pointer-events:none; animation:stPulse .7s infinite}
#st-alert.lost{animation:none}
@keyframes stPulse{0%,100%{opacity:1}50%{opacity:.45}}
"""

HUD_JS = r"""
(() => {
  if (window.streakHUD) { return; }

  const CSS = __CSS__;
  const fmt = (n) => Number(n).toLocaleString();

  const hud = {
    host: null, els: null,
    dangerId: null, flashId: null, alertId: null, savedPadding: null,

    ensure(s) {
      const pos = (s && s.position === "inline" && document.getElementById("qa")) ? "inline" : "bottom";
      if (this.host && document.body && document.body.contains(this.host) && this.host.dataset.pos === pos) { return; }
      this.detach();
      if (!document.getElementById("st-style")) {
        const st = document.createElement("style");
        st.id = "st-style";
        st.textContent = CSS;
        document.head.appendChild(st);
      }
      const stale = document.getElementById("st-host");
      if (stale) { stale.remove(); }
      const host = document.createElement("div");
      host.id = "st-host";
      host.className = pos;
      host.dataset.pos = pos;
      host.innerHTML =
        '<div id="st-top">' +
          '<div id="st-streak"><span id="st-num">0</span><span id="st-pips"><i></i><i></i></span></div>' +
          '<div id="st-scores"><span id="st-scorebox"><span id="st-gain"></span><span id="st-score">0</span></span><span id="st-best"></span></div>' +
        '</div>' +
        '<div id="st-track"><div id="st-fill"></div></div>';
      if (pos === "inline") {
        document.getElementById("qa").insertAdjacentElement("afterend", host);
      } else {
        document.body.appendChild(host);
      }
      this.host = host;
      const q = (sel) => host.querySelector(sel);
      this.els = {
        num: q("#st-num"), pips: host.querySelectorAll("#st-pips i"), gain: q("#st-gain"), score: q("#st-score"), best: q("#st-best"),
        fill: q("#st-fill")
      };
    },

    detach() {
      if (this.host) { this.host.remove(); }
      this.host = null;
      this.els = null;
      this.restorePadding();
    },

    restorePadding() {
      if (document.body && this.savedPadding !== null) {
        document.body.style.paddingBottom = this.savedPadding;
      }
      this.savedPadding = null;
    },

    reserve() {
      if (!document.body || !this.host) { return; }
      if (this.host.dataset.pos !== "bottom") { this.restorePadding(); return; }
      if (this.savedPadding === null) { this.savedPadding = document.body.style.paddingBottom; }
      document.body.style.paddingBottom = (this.host.offsetHeight + 32) + "px";
    },

    render(s) {
      const h = this.host, e = this.els;
      h.style.setProperty("--w", s.width / 100);
      e.num.textContent = fmt(s.streak);
      s.pips.forEach((level, i) => { e.pips[i].className = level ? "p" + level : ""; });
      e.score.textContent = fmt(s.score);
      e.best.textContent = "\u2605 " + fmt(s.best);
      this.reserve();
    },

    warnAt(redIn, flashIn) {
      this.dangerId = setTimeout(() => {
        if (this.host) { this.host.classList.add("danger"); }
      }, Math.max(0, redIn));
      this.flashId = setTimeout(() => {
        if (this.host) { this.host.classList.add("flash"); }
      }, Math.max(0, flashIn));
    },

    stopTimers() {
      if (this.dangerId) { clearTimeout(this.dangerId); this.dangerId = null; }
      if (this.flashId) { clearTimeout(this.flashId); this.flashId = null; }
      if (this.alertId) { clearTimeout(this.alertId); this.alertId = null; }
    },

    showAlert(lost) {
      let a = document.getElementById("st-alert");
      if (!a) {
        if (!document.getElementById("st-style")) { return; }
        a = document.createElement("div");
        a.id = "st-alert";
        document.body.appendChild(a);
      }
      a.classList.toggle("lost", !!lost);
    },

    clearAlert() {
      const a = document.getElementById("st-alert");
      if (a) { a.remove(); }
    },

    start(p) {
      this.ensure(p.state);
      this.stopTimers();
      this.clearAlert();
      this.render(p.state);
      const h = this.host, e = this.els;
      h.classList.remove("danger", "flash", "expired", "away", "answer");
      const elapsed = p.elapsedMs || 0;
      const remaining = Math.max(0, p.durationMs - elapsed);
      e.fill.style.transition = "none";
      e.fill.style.width = (remaining / p.durationMs * 100) + "%";
      void e.fill.offsetWidth;
      e.fill.style.transition = "width " + remaining + "ms linear";
      e.fill.style.width = "0%";
      this.warnAt(remaining - p.durationMs * (p.state.warn / 100),
                  remaining - p.durationMs * (p.state.flash / 100));
    },

    reveal(p) {
      this.ensure(p.state);
      this.stopTimers();
      this.clearAlert();
      this.render(p.state);
      const h = this.host, e = this.els;
      h.classList.remove("danger", "flash");
      const warnDelay = Math.max(0, p.answerMs - p.answerWarnMs);
      if (!p.showBar) {
        h.classList.add("away");
        if (p.answerMs > 0 && !p.late) {
          this.alertId = setTimeout(() => this.showAlert(false), warnDelay);
        }
        return;
      }
      if (p.late) { return; }
      if (p.answerMs > 0) {
        h.classList.add("answer");
        e.fill.style.transition = "none";
        e.fill.style.width = (Math.min(1, p.answerMs / (p.answerTotalMs || p.answerMs)) * 100) + "%";
        void e.fill.offsetWidth;
        e.fill.style.transition = "width " + p.answerMs + "ms linear";
        e.fill.style.width = "0%";
        this.warnAt(warnDelay, p.answerMs - p.answerWarnMs * (p.state.flash / p.state.warn));
      } else {
        e.fill.style.transition = "none";
        e.fill.style.width = (p.fraction * 100) + "%";
      }
    },

    expire(p) {
      this.ensure(p.state);
      this.stopTimers();
      this.render(p.state);
      const h = this.host, e = this.els;
      h.classList.remove("danger", "flash", "away", "answer");
      h.classList.add("expired");
      // When the timer ran out on its own the bar is still finishing its last pixels: let it.
      if (!p.settle) {
        e.fill.style.transition = "none";
        e.fill.style.width = "0%";
      }
      if (p.answer && !p.showBar) {
        // The bar stays hidden on the answer side; only a fixed red line tells the time ran out.
        h.classList.add("away");
        this.showAlert(true);
      }
    },

    idle(p) {
      this.ensure(p.state);
      this.stopTimers();
      this.clearAlert();
      this.render(p.state);
      this.host.classList.remove("danger", "flash", "expired", "away", "answer");
      this.els.fill.style.transition = "none";
      this.els.fill.style.width = "0%";
    },

    answered(p) {
      this.ensure(p.state);
      this.stopTimers();
      this.clearAlert();
      this.render(p.state);
      const h = this.host, e = this.els;
      h.classList.remove("away", "answer");
      e.gain.textContent = p.gain > 0 ? "+" + p.gain : "0";
      e.gain.classList.toggle("zero", !(p.gain > 0));
      e.gain.classList.remove("show");
      void e.gain.offsetWidth;
      e.gain.classList.add("show");
      // Records: the dots hop for a new longest streak, the star pulses for a new high score.
      if (p.streakRecord) {
        h.classList.add("egg");
        setTimeout(() => { h.classList.remove("egg"); }, 2600);
      }
      if (p.scoreRecord) {
        h.classList.add("star");
        setTimeout(() => { h.classList.remove("star"); }, 2300);
      }
    },

    sync(p) { this.ensure(p.state); this.render(p.state); },

    setWidth(p) {
      if (!this.host) { return; }
      this.host.style.setProperty("--w", p.width / 100);
      this.reserve();
    },

    hide() {
      this.stopTimers();
      this.clearAlert();
      this.detach();
    },
  };

  window.streakHUD = hud;
})();
"""

HUD_BOOTSTRAP = HUD_JS.replace("__CSS__", json.dumps(HUD_CSS))


def _reviewer_web():
    if mw.state != "review":
        return None
    reviewer = getattr(mw, "reviewer", None)
    return getattr(reviewer, "web", None) if reviewer else None


def hud(method: str, payload: dict) -> None:
    if not get_config()["visual_timer_enabled"]:
        return
    web = _reviewer_web()
    if web is None:
        return
    web.eval(HUD_BOOTSTRAP + "\nwindow.streakHUD." + method + "(" + json.dumps(payload) + ");")


def hud_hide() -> None:
    web = _reviewer_web()
    if web is not None:
        web.eval("window.streakHUD && window.streakHUD.hide();")


def pip(chain: int) -> int:
    """0 no chain, 1 building, 2 paying the full chain bonus."""
    return 2 if chain >= CHAIN_ARMS_AT else min(1, chain)


def snapshot() -> dict:
    return {
        "streak": run.streak,
        "score": run.score,
        "best": high_score(),
        "pips": [pip(run.quick_chain), pip(run.good_chain)],
        "width": bar_width_percent(),
        "position": bar_position(),
        "warn": warning_percent(),
        "flash": flash_percent(),
    }


def expire_payload(answer: bool, settle: bool = False) -> dict:
    return {"state": snapshot(), "answer": answer, "settle": settle,
            "showBar": bool(get_config()["show_on_answer"])}


def reveal_payload() -> dict:
    answer_ms = 0
    answer_warn_ms = 0
    if answer_timer.isActive() and cur.answer_budget_ms > 0:
        spent = int((time.monotonic() - cur.revealed_at) * 1000)
        answer_ms = max(1, cur.answer_budget_ms - spent)
        answer_warn_ms = min(_int(get_config()["answer_warning_ms"], 5000), cur.answer_budget_ms // 2)
    return {
        "state": snapshot(),
        "fraction": cur.fraction,
        "late": cur.expired,
        "showBar": bool(get_config()["show_on_answer"]),
        "answerMs": answer_ms,
        "answerTotalMs": max(cur.answer_total_ms, answer_ms),
        "answerWarnMs": answer_warn_ms,
    }


def restore_hud() -> None:
    """Re-render the HUD for the current card after a setting changed."""
    if mw.state != "review":
        return
    if not cur.active:
        hud("sync", {"state": snapshot()})
    elif cur.skipped:
        hud("idle", {"state": snapshot()})
    else:
        if cur.expired or cur.answer_expired:
            hud("expire", expire_payload(cur.answer_expired))
        if cur.revealed:
            if not cur.answer_expired:
                hud("reveal", reveal_payload())
        elif not cur.expired:
            elapsed = int((time.monotonic() - cur.started) * 1000)
            hud("start", {"state": snapshot(), "durationMs": cur.duration_ms, "elapsedMs": elapsed})


# =========================
# UNDO
# =========================
def maybe_undo(card):
    """If this card is the last answered card shown again in its pre-answer state, the
    answer was undone: restore the streak, score and records to before that answer and
    return the history entry (with the timing to carry over), otherwise None."""
    if not history:
        return None
    top = history[-1]
    if top["card_id"] != card.id or top["reps"] != _int(getattr(card, "reps", 0), 0):
        return None
    history.pop()
    vars(run).update(top["run"])
    if top["session_ref"] is session:  # not across a statistics reset
        vars(session).update(top["session"])
    st = load_stats()
    st.clear()
    st.update(top["stats"])
    save_stats()
    return top


# =========================
# REVIEW HOOKS
# =========================
def on_undo(changes) -> None:
    global undo_happened
    undo_happened = True


def mark_expired() -> None:
    cur.expired = True
    break_streak()


def stash_current() -> None:
    """The card on screen is being replaced before it was answered (for example another card
    was brought back with Undo, or the card was redrawn). Remember its clocks and timing so it
    resumes where it left off when it comes back, instead of starting with a fresh timer."""
    if not cur.active or cur.skipped or cur.card_id is None or cur.duration_ms <= 0:
        return
    now = time.monotonic()
    c0 = cur.carry
    limit = answer_limit_ms()
    if cur.revealed:
        a_el = int((now - cur.revealed_at) * 1000)
        q_rem = max(0, cur.duration_ms - cur.reveal_ms)
        a_rem = max(0, cur.answer_budget_ms - a_el) if limit > 0 else 0
    else:
        a_el = 0
        q_rem = max(0, cur.duration_ms - int((now - cur.started) * 1000))
        a_rem = c0["a_rem_ms"] if c0 else (limit if limit > 0 else 0)
    carry = {
        "duration_ms": cur.duration_ms,
        "limits": cur.limits,
        "q_rem_ms": q_rem,
        "a_rem_ms": a_rem,
        "expired": cur.expired,
        "answer_expired": cur.answer_expired,
        "taken_ms": (c0["taken_ms"] if c0 else 0) + int((now - cur.shown_at) * 1000),
        "answer_acc_ms": (c0["answer_acc_ms"] if c0 else 0) + a_el,
    }
    pending[cur.card_id] = {"reps": cur.reps, "carry": carry}


def on_show_question(card) -> None:
    global left_review_at, undo_happened
    stash_current()
    cancel_timers()
    cur.reset()
    if card is None:
        return

    entry = maybe_undo(card) if undo_happened else None
    undo_happened = False
    stashed = pending.pop(card.id, None)

    cfg = get_config()
    minutes = _int(cfg["session_break_minutes"], 10)
    if left_review_at is not None and minutes > 0 and session.cards > 0:
        if time.time() - left_review_at > minutes * 60:
            new_session()
    left_review_at = None

    now = time.monotonic()
    cur.active = True
    cur.shown_at = now
    cur.card_id = card.id
    cur.reps = _int(getattr(card, "reps", 0), 0)
    cur.lapses = _int(getattr(card, "lapses", 0), 0)
    cur.ivl = _int(getattr(card, "ivl", 0), 0)

    if cfg["skip_cards_with_audio"] and card_has_audio(card):
        cur.skipped = True
        hud("idle", {"state": snapshot()})
        return

    carry = None
    if entry:
        carry = entry["carry"]
    elif stashed and stashed["reps"] == cur.reps:
        carry = stashed["carry"]
    if carry:
        # Undone or interrupted card: its clocks resume from where they were.
        cur.carry = carry
        cur.duration_ms = carry["duration_ms"]
        cur.limits = carry["limits"]
        remaining = carry["q_rem_ms"]
        cur.started = now - (cur.duration_ms - remaining) / 1000.0
        if carry["expired"] or remaining <= 0:
            cur.expired = True
            hud("expire", expire_payload(False))
            return
        hud("start", {"state": snapshot(), "durationMs": cur.duration_ms,
                      "elapsedMs": cur.duration_ms - remaining})
        expiry_timer.start(max(1, remaining))
        return

    length = text_length(card)
    cur.duration_ms = int(effective_duration_ms(run.streak) * length_factor(length))
    reveal_quick, rate_quick = quick_limits(length, run.streak)
    reveal_quick = min(reveal_quick, int(cur.duration_ms * QUICK_MAX_SHARE))
    if answer_limit_ms() > 0:
        rate_quick = min(rate_quick, int(answer_limit_ms() * QUICK_MAX_SHARE))
    cur.limits = (reveal_quick, rate_quick)
    cur.started = now
    hud("start", {"state": snapshot(), "durationMs": cur.duration_ms, "elapsedMs": 0})
    expiry_timer.start(cur.duration_ms)


def on_expire() -> None:
    expiry_timer.stop()
    if mw.state != "review" or not cur.active or cur.skipped or cur.revealed or cur.expired:
        return
    mark_expired()
    hud("expire", expire_payload(False, settle=True))


def on_show_answer(card) -> None:
    expiry_timer.stop()
    if not cur.active or cur.skipped or cur.revealed:
        return
    now = time.monotonic()
    ms = int((now - cur.started) * 1000)
    if not cur.expired and ms >= cur.duration_ms:
        mark_expired()
        hud("expire", expire_payload(False))
    cur.revealed = True
    cur.revealed_at = now
    cur.reveal_ms = ms
    cur.fraction = 0.0 if cur.expired else max(0.0, 1.0 - ms / float(cur.duration_ms))

    limit = answer_limit_ms()
    cur.answer_total_ms = limit
    cur.answer_budget_ms = limit
    if cur.carry and limit > 0:
        cur.answer_budget_ms = cur.carry["a_rem_ms"]
        if cur.carry["answer_expired"]:
            cur.answer_expired = True
    if limit > 0 and not cur.expired and not cur.answer_expired:
        if cur.answer_budget_ms <= 0:
            cur.answer_expired = True
            break_streak()
            hud("expire", expire_payload(True))
        else:
            answer_timer.start(cur.answer_budget_ms)
    hud("reveal", reveal_payload())


def on_answer_expire() -> None:
    answer_timer.stop()
    if mw.state != "review" or not cur.active or cur.skipped or not cur.revealed:
        return
    if cur.expired or cur.answer_expired:
        return
    cur.answer_expired = True
    break_streak()
    hud("expire", expire_payload(True, settle=True))


def on_will_answer(ease_tuple, reviewer, card):
    """After Undo, add the time of the earlier attempt(s) to the review time Anki records,
    so it holds the first attempt plus the redo instead of only the short redo."""
    try:
        if cur.active and cur.carry and cur.carry.get("taken_ms"):
            expected = cur.carry["taken_ms"] / 1000.0 + (time.monotonic() - cur.shown_at)
            card.timer_started = min(card.timer_started, time.time() - expected)
    except Exception:
        pass
    return ease_tuple


def on_did_answer(reviewer, card, ease) -> None:
    cancel_timers()
    if not cur.active or cur.skipped:
        cur.reset()
        return

    s = session
    st = load_stats()
    now = time.monotonic()

    answer_elapsed = int((now - cur.revealed_at) * 1000) if cur.revealed else 0
    limit = answer_limit_ms()
    if limit > 0 and not cur.expired and not cur.answer_expired:
        if answer_elapsed >= cur.answer_budget_ms:
            cur.answer_expired = True
            break_streak()

    # Timing of this card. After Undo the clocks continue, so it is the first attempt plus the redo.
    c0 = cur.carry
    answer_ms = (c0["answer_acc_ms"] if c0 else 0) + answer_elapsed
    reveal_ms = cur.reveal_ms
    carry = {
        "duration_ms": cur.duration_ms,
        "limits": cur.limits,
        "q_rem_ms": max(0, cur.duration_ms - reveal_ms),
        "a_rem_ms": max(0, cur.answer_budget_ms - answer_elapsed) if limit > 0 else 0,
        "expired": cur.expired,
        "answer_expired": cur.answer_expired,
        "taken_ms": (c0["taken_ms"] if c0 else 0) + int((now - cur.shown_at) * 1000),
        "answer_acc_ms": answer_ms,
    }
    history.append({
        "card_id": cur.card_id,
        "reps": cur.reps,
        "run": dict(vars(run)),
        "session": dict(vars(s)),
        "session_ref": s,
        "stats": dict(st),
        "carry": carry,
    })
    if len(history) > HISTORY_LIMIT:
        del history[0]

    on_time = cur.revealed and not cur.expired and not cur.answer_expired
    lapses, ivl, limits = cur.lapses, cur.ivl, cur.limits
    cur.reset()

    s.cards += 1
    s.think_ms += reveal_ms
    if ease == 1:
        s.again += 1
    if on_time:
        s.in_time += 1
    else:
        s.late += 1

    points = 0
    streak_record = score_record = False
    if on_time:
        prev_streak, prev_score = _int(st["best_streak"], 0), _int(st["best_run"], 0)
        chain_points = advance_chains(run, ease, reveal_ms, answer_ms, limits)
        points = compute_points(chain_points, lapses, ivl, ease)
        run.streak += 1
        run.score += points
        s.total_points += points
        s.best_streak = max(s.best_streak, run.streak)
        s.best_run = max(s.best_run, run.score)
        if run.streak > prev_streak:
            st["best_streak"] = run.streak
            if prev_streak > 0 and not run.beat_streak:
                run.beat_streak = streak_record = True
        if run.score > prev_score:
            st["best_run"] = run.score
            st["best_run_date"] = date.today().isoformat()
            if prev_score > 0 and not run.beat_score:
                run.beat_score = score_record = True

    save_stats()
    hud("answered", {"state": snapshot(), "gain": points,
                     "streakRecord": streak_record, "scoreRecord": score_record})


def on_state_change(new_state, old_state) -> None:
    global left_review_at
    if old_state == "review" and new_state != "review":
        cancel_timers()
        break_streak()  # a streak lives within one visit to the card screen
        cur.reset()
        pending.clear()
        left_review_at = time.time()


def on_profile_open() -> None:
    global left_review_at
    left_review_at = None
    load_stats()
    new_run()
    new_session()


# =========================
# MENU
# =========================
streak_menu = None


def set_option(key: str, value) -> None:
    config = get_config()
    config[key] = value
    if key == "question_threshold_ms":
        config["min_question_threshold_ms"] = min(config["min_question_threshold_ms"], value)
    elif key == "min_question_threshold_ms":
        config[key] = min(value, config["question_threshold_ms"])
    save_config(config)


def toggle_option(key: str) -> None:
    config = get_config()
    config[key] = not bool(config[key])
    save_config(config)
    if key == "visual_timer_enabled":
        if config[key]:
            restore_hud()
        else:
            hud_hide()
    elif key == "show_on_answer":
        restore_hud()


def set_position(value: str) -> None:
    set_option("bar_position", value)
    restore_hud()


def set_number_custom(key, scale, title, label, lo, hi, current) -> None:
    value, ok = QInputDialog.getInt(mw, title, label, current, lo, hi, 1)
    if ok:
        set_option(key, value * scale)


def add_number_menu(menu, title, key, presets, scale, unit, label, lo, hi, off=False) -> None:
    current = _int(get_config()[key], 0)
    shown = "off" if (off and current == 0) else f"{current // scale}{unit}"
    sub = menu.addMenu(f"{title} ({shown})")
    if off:
        add_action(sub, "Off", lambda checked=False: set_option(key, 0), checked=(current == 0))
    for v in presets:
        add_action(
            sub, f"{v}{unit}",
            lambda checked=False, v=v: set_option(key, v * scale),
            checked=(current == v * scale),
        )
    sub.addSeparator()
    add_action(
        sub, "Custom...",
        lambda checked=False: set_number_custom(key, scale, title, label, lo, hi, max(lo, current // scale)),
    )


def open_width_dialog() -> None:
    original = bar_width_percent()
    dlg = QDialog(mw)
    dlg.setWindowTitle("Bar Width")
    layout = QVBoxLayout(dlg)
    label = QLabel(f"Bar width: {original}% of window")
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(10, 100)
    slider.setValue(original)
    hint = QLabel("The bar resizes live while a card is on screen.")
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    layout.addWidget(label)
    layout.addWidget(slider)
    layout.addWidget(hint)
    layout.addWidget(buttons)

    def on_change(value: int) -> None:
        label.setText(f"Bar width: {value}% of window")
        hud("setWidth", {"width": value})

    slider.valueChanged.connect(on_change)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)

    if dlg.exec():
        set_option("bar_width_percent", int(slider.value()))
    else:
        hud("setWidth", {"width": original})


def show_session_stats() -> None:
    s = session
    st = load_stats()
    pct = round(100 * s.in_time / s.cards) if s.cards else 0
    avg = (s.think_ms / s.cards / 1000.0) if s.cards else 0.0
    record_date = f" ({st['best_run_date']})" if st["best_run_date"] else ""
    showInfo(
        "Current session\n"
        f"  Cards answered: {s.cards}\n"
        f"  On time: {s.in_time} ({pct}%)\n"
        f"  Late: {s.late}\n"
        f"  Again: {s.again}\n"
        f"  Total points: {s.total_points:,}\n"
        f"  Best streak: {s.best_streak}\n"
        f"  Best run score: {s.best_run:,}\n"
        f"  Average time to reveal: {avg:.1f}s\n"
        f"  Current streak: {run.streak} (score {run.score:,})\n"
        f"  Next question time before length allowance: {effective_duration_ms(run.streak) / 1000.0:.1f}s\n\n"
        "All time\n"
        f"  High score (best run): {high_score():,}{record_date}\n"
        f"  Longest streak: {st['best_streak']}",
        title="Streak Timer",
    )


def reset_session() -> None:
    new_session()


def reset_high_scores() -> None:
    global stats
    if not askUser("Reset the high score and longest streak? This cannot be undone."):
        return
    stats = default_stats()
    save_stats()
    del history[:]
    pending.clear()
    restore_hud()


def about_html() -> str:
    cfg = get_config()
    base = question_ms()
    floor = min(base, max(1000, _int(cfg["min_question_threshold_ms"], 6000)))
    reach = _int(cfg["timer_reach_floor_cards"], 40)
    limit = answer_limit_ms()
    if reach > 0 and base > floor:
        shrink = f"and shrinks with your streak to {floor / 1000:g} s at {reach} cards"
        tighten = f"Both tighten to {QUICK_MIN_FACTOR:.0%} by {reach} cards."
    else:
        shrink = "and stays constant"
        tighten = "Both tighten with your streak." if reach > 0 else "Both stay constant."
    rating_deadline = (f"You then have {limit / 1000:g} s to rate it." if limit
                       else "Rating has no time limit.")
    return f"""
<h2>Streak Timer</h2>
<p>Keep a streak by answering in time. Score points by answering quickly, accurately and
consistently. The high score is the best score built within a single streak.</p>
<h3>Keeping the streak</h3>
<p>The time to reveal an answer starts at {base / 1000:g} s {shrink}. Longer cards get up to
{LENGTH_BONUS_MAX:.0%} more. {rating_deadline} Missing a deadline, or leaving the review screen
(finishing a deck included), ends the streak.</p>
<h3>Points</h3>
<p>Each card scores from 1 to {MAX_POINTS}. Again scores 1, and a card answered too late scores
nothing and ends the streak. Any other card adds up:</p>
<ul>
<li><b>{BASE_POINTS}</b> for answering in time</li>
<li><b>up to {DIFFICULTY_POINTS}</b> for difficulty (the card's lapses and interval)</li>
<li><b>{GOOD_CHAIN_POINTS}</b> for Good or Easy from the third in a row</li>
<li><b>up to {QUICK_POINTS}</b> for a card with both a quick reveal and a quick rating, or
<b>up to {QUICK_CHAIN_POINTS}</b> from the third such card in a row</li>
</ul>
<h3>What counts as quick</h3>
<p>Reveal within {REVEAL_BASE_MS / 1000:g} s plus {REVEAL_CHAR_MS / 1000:g} s per character, rate
within {RATE_BASE_MS / 1000:g} s plus {RATE_CHAR_MS / 1000:g} s per character. Characters are the
answer's plus {QUESTION_WEIGHT:g} of the question's, up to {MAX_LENGTH}. {tighten} Neither exceeds
half of its deadline. Both must be met for the bonus. The faster you are, the larger it is: just
inside the limits it is worth a fifth of an instant response.</p>
<p>Again earns no bonuses, leaves the quick chains as they are and ends the Good / Easy chain. Hard ends only the
Good / Easy chain. A card that is not quick on both sides ends the quick chain. Losing the streak
ends them all.</p>
<h3>The dots beside your streak</h3>
<p>Left: quick chain. Right: Good / Easy chain. Empty means no chain, half means building, solid
means the chain bonus is active. After each rating the points it earned appear beside your score.
Beating your longest streak makes the dots hop, and beating your high score makes the star pulse.</p>
<h3>Undo</h3>
<p>Undo restores streak, score and chains. The clocks resume where they were, so it grants no
extra time.</p>
"""


def show_about() -> None:
    dlg = QDialog(mw)
    dlg.setWindowTitle("About Streak Timer")
    layout = QVBoxLayout(dlg)
    text = QTextBrowser(dlg)
    text.setHtml(about_html())
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dlg.reject)
    layout.addWidget(text)
    layout.addWidget(buttons)
    dlg.resize(520, 600)
    dlg.exec()


def add_action(menu: QMenu, label: str, callback, checked=None) -> None:
    action = QAction(label, menu)
    if checked is not None:
        action.setCheckable(True)
        action.setChecked(bool(checked))
    action.triggered.connect(callback)
    menu.addAction(action)


def build_menu() -> None:
    global streak_menu
    cfg = get_config()
    menu = QMenu("Streak Timer", mw)

    add_action(menu, "Show Timer and Score", lambda checked=False: toggle_option("visual_timer_enabled"),
               checked=cfg["visual_timer_enabled"])

    menu.addSeparator()
    add_number_menu(menu, "Question Time", "question_threshold_ms", (10, 12, 15, 20, 30),
                    1000, "s", "Seconds allowed to reveal the answer:", 1, 3600)
    add_number_menu(menu, "Answer Time Limit", "answer_timeout_ms", (30, 40, 50, 60),
                    1000, "s", "Seconds allowed between revealing the answer and rating it:", 5, 3600, off=True)

    menu.addSeparator()
    add_number_menu(menu, "Minimum Time", "min_question_threshold_ms", (4, 6, 8, 10, 12),
                    1000, "s", "Shortest question time the streak can reach, in seconds:", 1, 600)
    add_number_menu(menu, "Cards to Reach Minimum", "timer_reach_floor_cards", (30, 40, 60, 80, 120),
                    1, "", "Streak length at which the question time reaches its minimum:", 1, 1000, off=True)

    menu.addSeparator()
    add_action(menu, f"Bar Width ({bar_width_percent()}%)...", lambda checked=False: open_width_dialog())
    pos_menu = menu.addMenu("Bar Position")
    add_action(pos_menu, "Bottom of Window", lambda checked=False: set_position("bottom"),
               checked=(bar_position() == "bottom"))
    add_action(pos_menu, "Under the Card", lambda checked=False: set_position("inline"),
               checked=(bar_position() == "inline"))
    add_action(menu, "Show Bar on Answer Side", lambda checked=False: toggle_option("show_on_answer"),
               checked=cfg["show_on_answer"])

    menu.addSeparator()
    add_action(menu, "Session Stats...", lambda checked=False: show_session_stats())
    add_action(menu, "Reset Session Stats", lambda checked=False: reset_session())
    add_action(menu, "Reset High Scores...", lambda checked=False: reset_high_scores())
    menu.addSeparator()
    add_action(menu, "About...", lambda checked=False: show_about())

    mw.menuBar().addMenu(menu)
    streak_menu = menu


def rebuild_menu() -> None:
    if streak_menu is not None:
        mw.menuBar().removeAction(streak_menu.menuAction())
        streak_menu.deleteLater()
    build_menu()


# =========================
# HOOKS
# =========================
expiry_timer.timeout.connect(on_expire)
answer_timer.timeout.connect(on_answer_expire)
gui_hooks.reviewer_did_show_question.append(on_show_question)
gui_hooks.reviewer_did_show_answer.append(on_show_answer)
gui_hooks.reviewer_did_answer_card.append(on_did_answer)
gui_hooks.reviewer_will_answer_card.append(on_will_answer)
gui_hooks.state_did_change.append(on_state_change)
gui_hooks.state_did_undo.append(on_undo)
gui_hooks.profile_did_open.append(on_profile_open)

rebuild_menu()
