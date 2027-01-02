"""📊 How the published reels do: what each one was made of and its numbers (RUN_DIR/reels.json), and what to learn.

Numbers are read 3, 7 and 30 days after publishing, so reels are compared at the same age. The owner gets a report
after 3 days; nothing is concluded from fewer reels than MIN_*."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from statistics import median

from . import texts

log = logging.getLogger("bot.reports")

DAY = 86400
CHECKS = (3, 7, 30)        # days after publishing
LATE = 2                   # days: numbers read later than this are not "after 3 days" any more
KEEP = 200
MIN_VIEWS = 50             # with fewer, shares of viewers mean nothing
MIN_OTHERS = 3             # reels to compare one reel with
MIN_REELS, MIN_GROUP = 8, 3     # to compare kinds of reels
CLEAR = 1.15               # times the usual that count as a difference


# ------------------------------------------------------------------------------- what is known
def _path() -> Path:
    return Path(os.environ.get("RUN_DIR", "/app/run")) / "reels.json"


def load() -> list[dict]:
    """Newest first."""
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = [e for e in data if isinstance(e, dict) and e.get("id") and e.get("at")] if isinstance(data, list) else []
    return sorted(found, key=lambda e: -e["at"])


def save(reels: list[dict]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(reels, key=lambda e: -e["at"])[:KEEP], ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)


def add(reel: dict) -> None:
    """One the bot published; it knows more about it than Instagram's list does."""
    save([reel] + [e for e in load() if e["id"] != reel["id"]])


def update(reel_id: str, **changes) -> dict | None:
    """checks: added to those it has."""
    reels = load()
    found = next((e for e in reels if e["id"] == reel_id), None)
    if found is None:
        return None
    if "checks" in changes:
        changes["checks"] = {**(found.get("checks") or {}), **changes["checks"]}
    found.update(changes)
    save(reels)
    return found


def merge(posts: list[dict]) -> None:
    """Reels published without the bot, or before it kept a list."""
    reels = load()
    known = {e["id"] for e in reels}
    new = [{"id": p["id"], "link": p["link"], "at": p["at"], "title": title_of(p["caption"])}
           for p in posts if p["id"] not in known]
    if new:
        save(reels + new)
        log.info("%d reel(s) found on Instagram", len(new))


def title_of(caption: str) -> str:
    line = next((" ".join(l.split()) for l in caption.splitlines() if l.strip()), "")
    return line[:60]


def due(reel: dict, now: float | None = None) -> list[int]:
    """The days whose numbers should be read now; 0: an older reel that was never looked at."""
    age = ((now or time.time()) - reel["at"]) / DAY
    checks = reel.get("checks") or {}
    if reel.get("gone"):
        return []
    days = [d for d in CHECKS if str(d) not in checks and d <= age < d + LATE]
    return days or ([0] if age > CHECKS[0] and not checks and not reel.get("now") else [])


# ------------------------------------------------------------------------------- what to learn
def latest(reel: dict) -> dict:
    known = [*(reel.get("checks") or {}).values(), *filter(None, [reel.get("now")])]
    return max(known, key=lambda m: m.get("read", 0), default={})


def at_first(reel: dict) -> dict:
    return (reel.get("checks") or {}).get(str(CHECKS[0])) or {}


def watched(reel: dict, m: dict) -> float | None:
    """The part of the reel an average view lasts (above 1: many watch it again)."""
    return m["watch_ms"] / 1000 / reel["seconds"] if m.get("watch_ms") and reel.get("seconds") else None


def kept(reel: dict, m: dict) -> float | None:
    """Saves and shares per view."""
    if not m.get("views") or ("saved" not in m and "shares" not in m):
        return None
    return (m.get("saved", 0) + m.get("shares", 0)) / m["views"]


def skipped(reel: dict, m: dict) -> float | None:
    return m.get("skip")


def usual(others: list[dict], measure) -> float | None:
    """The middle of the owner's other reels, when there are enough."""
    found = [v for e in others if latest(e).get("views", 0) >= MIN_VIEWS
             and (v := measure(e, latest(e))) is not None]
    return median(found) if len(found) >= MIN_OTHERS else None


def usual_views(others: list[dict]) -> float | None:
    found = [at_first(e)["views"] for e in others if at_first(e).get("views")]
    return median(found) if len(found) >= MIN_OTHERS else None


def advice(reel: dict, others: list[dict]) -> str:
    m = latest(reel)
    if m.get("views", 0) < MIN_VIEWS:
        return texts.ADVICE_FEW_VIEWS
    part = watched(reel, m)
    weak, strong, compared = [], [], False
    for measure, more_is_better, text in ((skipped, False, texts.ADVICE_OPENING), (watched, True, texts.ADVICE_SHORTER),
                                          (kept, True, texts.ADVICE_SAVE)):
        mine, normal = measure(reel, m), usual(others, measure)
        if mine is None or not normal:
            continue
        compared = True
        ratio = mine / normal if more_is_better else normal / mine if mine else 2.0
        if ratio <= 1 / CLEAR:
            weak.append((ratio, text))
        elif ratio >= CLEAR:
            strong.append(ratio)
    if weak:
        return min(weak)[1]
    if strong:
        return texts.ADVICE_GOOD
    if compared:
        return texts.ADVICE_USUAL
    return texts.ADVICE_HALF if part is not None and part < 0.5 else texts.ADVICE_EARLY


