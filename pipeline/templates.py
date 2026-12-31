"""Reel patterns the owner can pick: what each one asks of the editor (bot/texts.py has the Hebrew names)."""

from __future__ import annotations

TEMPLATES = {
    "lesson": """A riding lesson. Structure: (optional teaser: the best riding moment) → the greeting → what \
we learn → the demonstration → the takeaway and sign-off. While the coach explains something that is shown \
elsewhere, put that riding under the voice with `picture`. Add one `card` with the main point near the end. \
Set `outro`: true.""",
    "mistake": """Mistake and fix. Structure: the question or problem → the wrong way (badge "cross" on \
those shots) → why → the right way (badge "check") → one `card` with the rule to remember. Use a slow-motion \
or freeze shot on the moment that shows the difference, if the footage has it. Set `outro`: true.""",
    "action": """An action reel. Open with a teaser of the strongest moment, then short shots (1–3 s) with \
little or no talking, cut on movement. One slow-motion shot (speed 0.5) on the biggest jump or drop. Use \
music if any is available. At most 30 s. Set `outro`: true. No cards.""",
    "tip": """A quick tip, 15–25 s: a `hook` that names the tip, the demonstration with the explanation, one \
`card` ("זכרו: …") that sums it up. No teaser, no outro.""",
    "free": """No fixed pattern: follow the instruction. Use the effects below only where one clearly helps.""",
}

CUSTOM = "custom"      # the owner's own pattern, saved with /pattern


def brief(template: str, pattern: str = "") -> str:
    """The editor's text for a template ("" when none was chosen)."""
    if template == CUSTOM and pattern.strip():
        return f"The owner's own pattern, follow it (written in Hebrew): {pattern.strip()}"
    return TEMPLATES.get(template, "")
