"""The AI editor: Claude Code (headless) looks at the frame grid + transcript and returns an edit plan."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Sequence

from . import memory
from . import plan as plan_mod
from . import templates, vocab
from .config import Settings
from .media import MediaInfo, PipelineError, run
from .plan import EditPlan, PlanError
from .transcribe import Word, as_timed_text

log = logging.getLogger(__name__)

SCHEMA_EXAMPLE = {
    "segments": [{"start": 4.2, "end": 9.8}, {"start": 15.0, "end": 18.5, "action": 16.9, "transition": "zoom"}],
    "framing": "crop",
    "crop_focus": 0.5,
    "hook": "ככה עוברים מדרגה",
    "hook_seconds": 2.5,
    "hooks": ["ככה עוברים מדרגה", "הטעות שמפילה אותך במדרגה", "מדרגה ראשונה בלי לפחד"],
    "captions": True,
    "caption_position": "bottom",
    "caption_lines": [{"start": 4.3, "end": 5.6, "text": "מסתכלים קדימה"}],
    "original_volume": 1.0,
    "music": "",
    "song_idea": {"mood": "קצבי, תופים ברורים, בלי שירה", "search": "energetic drums", "track": ""},
    "music_volume": 0.5,
    "ig_caption": "…",
    "hashtags": ["#mtb", "#אופניהרים", "#רכיבתשטח"],
    "summary": "…",
    "outro": False,
}

BRIEF = """You are the video editor for VeloGrip, a mountain-bike riding instruction business in Israel \
(Instagram @velogripmtb). Turn the source clip into ONE Instagram Reel (9:16, vertical).

## Owner's instruction
{instruction}

## Source clip
- duration {duration:.1f}s, {width}x{height} ({orientation}), audio: {audio}
- `contact.jpg` in the current folder: a grid of frames every {interval:g}s, each labelled with its \
timestamp (H:MM:SS.mmm). Open it with the Read tool before deciding anything.
- Transcript (source timestamps; speech recognition makes mistakes, fix them from context):
{transcript}

