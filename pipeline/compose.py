"""Write the HyperFrames project for a reel: footage + animated captions + hook title + branding."""

from __future__ import annotations

import html
import json
import math
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import align
from .media import HEIGHT, WIDTH, PipelineError
from .plan import OUTRO_SECONDS, EditPlan
from .transcribe import Word, to_lines


@dataclass
class TimedWord:
    start: float  # reel time
    end: float
    text: str


@dataclass
class Line:
    start: float
    end: float
    words: list[TimedWord]


# ------------------------------------------------------------------------------- captions
def _reel_words(plan: EditPlan, timed: list[tuple[float, float, str]]) -> list[TimedWord]:
    """Source-timed words of one line → reel time. Words cut out of the reel at the line's ends are
    dropped; one inside the line (a word the cut skips) shares the time of the word before it."""
    mapped: list[TimedWord | None] = []
    for start, end, text in timed:
        pieces = plan.map_span(start, end)
        mapped.append(TimedWord(pieces[0][0], pieces[-1][1], text) if pieces else None)
    keep = [i for i, w in enumerate(mapped) if w is not None]
    if not keep:
        return []
    out: list[TimedWord] = []
    for i in range(keep[0], keep[-1] + 1):
        w = mapped[i]
        if w is None:                                   # between two kept words: squeeze in after the last
            prev = out[-1]
            mid = round((prev.start + prev.end) / 2, 3)
            out[-1] = TimedWord(prev.start, mid, prev.text)
            w = TimedWord(mid, prev.end, timed[i][2])
        out.append(w)
    return out


def caption_lines(plan: EditPlan, words: list[Word], reel_duration: float) -> list[Line]:
    """Caption lines in reel time. The editor's corrected lines take each word's time from the transcript
    (`align`), so the highlight follows the voice; without them the transcript words are grouped."""
    lines: list[Line] = []
    if plan.caption_lines is not None:
        used: set[int] = set()
        for cl in sorted(plan.caption_lines, key=lambda c: c.start):
            timed = _reel_words(plan, align.timed_line(cl.text, cl.start, cl.end, words, used))
            if timed:
                lines.append(Line(timed[0].start, timed[-1].end, timed))
    else:
        reel_words: list[Word] = []
        for w in words:
            pieces = plan.map_span(w.start, w.end)
            if pieces:
                reel_words.append(Word(pieces[0][0], pieces[-1][1], w.text, w.p))
        for group in to_lines(reel_words):
            lines.append(Line(group[0].start, group[-1].end,
                              [TimedWord(w.start, w.end, w.text) for w in group]))

    lines.sort(key=lambda ln: ln.start)
    for i, ln in enumerate(lines):  # hold each line a little, never overlapping the next one
        nxt = lines[i + 1].start if i + 1 < len(lines) else reel_duration
        ln.end = min(max(ln.end + 0.25, ln.start + 0.7), nxt, reel_duration)
    return [ln for ln in lines if ln.end - ln.start >= 0.2 and ln.start < reel_duration]


