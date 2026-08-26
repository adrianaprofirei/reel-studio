"""The global prompt template.

One template per person holds the *entire* Veo prompt — camera, lighting, pacing,
wardrobe, whatever they have tuned — with a single `{{Voice-over}}` placeholder
where the spoken line goes. Generating substitutes that placeholder and changes
nothing else, so a batch of forty clips differs in exactly one respect: what the
person says.

That "and changes nothing else" is the whole contract, and it is why this is a
literal substitution rather than `str.format` or an f-string. A real prompt is
full of braces, percent signs, quotes and newlines, and any of those would make
a formatting call throw or silently mangle the text.
"""

from __future__ import annotations

import re
import time

import db as store

# Written with this spelling everywhere it is shown. Recognised far more loosely
# than that — see PLACEHOLDER — because somebody retyping it from memory should
# not be punished for a lowercase v or a stray space.
PLACEHOLDER_TEXT = "{{Voice-over}}"

# {{ voice over }}, {{Voice-Over}}, {{voiceover}} and {{VOICE_OVER}} all count.
PLACEHOLDER = re.compile(r"\{\{\s*voice[\s_-]*over\s*\}\}", re.IGNORECASE)

MAX_TEMPLATE = 8000

DEFAULT_TEMPLATE = """A single continuous vertical video, 9:16, shot on a modern
phone camera. One person speaking directly to camera in a warm, well-lit room,
natural daylight from a window to one side. Handheld with very slight movement,
shallow depth of field, realistic skin texture, no on-screen text, no captions,
no logos.

The person speaks clearly and naturally, with relaxed pacing and normal pauses,
in a friendly conversational tone. They say, word for word:

{{Voice-over}}

Ambient room tone only. No background music. The performance should feel candid
and unrehearsed rather than like an advertisement."""


class TemplateError(ValueError):
    """Raised with a sentence worth showing to the person who typed it."""


# ------------------------------------------------------------------- storage


# Where a template came from, in the order it is looked for. Shown in the
# composer so it is never a mystery which words a batch is about to use.
WORKSPACE, ACCOUNT, BUILT_IN = "workspace", "account", "built-in"


def _workspace_body(workspace_id: str | None) -> str | None:
    if not workspace_id:
        return None
    row = store.db().execute(
        "SELECT prompt_template FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()
    body = (row["prompt_template"] or "") if row else ""
    return body if body.strip() else None


def _account_body(user_id: str) -> str | None:
    row = store.db().execute(
        "SELECT body FROM prompt_templates WHERE user_id = ?", (user_id,)).fetchone()
    body = (row["body"] or "") if row else ""
    return body if body.strip() else None


def resolve(user_id: str, workspace_id: str | None = None) -> tuple[str, str]:
    """The template that will actually be used, and where it came from.

    A workspace's own template wins, then the account-wide one from Settings,
    then the built-in default. Three levels rather than two because a workspace
    is usually a client or a campaign — the point is that most of them inherit
    one house style while an odd one out can differ, without either having to be
    retyped.
    """
    body = _workspace_body(workspace_id)
    if body is not None:
        return body, WORKSPACE
    body = _account_body(user_id)
    if body is not None:
        return body, ACCOUNT
    return DEFAULT_TEMPLATE, BUILT_IN


def get(user_id: str, workspace_id: str | None = None) -> str:
    return resolve(user_id, workspace_id)[0]


def is_custom(user_id: str) -> bool:
    return _account_body(user_id) is not None


def save_for_workspace(workspace_id: str, body: str) -> str:
    body = (body or "").strip()
    validate(body)
    store.db().execute("UPDATE workspaces SET prompt_template = ? WHERE id = ?",
                       (body, workspace_id))
    store.db().commit()
    return body


def clear_for_workspace(workspace_id: str) -> None:
    """Back to inheriting. Not the same as saving an empty one, which would be
    a template that cannot render."""
    store.db().execute("UPDATE workspaces SET prompt_template = NULL WHERE id = ?",
                       (workspace_id,))
    store.db().commit()


def save(user_id: str, body: str) -> str:
    body = (body or "").strip()
    validate(body)
    store.db().execute(
        "INSERT INTO prompt_templates (user_id, body, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET body = excluded.body, "
        "updated_at = excluded.updated_at",
        (user_id, body, time.time()))
    store.db().commit()
    return body


def reset(user_id: str) -> str:
    store.db().execute("DELETE FROM prompt_templates WHERE user_id = ?", (user_id,))
    store.db().commit()
    return DEFAULT_TEMPLATE


# ---------------------------------------------------------------- the contract


def validate(body: str) -> None:
    """Refuse a template that cannot do its job, and say which way it fails."""
    if not body or not body.strip():
        raise TemplateError("the template is empty")
    if len(body) > MAX_TEMPLATE:
        raise TemplateError(
            f"the template is {len(body)} characters; the limit is {MAX_TEMPLATE}")
    found = PLACEHOLDER.findall(body)
    if not found:
        raise TemplateError(
            f"the template needs a {PLACEHOLDER_TEXT} placeholder — that is the "
            "one spot the voice-over is written into")
    if len(found) > 1:
        raise TemplateError(
            f"there are {len(found)} {PLACEHOLDER_TEXT} placeholders; keep exactly "
            "one, or the same line would be spoken twice")


def render(template: str, voiceover: str) -> str:
    """Swap the placeholder for the spoken line. Nothing else is touched.

    A plain replacement on purpose: prompts are full of braces, percent signs
    and quotes, and every templating call that understands those would either
    throw on a real prompt or quietly rewrite it. `re.sub` with a function as
    the replacement also means backslashes and `\\1` in the voice-over stay
    literal instead of being read as group references.
    """
    spoken = (voiceover or "").strip()
    if not spoken:
        raise TemplateError("the voice-over is empty")
    validate(template)
    return PLACEHOLDER.sub(lambda _m: spoken, template, count=1)


def preview(user_id: str, voiceover: str, workspace_id: str | None = None) -> str:
    return render(get(user_id, workspace_id), voiceover)