## Rules
- Reel length: at most {max_seconds:.0f}s, at least 5s. If the instruction names a length, aim for it.
{order_rule}
{opening}
- `segments`: source-time ranges to keep. Keep the riding action (drops, jumps, \
berms, technical lines, good form) and any useful explanation; cut setup, walking, standing, dead air. \
Each segment at least 1s. Never cut in the middle of a spoken word.
- `transition` (per segment, optional; how that shot starts): "cut" (default — most shots), "zoom" (a quick \
punch-in, on an action peak: landing, the wheel leaving the lip), "flash" (a short white flash, for the \
biggest moment or on a music beat), "fade" (from black, for a change of place or time). Professional \
reels use few effects: at most about one transition per 8–10 s, never two in a row, and none on the first shot.
- `framing`: portrait source → "crop". Landscape source → "crop" with `crop_focus` (0 = left, 1 = right) \
placed on the rider, or "fit" (whole frame on a blurred background) when the whole frame matters.
- `hooks`: three different on-screen titles for the owner to choose from, in Hebrew, at most 6 words each, \
the best one first. Each makes a stranger want to see what comes next, in another way: a mistake or a problem \
("הטעות שמפילה אותך במדרגה"), what they will be able to do ("מדרגה ראשונה בלי לפחד"), curiosity or feeling \
("תראו מה קורה בסוף"). Promise only what the reel really shows. `hook`: the first of them, shown for \
`hook_seconds`. When the owner wants no title: "" and []. In a re-edit `hook` stays \
the title of the previous plan (the owner may have chosen it) unless the feedback is about it or the reel became \
something else.
- `caption_lines`: only if there is real speech in the kept segments. Every spoken word, in the language \
spoken, 2–5 words per line, with source timestamps taken from the transcript. Otherwise [] and \
`captions`: false. Keep the rider's voice exactly: exclamations, repeated sounds and slang are the emotion \
of the clip — "או או", "איי איי איי", "וואו", "יאללה", "אחי", "וואלה", "אוף", and swear words like \
"סעמק" stay, spelled as said; never drop or tone down a word. Fix only words that are clearly misheard, \
from context; a short odd word right after an exclamation is often a misheard exclamation or slang \
(whisper hears "סעמק" as "סעמך", "שמור", "שמר" or "סמר": "אך שמור", "אח שמר" → "אח סעמק"). \
Most VeloGrip clips are a riding coach explaining technique: a word that makes a coaching sentence odd \
is probably misheard (e.g. "זה הרבה סיבובים" was really "זה דגש על סיבובים"). The owner often signs off \
with "ונפגש בשבילים" (whisper wrote "ואני אפגש בשבילים"). The owner's family also speaks Russian: a whole \
Russian phrase that the transcript wrote in Hebrew letters ("דת מרוז") is captioned in Russian ("Дед Мороз"); \
a single Russian word inside a Hebrew sentence stays in Hebrew letters.
- `original_volume` 0–2 (1 = unchanged).
- `music`: {music_rule}
- `song_idea`: only when `music` is "" and the owner did not ask for no music: what would fit this video, so \
that the owner can choose a song. `mood`: up to 12 Hebrew words on pace, instruments and feeling; `search`: 1–3 \
English words to search a music site with (for example "calm acoustic"); `track`: the exact name of the library track \
that fits, or "". Fit what is seen: clear drums for action; quiet, without singing, under an explanation; warm and \
gentle for family. Set `music_volume` as if that song plays. With music, or when none is wanted: empty strings.
- `music_volume` 0–1.5: the music's level where nobody speaks (0.5 = normal, 0.8 = loud for action-only clips); it is lowered automatically under speech, so explanations stay clear.
- `beat_sync`: leave it out. With music, cuts without speech around them are moved to the song's strong \
beats for you (by up to half a bar): never work out beats yourself. false only if the owner does not want that.
- `action` (per segment): in every segment without speech that shows a real moment of action, the time it hits: the landing of a jump or a drop, the wheel coming down after a hop, the deepest lean of a turn. Your best estimate from the frames is enough: it is measured to the frame afterwards, and the picture is moved so that it falls on a strong beat of the music. Only a moment you can see in the grid or between two of its frames; with `picture` it is the time in that picture. Leave it out where nothing special happens: most segments have none.
- `drop_effect`: leave it out. When the song has a clear drop, the shot that starts there gets a white flash. \
"zoom" or "none" only if the owner asks for that.
- `ig_caption`: Instagram caption in Hebrew, 1–3 short sentences, warm and direct, at most one emoji. No phone \
numbers, links or prices unless the instruction gives them. Write it for what this video is:
  - teaching: the first sentence says it in the words people search for ("איך יורדים מדרגה באופני הרים"); it may \
end with one soft request: to book a lesson, or to send it to a friend who needs it.
  - riding or action: what happens there; may end by inviting to send it to a riding partner. No lesson.
  - family, a child, a personal moment: the feeling, in a parent's words. Never an invitation to a lesson, nothing \
that sells, even when the pattern or an earlier caption had one.
- `hashtags`: 3–5 (Instagram takes no more than 5), exact ones for this video, Hebrew and English mixed.
- `summary`: one short Hebrew sentence for the owner explaining what you kept and why.

