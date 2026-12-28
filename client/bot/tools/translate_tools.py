"""Public translation model tool using the tracked translation prompts.

Text is sent through the same ``lms.translate_to_indian`` /
``lms.translate_to_english`` wrappers as the Discord commands. Inputs and
translated answers are never logged.
"""

from __future__ import annotations

import logging
import os

from bot.tools.media_utils import (
    clean_text,
    resolve_timeout_s,
    run_coroutine_sync,
)

logger = logging.getLogger(__name__)

_MAX_INPUT_CHARS = 2000
_MAX_OUTPUT_CHARS = 3000
_DEFAULT_TIMEOUT_S = 120.0

_TO_MARATHI = {
    "to_marathi",
    "english_to_marathi",
    "en_to_mr",
    "en->mr",
    "to_indian",
    "to_indian_marathi",
    "indian",
    "marathi",
}
_TO_ENGLISH = {
    "to_english",
    "marathi_to_english",
    "mr_to_en",
    "mr->en",
    "from_indian",
    "from_indian_marathi",
    "from_marathi",
    "english",
}


def _resolve_direction(direction) -> str | None:
    normalized = (
        str(direction or "to_marathi").strip().lower().replace(" ", "_")
    )
    if normalized in _TO_MARATHI:
        return "to_marathi"
    if normalized in _TO_ENGLISH:
        return "to_english"
    return None


def translate_text(text: str, direction: str = "to_marathi") -> str:
    """Translate text between English and Marathi.

    `direction` is 'to_marathi' (English to Marathi, default) or 'to_english'
    (Marathi to English). Common aliases such as 'english_to_marathi' and
    'marathi_to_english' are accepted. Input is limited to 2000 characters.
    """
    raw = str(text or "")
    # Strip control characters but preserve normal sentence spacing/newlines.
    cleaned = "".join(
        ch if ch in "\n\t" or ord(ch) >= 32 else " " for ch in raw
    ).strip()
    if not cleaned:
        return "Translation needs non-empty text."
    if len(cleaned) > _MAX_INPUT_CHARS:
        return (
            f"Text is too long to translate (maximum {_MAX_INPUT_CHARS} characters)."
        )
    target = _resolve_direction(direction)
    if target is None:
        return (
            "Unknown translation direction. Use 'to_marathi' (English to Marathi) "
            "or 'to_english' (Marathi to English)."
        )

    from bot import lms

    translator = (
        lms.translate_to_indian if target == "to_marathi" else lms.translate_to_english
    )
    timeout_s = resolve_timeout_s(
        os.getenv("TRANSLATE_TOOL_TIMEOUT_S", str(_DEFAULT_TIMEOUT_S)),
        default=_DEFAULT_TIMEOUT_S,
        minimum=0.05,
        maximum=180.0,
    )
    try:
        translated = run_coroutine_sync(translator(cleaned), timeout_s=timeout_s)
    except TimeoutError:
        logger.warning("tool.translate_failed direction=%s error=TimeoutError", target)
        return "Translation timed out."
    except Exception as exc:
        logger.warning(
            "tool.translate_failed direction=%s error=%s", target, type(exc).__name__
        )
        return "Translation failed right now."

    if not isinstance(translated, str) or not translated.strip():
        return "Translation failed: the model returned no text."
    return clean_text(translated, _MAX_OUTPUT_CHARS)