# ------------------------------------------------------------------------------- html
CSS = """
@font-face { font-family: "Heebo"; font-weight: 800; src: url("fonts/heebo-hebrew-800-normal.woff2") format("woff2"); unicode-range: U+0590-05FF, U+200C-2010, U+20AA, U+25CC, U+FB1D-FB4F; }
@font-face { font-family: "Heebo"; font-weight: 900; src: url("fonts/heebo-hebrew-900-normal.woff2") format("woff2"); unicode-range: U+0590-05FF, U+200C-2010, U+20AA, U+25CC, U+FB1D-FB4F; }
@font-face { font-family: "Heebo"; font-weight: 800; src: url("fonts/heebo-latin-800-normal.woff2") format("woff2"); unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+2000-206F, U+2074, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD; }
@font-face { font-family: "Heebo"; font-weight: 900; src: url("fonts/heebo-latin-900-normal.woff2") format("woff2"); unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+2000-206F, U+2074, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD; }
@font-face { font-family: "Heebo"; font-weight: 800; src: url("fonts/rubik-cyrillic-800-normal.woff2") format("woff2"); unicode-range: U+0301, U+0400-045F, U+0490-0491, U+04B0-04B1, U+2116; }
@font-face { font-family: "Heebo"; font-weight: 900; src: url("fonts/rubik-cyrillic-900-normal.woff2") format("woff2"); unicode-range: U+0301, U+0400-045F, U+0490-0491, U+04B0-04B1, U+2116; }
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { width: %(w)dpx; height: %(h)dpx; overflow: hidden; background: #000; }
body { font-family: "Heebo", sans-serif; }
.clip { position: absolute; inset: 0; }
#footage { width: 100%%; height: 100%%; object-fit: cover; }
.cap {
  inset: auto; left: 70px; right: 70px; bottom: 560px;
  text-align: center; font-weight: 900; font-size: 84px; line-height: 1.12;
  color: %(text)s; -webkit-text-stroke: 14px %(stroke)s; paint-order: stroke fill;
  text-shadow: 0 8px 24px rgba(0,0,0,.45);
}
.cap.center { bottom: 900px; }
.cap .w { display: inline-block; margin: 0 0.1em; transform-origin: 50%% 60%%; }
.hook { inset: auto; left: 70px; right: 70px; top: 330px; text-align: center; }
.hook .box {
  display: inline-block; max-width: 940px; padding: 22px 40px 28px; border-radius: 22px;
  background: %(hook_bg)s; color: %(hook_text)s; text-align: center;
  font-weight: 900; font-size: 92px; line-height: 1.08; box-shadow: 0 16px 40px rgba(0,0,0,.35);
}
.brand { inset: auto; top: 120px; right: 56px; }
.brand.tag { font-weight: 800; font-size: 34px; color: #fff; opacity: .9;
  text-shadow: 0 3px 10px rgba(0,0,0,.6); direction: ltr; }
.brand.logo { top: 110px; height: 96px; width: auto; opacity: .92; }
.card { inset: auto; left: 90px; right: 90px; top: 600px; text-align: center; }
.card .box {
  display: inline-block; max-width: 900px; padding: 18px 34px 22px; border-radius: 18px;
  background: rgba(0,0,0,.78); color: #fff; border-bottom: 10px solid %(accent)s;
  font-weight: 900; font-size: 66px; line-height: 1.15; text-align: center;
}
.badge { inset: auto; top: 200px; left: 60px; width: 180px; height: 180px; }
.badge svg, .arrow svg { display: block; filter: drop-shadow(0 8px 16px rgba(0,0,0,.5)); }
.outro {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 36px;
  background: rgba(0,0,0,.72); text-align: center; padding: 0 80px;
}
.outro .big { font-weight: 900; font-size: 118px; line-height: 1.1; color: %(accent)s; }
.outro .small { font-weight: 800; font-size: 52px; color: #fff; direction: ltr; }
"""

BADGE = {
    "cross": ('#E5342A', '<path d="M62 62 L118 118 M118 62 L62 118"/>'),
    "check": ('#1FA855', '<path d="M54 94 L80 120 L128 66"/>'),
}


def _badge_svg(kind: str) -> str:
    colour, shape = BADGE[kind]
    return (f'<svg width="180" height="180" viewBox="0 0 180 180"><circle cx="90" cy="90" r="82" fill="{colour}" '
            f'stroke="#fff" stroke-width="10"/><g fill="none" stroke="#fff" stroke-width="20" '
            f'stroke-linecap="round" stroke-linejoin="round">{shape}</g></svg>')


def _arrow_svg(x: float, y: float, colour: str) -> str:
    """A full-frame picture with one arrow ending at the point (x, y as fractions of the frame), coming
    from whichever side has room."""
    tx, ty = min(WIDTH - 30, max(30, x * WIDTH)), min(HEIGHT - 30, max(30, y * HEIGHT))
    dx = -1 if tx > WIDTH / 2 else 1
    dy = -1 if ty > 520 else 1
    sx, sy = tx + dx * 260, ty + dy * 300
    length = math.hypot(sx - tx, sy - ty)
    ux, uy = (sx - tx) / length, (sy - ty) / length
    bx, by = tx + ux * 90, ty + uy * 90                       # where the head meets the shaft
    head = (f"{tx:.0f},{ty:.0f} {bx - uy * 55:.0f},{by + ux * 55:.0f} {bx + uy * 55:.0f},{by - ux * 55:.0f}")
    return (f'<svg width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">'
            f'<path d="M{sx:.0f} {sy:.0f} L{bx:.0f} {by:.0f}" stroke="#000" stroke-width="46" stroke-linecap="round"/>'
            f'<polygon points="{head}" fill="{colour}" stroke="#000" stroke-width="12" stroke-linejoin="round"/>'
            f'<path d="M{sx:.0f} {sy:.0f} L{bx:.0f} {by:.0f}" stroke="{colour}" stroke-width="28" '
            f'stroke-linecap="round"/></svg>')