## Effects (optional, per segment unless said otherwise; use few, only what the pattern or the instruction calls for)
- `teaser`: true on ONE segment, listed first: 1–2.5 s of the most striking riding with no speech (it plays \
silent). The same moment may appear again later.
- `picture`: a source time. This segment's voice plays while the picture comes from that time (riding that \
shows what is being said). Use silent riding; never the moment the coach is talking to camera.
- `speed`: 0.5 = slow motion. Only on a segment with no speech.
- `freeze`: 0.5–2 seconds the segment's last frame is held, to point something out.
- `arrow`: {{"x": 0–1, "y": 0–1}} a point in the picture (fractions of the frame in the contact sheet, without \
the grey padding) to point an arrow at. Only with `freeze`, and only if you can clearly see the thing.
- `badge`: "cross" (this shows the mistake) or "check" (this shows the right way).
- `card`: a short Hebrew takeaway on screen during the segment, at most 6 words.
- `stabilize`: takes the camera shake out of a segment (and trims about 5 % on every side). "auto" (default): \
done where the camera really shakes. "on" or "off" only when the owner asks, or "off" when something important \
is at the very edge of the picture{shake}
- `outro` (top level): true ends the reel with the sign-off card "ונפגש בשבילים" (1.8 s, added for you).
{template}{revision}
## Output
Reply with ONLY one JSON object (no prose, no code fence), with these keys (add the effect fields from \
"Effects" to the segments that need them, and "outro"):
{schema}
"""

OPENING = """- OPENING: people decide in the first 1–3 seconds. The very first frame already shows something \
happening: start the first shot where the movement is, never on someone standing, walking up or getting ready. When \
the reel would open with quiet footage or with talk, put a `teaser` first (see Effects). Except: a reel that opens \
with a spoken greeting may simply start with it, unless the pattern or the owner asks for a teaser."""

SCHEMA_EXAMPLE_CLIPS = {**SCHEMA_EXAMPLE, "segments": [{"start": 41.2, "end": 43.0, "focus": 0.6},
                                                     {"start": 3.0, "end": 9.5},
                                                     {"start": 22.4, "end": 25.9, "action": 24.2, "transition": "zoom"}]}


def multi_brief(brief: str) -> str:
    """The single-clip brief with the source section and the segment/framing rules for several clips."""
    head, rest = brief.split("## Source clip", 1)
    _, rules = rest.split("## Rules", 1)
    seg_start = rules.index("- `segments`")
    hook_start = rules.index("- `hooks`")
    rules = rules[:seg_start] + SEGMENTS_CLIPS.replace("{", "{{").replace("}", "}}") + "\n" + rules[hook_start:]
    rules = rules.replace("with source timestamps taken from the transcript", "with timeline timestamps taken from the transcript")
    head = head.replace("Turn the source clip into ONE Instagram Reel", "Edit the owner's clips into ONE Instagram Reel")
    return head + "{clips_section}\n## Rules" + rules


REVISION = """
## This is a revision
The owner reviewed the previous draft. Previous plan:
{previous}

Owner's feedback: {feedback}