def _kinds(reel: dict) -> dict[str, str]:
    """What a reel is, in each way reels are compared. Nothing for a reel the bot did not make."""
    if not reel.get("template"):
        return {}
    seconds = reel.get("seconds") or 0
    return {"template": reel["template"],
            "length": texts.LENGTHS[0 if seconds <= 15 else 1 if seconds <= 30 else 2],
            "song": texts.WITH_SONG if reel.get("song") else texts.NO_SONG,
            "speech": texts.WITH_SPEECH if reel.get("speech") else texts.NO_SPEECH}


def comparisons(reels: list[dict]) -> list[str]:
    """Which kind of reel is seen more, by the views after the same 3 days."""
    reels = [e for e in reels if at_first(e).get("views") and _kinds(e)]
    if len(reels) < MIN_REELS:
        return []
    lines = []
    for way, label in texts.WAYS.items():
        groups: dict[str, list[float]] = {}
        for e in reels:
            groups.setdefault(_kinds(e)[way], []).append(at_first(e)["views"])
        ranked = sorted(((median(v), name, len(v)) for name, v in groups.items() if len(v) >= MIN_GROUP), reverse=True)
        if len(ranked) > 1 and ranked[0][0] >= CLEAR * ranked[-1][0]:
            (top, best, n), (low, worst, k) = ranked[0], ranked[-1]
            lines.append(texts.COMPARED.format(way=label, best=best, top=number(top), n=n,
                                               worst=worst, low=number(low), k=k))
    return lines


# ------------------------------------------------------------------------------- how it is told
def number(value: float) -> str:
    return f"{round(value):,}"


def name_of(reel: dict) -> str:
    return reel.get("title") or texts.NO_TITLE


def report(reel: dict, others: list[dict]) -> str:
    """What the owner gets 3 days after publishing."""
    m = latest(reel)
    lines = [texts.REPORT_HEAD.format(title=name_of(reel)), ""]
    if "views" in m:
        line = texts.REPORT_VIEWS.format(n=number(m["views"]))
        if m.get("reach"):
            line += texts.REPORT_REACH.format(n=number(m["reach"]))
        normal = usual_views(others)
        if normal and at_first(reel).get("views"):
            ratio = at_first(reel)["views"] / normal
            line += "\n" + (texts.VIEWS_MORE.format(x=f"{ratio:.1f}") if ratio >= CLEAR else
                            texts.VIEWS_LESS.format(n=number(normal)) if ratio <= 1 / CLEAR else texts.VIEWS_USUAL)
        lines.append(line)
    if m.get("watch_ms"):
        part = watched(reel, m)
        lines.append(texts.REPORT_WATCH.format(s=f"{m['watch_ms'] / 1000:.1f}") + (
            texts.REPORT_WATCH_OF.format(total=f"{reel['seconds']:.0f}", part=f"{part:.0%}") if part else ""))
    if "skip" in m:
        lines.append(texts.REPORT_SKIP.format(p=f"{m['skip']:.0f}%"))
    parts = [t.format(n=number(m[k])) for k, t in texts.REPORT_COUNTS.items() if k in m]
    if parts:
        lines.append(" · ".join(parts))
    return "\n".join(lines + ["", advice(reel, others)])


def _row(n: int, reel: dict, escape, tz) -> str:
    m = latest(reel)
    title = escape(name_of(reel))
    if reel.get("link"):
        title = f'<a href="{escape(reel["link"])}">{title}</a>'
    line = f"{n}. {title} · {datetime.fromtimestamp(reel['at'], tz):%d/%m}"
    facts = []
    if "views" in m:
        facts.append(f"👁️ {number(m['views'])}")
    if m.get("watch_ms"):
        part = watched(reel, m)
        facts.append(f"⏱️ {m['watch_ms'] / 1000:.1f}″" + (f" ({part:.0%})" if part else ""))
    if "skip" in m:
        facts.append(f"⏭️ {m['skip']:.0f}%")
    facts += [f"{mark} {number(m[k])}" for k, mark in (("saved", "🔖"), ("shares", "↗️")) if k in m]
    return line + "\n" + (" · ".join(facts) if facts else texts.NO_NUMBERS)


def summary(reels: list[dict], escape, tz, shown: int = 10) -> str:
    """/report, as HTML."""
    reels = [e for e in reels if not e.get("gone")]
    if not reels:
        return texts.REPORT_NOTHING
    lines = [texts.REPORT_LIST, ""]
    for n, reel in enumerate(reels[:shown], 1):
        lines += [_row(n, reel, escape, tz), ""]
    lines += [texts.REPORT_LEGEND, ""]
    found = comparisons(reels)
    if found:
        lines += [texts.COMPARED_HEAD, *map(escape, found), texts.COMPARED_NOTE]
    else:
        ready = sum(1 for e in reels if at_first(e).get("views") and _kinds(e))
        lines.append(texts.COMPARED_LATER.format(need=MIN_REELS, have=ready) if ready < MIN_REELS
                     else texts.COMPARED_SAME)
    newest = next((e for e in reels if latest(e)), None)
    if newest:
        lines += ["", advice(newest, [e for e in reels if e is not newest])]
    return "\n".join(lines)
