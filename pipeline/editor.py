"""The AI editor: Claude Code (headless) looks at the frame grid + transcript and returns an edit plan."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from . import plan as plan_mod
from .config import Settings
from .media import MediaInfo, PipelineError, run
from .plan import EditPlan, PlanError
from .transcribe import Word, as_timed_text

log = logging.getLogger(__name__)

SCHEMA_EXAMPLE = {
    "segments": [{"start": 4.2, "end": 9.8}, {"start": 15.0, "end": 21.5}],
    "framing": "crop",
    "crop_focus": 0.5,
    "hook": "ככה עוברים מדרגה",
    "hook_seconds": 2.5,
    "captions": True,
    "caption_position": "bottom",
    "caption_lines": [{"start": 4.3, "end": 5.6, "text": "מסתכלים קדימה"}],
    "original_volume": 1.0,
    "music": "",
    "music_volume": 0.5,
    "ig_caption": "…",
    "hashtags": ["#mtb", "#אופנייםהרים"],
    "summary": "…",
}

BRIEF = """You are the video editor for VeloGrip, a mountain-bike riding instruction business in Israel \
(Instagram @velogripmtb). Turn the source clip into ONE Instagram Reel (9:16, vertical).

## Owner's instruction
{instruction}

## Source clip
- duration {duration:.1f}s, {width}x{height} ({orientation}), audio: {audio}
- `contact.jpg` in the current folder: a grid of frames every {interval:g}s, each labelled with its \
timestamp (H:MM:SS.mmm). Open it with the Read tool before deciding anything.
- Transcript (source timestamps; Hebrew speech recognition makes mistakes, fix them from context):
{transcript}

## Rules
- Reel length: at most {max_seconds:.0f}s, at least 5s. If the instruction names a length, aim for it.
- `segments`: source-time ranges to keep, in chronological order. Keep the riding action (drops, jumps, \
berms, technical lines, good form) and any useful explanation; cut setup, walking, standing, dead air. \
Each segment at least 1s. Never cut in the middle of a spoken word.
- `framing`: portrait source → "crop". Landscape source → "crop" with `crop_focus` (0 = left, 1 = right) \
placed on the rider, or "fit" (whole frame on a blurred background) when the whole frame matters.
- `hook`: a punchy on-screen title for the first `hook_seconds`, in Hebrew, at most 6 words; "" for none.
- `caption_lines`: only if there is real speech in the kept segments. Every spoken word, in the language \
spoken, 2–5 words per line, with source timestamps taken from the transcript. Otherwise [] and \
`captions`: false. Keep the rider's voice exactly: exclamations, repeated sounds and slang are the emotion \
of the clip — "או או", "איי איי איי", "וואו", "יאללה", "אחי", "וואלה", "אוף", and swear words like \
"סעמק" stay, spelled as said; never drop or tone down a word. Fix only words that are clearly misheard, \
from context; a short odd word right after an exclamation is often a misheard exclamation or slang \
(whisper hears "סעמק" as "סעמך", "שמור", "שמר" or "סמר": "אך שמור", "אח שמר" → "אח סעמק").
- `original_volume` 0–2 (1 = unchanged).
- `music`: {music_rule}
- `music_volume` 0–1.5: the music's level where nobody speaks (0.5 = normal, 0.8 = loud for action-only clips); it is lowered automatically under speech, so explanations stay clear.
- `ig_caption`: Instagram caption in Hebrew, 1–3 short sentences, warm and direct, at most one emoji, may \
end with a soft call to book a lesson. No phone numbers, links or prices unless the instruction gives them.
- `hashtags`: 5–10, Hebrew and English mixed.
- `summary`: one short Hebrew sentence for the owner explaining what you kept and why.
{revision}
## Output
Reply with ONLY one JSON object (no prose, no code fence), with exactly these keys:
{schema}
"""

REVISION = """
## This is a revision
The owner reviewed the previous draft. Previous plan:
{previous}

Owner's feedback: {feedback}

Change what the feedback asks for and keep everything else from the previous plan.
"""


def music_rule(uploaded: bool, tracks: list[str]) -> str:
    """What the editor may put in `music`, given what is available."""
    parts = []
    if uploaded:
        parts.append('the owner sent a track for this reel: "uploaded" — use it unless the instruction or '
                     'feedback asks for no music or for a library track.')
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


def build_prompt(*, instruction: str, info: MediaInfo, words: list[Word], interval: float,
                 max_seconds: float, previous: EditPlan | None = None, feedback: str = "",
                 uploaded_music: bool = False, tracks: list[str] | None = None) -> str:
    revision = ""
    if previous is not None:
        revision = REVISION.format(previous=json.dumps(previous.to_dict(), ensure_ascii=False),
                                   feedback=feedback or "(none)")
    return BRIEF.format(
        instruction=instruction.strip() or "A short, energetic reel of the best riding moments.",
        duration=info.duration, width=info.width, height=info.height, orientation=info.orientation,
        audio="yes" if info.has_audio else "no", interval=interval, transcript=as_timed_text(words),
        max_seconds=max_seconds, revision=revision, music_rule=music_rule(uploaded_music, tracks or []),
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
    "required": ["segments", "framing", "hook", "captions", "caption_lines", "ig_caption", "hashtags", "summary"],
    "properties": {
        "segments": {"type": "array", "minItems": 1, "items": {
            "type": "object", "required": ["start", "end"],
            "properties": {"start": {"type": "number"}, "end": {"type": "number"}}}},
        "framing": {"enum": ["crop", "fit"]},
        "crop_focus": {"type": "number", "minimum": 0, "maximum": 1},
        "hook": {"type": "string"},
        "hook_seconds": {"type": "number"},
        "captions": {"type": "boolean"},
        "caption_position": {"enum": ["bottom", "center"]},
        "caption_lines": {"type": "array", "items": {
            "type": "object", "required": ["start", "end", "text"],
            "properties": {"start": {"type": "number"}, "end": {"type": "number"}, "text": {"type": "string"}}}},
        "original_volume": {"type": "number"},
        "music": {"type": "string"},
        "music_volume": {"type": "number"},
        "ig_caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}


def ask_claude(prompt: str, job_dir: Path, settings: Settings) -> tuple[dict | str, dict]:
    """Run Claude Code headless in the job folder with only the Read tool (to look at contact.jpg).
    Returns (structured plan or reply text, the CLI's JSON envelope)."""
    cmd = [settings.claude_bin, "-p", "--output-format", "json",
           "--tools", "Read", "--allowedTools", "Read",
           "--json-schema", json.dumps(PLAN_SCHEMA)]
    if settings.claude_model:
        cmd += ["--model", settings.claude_model]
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
              feedback: str = "", uploaded_music: bool = False, tracks: list[str] | None = None) -> EditPlan:
    if settings.editor != "claude":
        target = previous.duration if previous else min(max_seconds, 30.0)
        plan = plan_mod.fallback_plan(info.duration, words, target, orientation=info.orientation)
        plan.music = "uploaded" if uploaded_music else ""
        return plan

    prompt = build_prompt(instruction=instruction, info=info, words=words, interval=interval,
                          max_seconds=max_seconds, previous=previous, feedback=feedback,
                          uploaded_music=uploaded_music, tracks=tracks)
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
            return plan_mod.from_dict(data, source_duration=info.duration, max_seconds=max_seconds)
        except (PlanError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            log.warning("editor reply rejected: %s", exc)
    raise PipelineError(f"the editor did not return a usable plan: {last_error}")