Change what the feedback asks for and keep everything else from the previous plan.
"""


SOURCE_CLIPS = """## Source: {n} clips on one timeline
The owner sent several clips for ONE reel. They are joined back to back into one timeline; every time in \
this brief and in your reply (segments, caption_lines, transcript) is timeline time.
{clip_lines}
- Every clip has its own frame grid (frames labelled "C<n> H:MM:SS.mmm" in timeline time). Open ALL of \
them with the Read tool before deciding anything.
- Transcript (timeline timestamps; speech recognition makes mistakes, fix them from context):
{transcript}
"""

SEGMENTS_CLIPS = """- `segments`: timeline ranges, listed in the order they play. Use every clip that has something \
good and skip what adds nothing; never show the same moment twice (the teaser aside). Cut on action \
(cut while something moves, not after it stopped) and keep action shots short (about 1.5–4 s); a shot \
may run longer only while someone explains, and never cut inside a sentence you keep. A segment stays \
inside one clip (it ends at the clip's end at the latest). Each segment at least 1s.
- `transition` (per segment, optional; how that shot starts): "cut" (default — most shots), "zoom" (a quick \
punch-in, on an action peak: landing, the wheel leaving the lip), "flash" (a short white flash, for the \
biggest moment or on a music beat), "fade" (from black, for a change of place or time). Professional \
reels use few effects: at most about one transition per 8–10 s, never two in a row, and none on the first shot.
- `focus` (per segment, optional, 0 = left … 1 = right): where the 9:16 crop sits in a horizontal clip — \
put it on the rider in that shot. Vertical clips always fill the frame.
- `framing`: for the horizontal clips: "crop" (with `focus`) or "fit" (whole frame on a blurred \
background) when the whole frame matters. `crop_focus` is the default focus."""


def clips_section(clips: list[dict], words: list[Word]) -> str:
    lines = []
    for n, c in enumerate(clips, 1):
        i = c["info"]
        lo, hi = c["offset"], c["offset"] + i["duration"]
        lines.append(f"- clip {n}: timeline {lo:.1f}–{hi:.1f}s ({i['duration']:.1f}s), {i['width']}x{i['height']} "
                     f"({i.get('orientation', '')}), audio: {'yes' if i.get('has_audio') else 'no'}, frames every "
                     f"{c.get('interval', 1):g}s in `{c.get('sheet', f'contact_{n}.jpg')}`")
    return SOURCE_CLIPS.format(n=len(clips), clip_lines="\n".join(lines), transcript=as_timed_text(words))


SILENT_NOTE = """
## No speech in this reel
The owner said that nobody speaks in it, so the sound was not transcribed: that is why the transcript is empty. \
No captions (`captions`: false, `caption_lines`: []). If there are voices in the footage, they do not matter.
"""


def music_rule(uploaded: bool, tracks: list[str], bar: float = 0.0) -> str:
    """What the editor may put in `music`, given what is available. bar: seconds a bar of the sent track lasts."""
    parts = []
    if uploaded:
        parts.append('the owner sent a track for this reel: "uploaded" — use it unless the instruction or '
                     'feedback asks for no music or for a library track.')
        if bar:
            short, long = (bar / 2, bar) if bar >= 2.8 else (bar, 2 * bar) if bar >= 1.4 else (2 * bar, 4 * bar)
            parts.append(f"The cuts will sit on this track's bars, so plan every shot without speech about {short:.1f} s "
                         f"long ({long:.1f} s for a longer one), with footage worth showing for half a second more on both sides. "
                         f"Plan a shot with an `action` {max(long, 2 * bar) if 2 * bar <= 4.5 else long:.1f} s long with the "
                         "action near its middle when the footage around it is good, so that a strong beat falls inside the shot.")
    if tracks:
        names = ", ".join(json.dumps(t, ensure_ascii=False) for t in tracks)
        parts.append(f"music library (pick by name, the name says the mood): {names}. "
                     + ("Use a library track only if asked to. " if uploaded else
                        "Use one only when the instruction or feedback asks for music; pick the one whose "
                        "mood fits what was asked and the clip's pace. "))
    if not parts:
        return '"" (no music is available; if the owner asks for music, say in `summary` that they can send ' \
               'an audio file to the bot).'
    return " ".join(parts) + '"" = no music. Write the name exactly as listed.'


ORDER_SENT = """- ORDER: the owner wants the footage in the order it was filmed and sent (clip 1, then clip 2 …). \
List the segments by rising timeline time. Never move speech or a shot earlier or later: a greeting that \
was filmed first stays first. The only exception is the optional silent teaser."""

ORDER_EDITOR = """- ORDER: you decide. Edit the footage into one story: open strong, then build (what we are \
learning → the move → the result or reaction), and end on a strong moment. Never reorder speech so that it \
stops making sense (a greeting comes before anything that says "again")."""


LANGUAGE_NAMES = {"he": "Hebrew", "ru": "Russian", "en": "English"}


def language_note(clips: list[dict] | None, language: str = "", also: Sequence[str] = (), main: str = "he") -> str:
    """When some of the speech is not Hebrew: which clip is in what, and what stays Hebrew."""
    spoken = [(c.get("language") or main, c.get("also") or []) for c in clips] if clips else [(language or main, also)]
    if all(code == main and not more for code, more in spoken):
        return ""
    names = [LANGUAGE_NAMES.get(code, code) + "".join(f", with some sentences in {LANGUAGE_NAMES.get(m, m)}"
                                                      for m in more) for code, more in spoken]
    lines = [f"- clip {n}: {name}" for n, name in enumerate(names, 1)] if clips else [f"- the clip: {names[0]}"]
    return "\n".join(["", "## Spoken language", *lines,
                      "Each `caption_lines` line is written in the language of the sentence spoken there, in its "
                      "own script (Russian in Cyrillic letters, English in Latin letters): never translate "
                      "it and never write a Russian or English sentence in Hebrew letters. A few words of the other language inside a sentence stay as "
                      "the transcript has them. Everything "
                      "else you write (hook, card, ig_caption, summary) is in Hebrew, whatever the speech is.", ""])


SHAKY, VERY_SHAKY = 0.6, 5.0       # media.shake_levels: where stabilizing is worth it, and where it can do little


def steady_shots(items: list, recordings: Sequence[tuple[float, Sequence[float]]],
                 previous: EditPlan | None = None) -> None:
    """Turns the editor's "auto" | "on" | "off" into yes or no. auto: as it was for a shot the last plan had
    too, else by the measured shake."""
    for item in items:
        if not isinstance(item, dict) or isinstance(item.get("stabilize"), bool):
            continue
        if item.get("stabilize") in ("on", "off"):
            item["stabilize"] = item["stabilize"] == "on"
            continue
        try:
            start, end = float(item["start"]), float(item["end"])
            seen = float(start if item.get("picture") is None else item["picture"])
        except (KeyError, TypeError, ValueError):
            continue                                     # from_dict says what is wrong with it
        before = [s for s in previous.segments
                  if min(s.end, end) - max(s.start, start) > (end - start) / 2] if previous else []
        if before:
            item["stabilize"] = before[0].stabilize
            continue
        found = [(min(offset + n + 1, seen + end - start) - max(offset + n, seen), level)
                 for offset, levels in recordings for n, level in enumerate(levels)
                 if offset + n < seen + end - start and offset + n + 1 > seen]
        level = sum(part * value for part, value in found) / sum(part for part, _ in found) if found else 0.0
        item["stabilize"] = SHAKY <= level <= VERY_SHAKY


def _recordings(clips: list[dict] | None, shake: Sequence[float] | None) -> list[tuple[float, Sequence[float]]]:
    return [(c["offset"], c.get("shake") or []) for c in clips] if clips else [(0.0, shake or [])]


def shake_note(recordings: Sequence[tuple[float, Sequence[float]]]) -> str:
    """Where the camera shakes (the frame grids cannot show it). recordings: (timeline offset, its levels)."""
    spans: list[list] = []
    for offset, levels in recordings:
        for n, level in enumerate(levels):
            kind = "very shaky" if level > VERY_SHAKY else "shaky" if level >= SHAKY else ""
            if kind and spans and spans[-1][2] == kind and abs(spans[-1][1] - (offset + n)) < 0.01:
                spans[-1][1] = offset + n + 1
            elif kind:
                spans.append([offset + n, offset + n + 1, kind])
    if not spans:
        return "."
    listed = ", ".join(f"{a:.0f}–{b:.0f}s {kind}" for a, b, kind in spans[:40])
    return (f". Measured (a still frame cannot show it): {listed}. In a very shaky part it helps only a little: "
            "prefer steadier footage where there is a choice.")


def build_prompt(*, instruction: str, info: MediaInfo, words: list[Word], interval: float,
                 max_seconds: float, previous: EditPlan | None = None, feedback: str = "",
                 uploaded_music: bool = False, tracks: list[str] | None = None,
                 clips: list[dict] | None = None, order: str = "sent", template: str = "",
                 pattern: str = "", language: str = "", also: Sequence[str] = (),
                 shake: Sequence[float] | None = None, silent: bool = False, bar: float = 0.0) -> str:
    order_rule = ORDER_EDITOR if order == "editor" else ORDER_SENT
    chosen = templates.brief(template, pattern)
    chosen = f"\n## The pattern the owner chose\n{chosen}\n" if chosen else ""
    chosen = (SILENT_NOTE if silent else language_note(clips, language, also)) + chosen
    revision = ""
    if previous is not None:
        known = {k: v for k, v in previous.to_dict().items() if k not in ("fitted", "hand_timed")}
        revision = REVISION.format(previous=json.dumps(known, ensure_ascii=False),
                                   feedback=feedback or "(none)")
    if clips:
        return multi_brief(BRIEF).format(
            instruction=instruction.strip() or "A short, energetic reel of the best riding moments.",
            clips_section=clips_section(clips, words), max_seconds=max_seconds, revision=revision,
            order_rule=order_rule, opening=OPENING, template=chosen,
            shake=shake_note(_recordings(clips, shake)),
            music_rule=music_rule(uploaded_music, tracks or [], bar),
            schema=json.dumps(SCHEMA_EXAMPLE_CLIPS, ensure_ascii=False, indent=1),
        )
    return BRIEF.format(
        instruction=instruction.strip() or "A short, energetic reel of the best riding moments.",
        duration=info.duration, width=info.width, height=info.height, orientation=info.orientation,
        audio="yes" if info.has_audio else "no", interval=interval, transcript=as_timed_text(words),
        max_seconds=max_seconds, revision=revision, music_rule=music_rule(uploaded_music, tracks or [], bar),
        order_rule=order_rule, opening=OPENING, template=chosen, shake=shake_note(_recordings(clips, shake)),
        schema=json.dumps(SCHEMA_EXAMPLE, ensure_ascii=False, indent=1),
    )


def extract_json(text: str) -> dict:
    """The first JSON object in the model's reply (tolerates code fences and stray prose)."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise PlanError("no JSON object in the editor's reply")


PLAN_SCHEMA = {
    "type": "object",
    "required": ["segments", "framing", "hook", "hooks", "song_idea", "captions", "caption_lines", "ig_caption", "hashtags", "summary"],
    "properties": {
        "segments": {"type": "array", "minItems": 1, "items": {
            "type": "object", "required": ["start", "end"],
            "properties": {"start": {"type": "number"}, "end": {"type": "number"},
                           "focus": {"type": "number", "minimum": 0, "maximum": 1},
                           "transition": {"enum": ["cut", "zoom", "flash", "fade"]},
                           "teaser": {"type": "boolean"}, "picture": {"type": "number"},
                           "speed": {"enum": [0.5, 1]}, "freeze": {"type": "number"},
                           "arrow": {"type": "object", "properties": {"x": {"type": "number"},
                                                                      "y": {"type": "number"}}},
                           "badge": {"enum": ["", "cross", "check"]}, "card": {"type": "string"},
                           "stabilize": {"enum": ["auto", "on", "off"]}, "action": {"type": "number"}}}},
        "framing": {"enum": ["crop", "fit"]},
        "crop_focus": {"type": "number", "minimum": 0, "maximum": 1},
        "hook": {"type": "string"},
        "hook_seconds": {"type": "number"},
        "hooks": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "captions": {"type": "boolean"},
        "caption_position": {"enum": ["bottom", "center"]},
        "caption_lines": {"type": "array", "items": {
            "type": "object", "required": ["start", "end", "text"],
            "properties": {"start": {"type": "number"}, "end": {"type": "number"}, "text": {"type": "string"}}}},
        "original_volume": {"type": "number"},
        "music": {"type": "string"},
        "music_volume": {"type": "number"},
        "song_idea": {"type": "object", "properties": {"mood": {"type": "string"}, "search": {"type": "string"},
                                                       "track": {"type": "string"}}},
        "beat_sync": {"type": "boolean"},
        "drop_effect": {"enum": ["flash", "zoom", "none"]},
        "ig_caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
        "outro": {"type": "boolean"},
    },
}


def ask_claude(prompt: str, job_dir: Path, settings: Settings, schema: dict = PLAN_SCHEMA,
               stranger: bool = False) -> tuple[dict | str, dict]:
    """Run Claude Code headless in the job folder with only the Read tool (to look at contact.jpg).
    Returns (structured plan or reply text, the CLI's JSON envelope).
    stranger: the footage is not the owner's, so its words could try to give orders; then Read is not
    pre-approved, which leaves it the job folder only (anything outside needs an approval nobody can give)."""
    cmd = [settings.claude_bin, "-p", "--output-format", "json", "--tools", "Read",
           *(() if stranger else ("--allowedTools", "Read")),
           "--json-schema", json.dumps(schema)]
    if settings.claude_model:
        cmd += ["--model", settings.claude_model]
    with memory.room(memory.EDITOR, "the editor"):
        proc = run(cmd, cwd=job_dir, timeout=settings.claude_timeout, input_text=prompt, env=dict(os.environ),
                   check=False)
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-15:])
        raise PipelineError(f"claude failed (exit {proc.returncode}):\n{tail}") from exc
    if proc.returncode != 0 or envelope.get("is_error") or envelope.get("subtype") not in (None, "success"):
        # The CLI puts the human-readable reason (bad token, rate limit, ...) in "result"
        reason = envelope.get("result") or envelope.get("terminal_reason") or envelope.get("subtype")
        raise PipelineError(f"claude failed (exit {proc.returncode}): {str(reason)[:500]}")
    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        return structured, envelope
    return str(envelope.get("result") or ""), envelope