def _attrs(**kw) -> str:
    return " ".join(f'{k.replace("_", "-")}="{html.escape(str(v), quote=True)}"' for k, v in kw.items())


def build_html(plan: EditPlan, lines: list[Line], duration: float, brand: dict, *, has_logo: bool,
               music: str | None, overlay: bool = False,
               arrows: dict[int, tuple[float, float]] | None = None) -> str:
    """overlay=True: only the graphics (captions, hook, handle) on a transparent page; the footage and the
    sound are put under them by ffmpeg (media.composite), which is ~2x faster than Chrome painting video."""
    accent = brand.get("accent", "#FFD400")
    css = CSS % {"w": WIDTH, "h": HEIGHT, "text": brand.get("text", "#FFFFFF"),
                 "stroke": brand.get("stroke", "#000000"), "hook_bg": brand.get("hook_background", accent),
                 "accent": accent,
                 "hook_text": brand.get("hook_text", "#000000")}
    d = f"{duration:.3f}"
    body: list[str] = []
    js: list[str] = []

    footage = {"id": "footage", "class": "clip", "src": "edit.mp4", "data_start": "0", "data_duration": d,
               "data_track_index": "0"}
    if overlay:
        css = css.replace("background: #000;", "background: transparent;")
    elif plan.original_volume <= 0.01:
        body.append(f"<video {_attrs(**footage)} playsinline muted></video>")
    else:
        body.append(f"<video {_attrs(**footage, data_has_audio='true', data_volume=f'{plan.original_volume:.2f}')}"
                    " playsinline></video>")

    if music and not overlay:
        # level, ducking under speech and fades are already in the track (pipeline/music.py)
        body.append(f"<audio {_attrs(id='music', src=music, data_start='0', data_duration=d, data_track_index='1', data_volume='1')}></audio>")

    if plan.hook:
        hd = min(plan.hook_seconds, duration)
        body.append(f'<div {_attrs(id="hook", **{"class": "clip hook"}, data_start="0", data_duration=f"{hd:.3f}", data_track_index="2")}>'
                    f'<span class="box" dir="auto">{html.escape(plan.hook)}</span></div>')
        # there from the very first frame (also in the feed's still picture), then it settles
        js.append('tl.fromTo("#hook .box", {scale: 1.08}, {scale: 1, duration: 0.35, ease: "power2.out"}, 0);')
        js.append(f'tl.to("#hook .box", {{opacity: 0, y: -40, duration: 0.25, ease: "power1.in"}}, {max(0.4, hd - 0.25):.3f});')

    if plan.captions:
        pos = " center" if plan.caption_position == "center" else ""
        for i, ln in enumerate(lines):
            spans = " ".join(f'<span class="w" id="w{i}_{j}">{html.escape(w.text)}</span>'
                             for j, w in enumerate(ln.words))
            body.append(f'<div {_attrs(id=f"cap{i}", **{"class": f"clip cap{pos}"}, data_start=f"{ln.start:.3f}", data_duration=f"{ln.end - ln.start:.3f}", data_track_index="3", dir="auto")}>'
                        f'{spans}</div>')
            js.append(f'tl.from("#cap{i}", {{scale: 0.86, opacity: 0, duration: 0.14, ease: "power2.out"}}, {ln.start:.3f});')
            for j, w in enumerate(ln.words):
                js.append(f'tl.to("#w{i}_{j}", {{color: "{accent}", scale: 1.1, duration: 0.08}}, {w.start:.3f});')
                if j < len(ln.words) - 1:
                    js.append(f'tl.to("#w{i}_{j}", {{color: "{brand.get("text", "#FFFFFF")}", scale: 1, duration: 0.08}}, {w.end:.3f});')

    if has_logo:
        body.append(f'<img {_attrs(id="brand", **{"class": "clip brand logo"}, src="logo.png", alt="", data_start="0", data_duration=d, data_track_index="4")}>')
    elif brand.get("handle"):
        body.append(f'<div {_attrs(id="brand", **{"class": "clip brand tag"}, data_start="0", data_duration=d, data_track_index="4")}>'
                    f'{html.escape(brand["handle"])}</div>')

    def clip_div(ident: str, classes: str, start: float, end: float, track: int, inner: str) -> None:
        attrs = _attrs(id=ident, **{"class": f"clip {classes}"}, data_start=f"{start:.3f}",
                       data_duration=f"{end - start:.3f}", data_track_index=str(track))
        body.append(f"<div {attrs}>{inner}</div>")

    for i, (seg, start, end) in enumerate(plan.timeline()):
        end = min(end, duration)
        if end - start < 0.3:
            continue
        if seg.card:
            clip_div(f"card{i}", "card", start, end, 5, f'<span class="box" dir="auto">{html.escape(seg.card)}</span>')
            js.append(f'tl.from("#card{i} .box", {{y: 60, opacity: 0, duration: 0.25, ease: "power2.out"}}, {start:.3f});')
        if seg.badge in BADGE:
            clip_div(f"badge{i}", "badge", start, end, 6, _badge_svg(seg.badge))
            js.append(f'tl.from("#badge{i} svg", {{scale: 0.2, opacity: 0, duration: 0.3, ease: "back.out(2.5)"}}, {start:.3f});')
        point = (arrows or {}).get(i)
        if point:
            held = min(seg.freeze, end - start)
            from_ = end - held if held >= 0.3 else start          # on the frozen frame when there is one
            clip_div(f"arrow{i}", "arrow", from_, end, 7, _arrow_svg(point[0], point[1], accent))
            js.append(f'tl.from("#arrow{i} svg", {{opacity: 0, duration: 0.2}}, {from_:.3f});')

    if plan.outro and duration > OUTRO_SECONDS:
        start = duration - OUTRO_SECONDS
        text = brand.get("outro_text") or "ונפגש בשבילים"
        clip_div("outro", "outro", start, duration, 8,
                 f'<div class="big" dir="auto">{html.escape(text)}</div>'
                 f'<div class="small">{html.escape(brand.get("handle", ""))}</div>')
        js.append(f'tl.from("#outro", {{opacity: 0, duration: 0.3}}, {start:.3f});')
        js.append(f'tl.from("#outro .big", {{scale: 0.7, duration: 0.35, ease: "back.out(2)"}}, {start:.3f});')

    js.append(f"tl.set({{}}, {{}}, {d});  // timeline spans the whole reel")
    return f"""<!doctype html>
<html lang="he" data-resolution="portrait">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width={WIDTH}, height={HEIGHT}" />
    <script src="gsap.min.js"></script>
    <style>{css}</style>
  </head>
  <body>
    <div id="root" data-composition-id="main" data-start="0" data-duration="{d}" data-width="{WIDTH}" data-height="{HEIGHT}" data-fps="30">
      {chr(10).join('      ' + b for b in body).lstrip()}
    </div>
    <script>
      window.__timelines = window.__timelines || {{}};
      const tl = gsap.timeline({{ paused: true }});
      {chr(10).join('      ' + j for j in js).lstrip()}
      window.__timelines["main"] = tl;
    </script>
  </body>
</html>
"""


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def write_project(project: Path, *, plan: EditPlan, words: list[Word], edit_mp4: Path, duration: float,
                  vendor_dir: Path, assets_dir: Path, brand: dict, music: Path | None = None,
                  overlay: bool = False, arrows: dict[int, tuple[float, float]] | None = None) -> Path:
    """Create project/index.html with everything it needs next to it. Returns the index.html path."""
    if project.exists():
        shutil.rmtree(project)
    (project / "fonts").mkdir(parents=True)
    gsap = vendor_dir / "gsap.min.js"
    if not gsap.exists():
        raise PipelineError(f"missing {gsap} (GSAP is bundled in the Docker image)")
    shutil.copy2(gsap, project / "gsap.min.js")
    for font in (vendor_dir / "fonts").glob("*.woff2"):
        shutil.copy2(font, project / "fonts" / font.name)
    if not overlay:
        _link_or_copy(edit_mp4, project / "edit.mp4")

    logo = assets_dir / brand.get("logo", "logo.png")
    has_logo = logo.is_file()
    if has_logo:
        shutil.copy2(logo, project / "logo.png")
    music_name = None
    if music and not overlay:
        music_name = "music" + music.suffix.lower()
        shutil.copy2(music, project / music_name)

    lines = caption_lines(plan, words, duration)
    index = project / "index.html"
    index.write_text(build_html(plan, lines, duration, brand, has_logo=has_logo, music=music_name, overlay=overlay,
                                arrows=arrows), encoding="utf-8")
    (project / "meta.json").write_text(json.dumps({"id": "reel", "name": "reel"}), encoding="utf-8")
    return index
