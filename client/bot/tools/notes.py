"""Public model tools for personal notes and checklists.

These callables run synchronously on the model tool executor thread and read
the active Discord identity from :func:`bot.tools.context.get_tool_context`.
They require a Discord user ID (guild ID is included when present, giving the
same per-guild isolation as the Discord commands). Output is plain, bounded,
and stripped of mention/control syntax before it reaches the model.
"""

from __future__ import annotations

from bot import notes as notes_store
from bot.tools.context import get_tool_context

_IDENTITY_MESSAGE = (
    "Notes and checklists need a Discord user identity. "
    "Ask me from a Discord message to manage your notes."
)

_MAX_OUTPUT_CHARS = 1500
_PREVIEW_CHARS = 70


def _clean(text, max_len: int = _PREVIEW_CHARS) -> str:
    cleaned = notes_store.bounded_text(text, max_len)
    # Keep model output from injecting mention/markdown control.
    cleaned = (
        cleaned.replace("`", "'")
        .replace("**", "*")
    )
    return cleaned


def _scope():
    context = get_tool_context()
    user_id = context.user_id
    if not user_id or user_id <= 0:
        return None
    return context.user_id, context.guild_id


def _bounded_output(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return text[: _MAX_OUTPUT_CHARS - 1] + "…"


def _parse_positive_id(value) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_limit(value, default: int = 10) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return min(parsed, 20)


def add_note(text: str) -> str:
    """Save a personal note for the current Discord user.

    `text` is the note body, up to 1000 characters. Notes are scoped to the
    current server or DM so they stay private to that context.
    """
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    try:
        note = notes_store.add_note(user_id, guild_id, text)
    except ValueError as exc:
        return _clean(str(exc), 300)
    except Exception as exc:
        return f"Could not save the note right now ({type(exc).__name__})."
    return f"Note #{note.id} saved: {_clean(note.text, 120)}"


def list_notes(limit: int = 10) -> str:
    """List the current Discord user's notes in this server or DM, newest first."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    parsed_limit = _parse_limit(limit, 10)
    if parsed_limit is None:
        return "Limit must be a positive number (maximum 20)."
    try:
        rows = notes_store.list_notes(
            user_id, guild_id, limit=parsed_limit
        )
    except Exception as exc:
        return f"Could not load notes right now ({type(exc).__name__})."
    if not rows:
        return "You have no notes here."
    lines = ["Your notes:"]
    for note in rows:
        date = (note.created_at or "")[:10]
        lines.append(f"#{note.id} | {date} | {_clean(note.text, _PREVIEW_CHARS)}")
    return _bounded_output("\n".join(lines))


def search_notes(query: str, limit: int = 10) -> str:
    """Search the current Discord user's notes for text in this server or DM."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    parsed_limit = _parse_limit(limit, 10)
    if parsed_limit is None:
        return "Limit must be a positive number (maximum 20)."
    try:
        rows = notes_store.search_notes(
            user_id, guild_id, query, limit=parsed_limit
        )
    except ValueError as exc:
        return _clean(str(exc), 200)
    except Exception as exc:
        return f"Could not search notes right now ({type(exc).__name__})."
    if not rows:
        return "No notes matched that search."
    lines = ["Matching notes:"]
    for note in rows:
        date = (note.created_at or "")[:10]
        lines.append(f"#{note.id} | {date} | {_clean(note.text, _PREVIEW_CHARS)}")
    return _bounded_output("\n".join(lines))


def delete_note(note_id: int) -> str:
    """Delete one of the current Discord user's notes by its numeric ID."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    parsed_id = _parse_positive_id(note_id)
    if parsed_id is None:
        return "Note ID must be a positive number."
    try:
        notes_store.delete_note(
            parsed_id, user_id=user_id, guild_id=guild_id
        )
    except notes_store.NoteNotFound:
        return f"No note with ID {parsed_id} here."
    except Exception as exc:
        return f"Could not delete the note right now ({type(exc).__name__})."
    return f"Note #{parsed_id} deleted."


def create_checklist(name: str) -> str:
    """Create a named checklist for the current Discord user in this server or DM."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    try:
        checklist = notes_store.create_list(user_id, guild_id, name)
    except ValueError as exc:
        return _clean(str(exc), 300)
    except Exception as exc:
        return f"Could not create the checklist right now ({type(exc).__name__})."
    return f"Checklist '{_clean(checklist.name, 100)}' created."


def add_checklist_item(name: str, text: str) -> str:
    """Add an item to one of the current Discord user's checklists."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    try:
        item = notes_store.add_list_item(user_id, guild_id, name, text)
        checklist = notes_store.get_list(user_id, guild_id, name)
    except notes_store.ChecklistNotFound as exc:
        return _clean(str(exc), 200)
    except ValueError as exc:
        return _clean(str(exc), 300)
    except Exception as exc:
        return f"Could not add the checklist item right now ({type(exc).__name__})."
    label = checklist.name if checklist else name
    return (
        f"Item #{item.id} added to checklist '{_clean(label, 100)}': "
        f"{_clean(item.text, 120)}"
    )


def list_checklist(name: str) -> str:
    """Show one of the current Discord user's checklists and its items."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    try:
        checklist = notes_store.get_list(user_id, guild_id, name)
        if checklist is None:
            return f"No checklist named '{_clean(name, 100)}'."
        items = notes_store.list_list_items(user_id, guild_id, name)
    except notes_store.ChecklistNotFound as exc:
        return _clean(str(exc), 200)
    except ValueError as exc:
        return _clean(str(exc), 200)
    except Exception as exc:
        return f"Could not load the checklist right now ({type(exc).__name__})."
    if not items:
        return f"Checklist '{_clean(checklist.name, 100)}' has no items."
    done = sum(1 for item in items if item.done)
    lines = [
        f"Checklist '{_clean(checklist.name, 100)}' "
        f"({done}/{len(items)} done):"
    ]
    for item in items:
        mark = "x" if item.done else " "
        lines.append(
            f"#{item.id} [{mark}] {_clean(item.text, _PREVIEW_CHARS)}"
        )
    return _bounded_output("\n".join(lines))


def complete_checklist_item(name: str, item_id: int) -> str:
    """Mark one item in the current Discord user's checklist as done."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    parsed_id = _parse_positive_id(item_id)
    if parsed_id is None:
        return "Item ID must be a positive number."
    try:
        notes_store.complete_list_item(user_id, guild_id, name, parsed_id)
        checklist = notes_store.get_list(user_id, guild_id, name)
    except (notes_store.ChecklistNotFound, notes_store.ChecklistItemNotFound) as exc:
        return _clean(str(exc), 200)
    except ValueError as exc:
        return _clean(str(exc), 200)
    except Exception as exc:
        return f"Could not update the checklist right now ({type(exc).__name__})."
    label = checklist.name if checklist else name
    return f"Item #{parsed_id} marked done in checklist '{_clean(label, 100)}'."


def delete_checklist(name: str) -> str:
    """Delete one of the current Discord user's checklists and all its items."""
    scope = _scope()
    if scope is None:
        return _IDENTITY_MESSAGE
    user_id, guild_id = scope
    try:
        checklist = notes_store.delete_list(user_id, guild_id, name)
    except notes_store.ChecklistNotFound as exc:
        return _clean(str(exc), 200)
    except ValueError as exc:
        return _clean(str(exc), 200)
    except Exception as exc:
        return f"Could not delete the checklist right now ({type(exc).__name__})."
    return f"Checklist '{_clean(checklist.name, 100)}' deleted."