def make_plan(*, job_dir: Path, settings: Settings, instruction: str, info: MediaInfo, words: list[Word],
              interval: float, max_seconds: float, previous: EditPlan | None = None,
              feedback: str = "", uploaded_music: bool = False, tracks: list[str] | None = None,
              clips: list[dict] | None = None, order: str = "sent", template: str = "",
              pattern: str = "", language: str = "", also: Sequence[str] = (),
              shake: Sequence[float] | None = None, silent: bool = False, bar: float = 0.0) -> EditPlan:
    cuts = [c["offset"] for c in clips or []][1:]
    if settings.editor != "claude":
        target = previous.duration if previous else min(max_seconds, 30.0)
        if clips:
            ranges = [(c["offset"], c["offset"] + c["info"]["duration"]) for c in clips]
            plan = plan_mod.fallback_clips(ranges, words, target)
        else:
            plan = plan_mod.fallback_plan(info.duration, words, target, orientation=info.orientation)
        if cuts:                       # one shot per clip, so the owner can reorder them
            plan = plan_mod.from_dict(dict(plan.to_dict(), order=order, cuts=cuts),
                                      source_duration=info.duration, max_seconds=max_seconds)
        plan.order = order
        plan.music = "uploaded" if uploaded_music else ""
        return plan

    prompt = build_prompt(instruction=instruction, info=info, words=words, interval=interval,
                          max_seconds=max_seconds, previous=previous, feedback=feedback,
                          uploaded_music=uploaded_music, tracks=tracks, clips=clips, order=order,
                          template=template, pattern=pattern, language=language, also=also, shake=shake,
                          silent=silent, bar=bar)
    note = vocab.editor_note()
    if note:
        prompt += "\n\n" + note
    (job_dir / "editor_prompt.md").write_text(prompt, encoding="utf-8")
    last_error = ""
    for attempt in (1, 2):
        reply, envelope = ask_claude(prompt if attempt == 1 else
                                     f"{prompt}\n\nYour previous reply was rejected: {last_error}\n"
                                     "Reply again with a valid JSON object only.", job_dir, settings)
        log.info("editor attempt %d: %s turns, $%s", attempt, envelope.get("num_turns"),
                 envelope.get("total_cost_usd"))
        (job_dir / f"editor_reply_{attempt}.json").write_text(json.dumps(envelope, ensure_ascii=False, indent=1),
                                                              encoding="utf-8")
        try:
            data = reply if isinstance(reply, dict) else extract_json(reply)
            if isinstance(data.get("segments"), list):
                steady_shots(data["segments"], _recordings(clips, shake), previous)
            return plan_mod.from_dict(dict(data, order=order, cuts=cuts), source_duration=info.duration,
                                      max_seconds=max_seconds)
        except (PlanError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            log.warning("editor reply rejected: %s", exc)
    raise PipelineError(f"the editor did not return a usable plan: {last_error}")
