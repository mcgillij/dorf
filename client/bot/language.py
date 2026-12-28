"""Language preferences, deterministic detection, translation and TTS planning.

The supported catalog lives in ``shared/contract.json`` so the API, bot and
TTS providers use the same validated BCP-47-like codes. No prompt or answer
text is ever logged from this module.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from bot.contract import (
    DEFAULT_LANGUAGE,
    LANGUAGE_CATALOG,
    LANGUAGE_CODES,
    LANGUAGE_LABELS,
    normalize_language,
)

logger = logging.getLogger(__name__)

AUTO_LANGUAGE = DEFAULT_LANGUAGE
ENGLISH_LANGUAGE = "en"
MARATHI_LANGUAGE = "mr"

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_HIRAGANA_KATAKANA = re.compile(r"[\u3040-\u30FF]")
_HANGUL = re.compile(r"[\uAC00-\uD7AF]")
_CJK = re.compile(r"[\u4E00-\u9FFF]")
_CYRILLIC = re.compile(r"[\u0400-\u04FF]")
_ARABIC = re.compile(r"[\u0600-\u06FF]")
_LATIN_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")

_STOPWORDS = {
    "es": frozenset({
        "el", "la", "los", "las", "de", "que", "y", "en", "un", "una",
        "por", "para", "con", "del", "se", "es", "su", "como", "más",
        "hola", "cómo", "estás", "qué", "gracias", "favor", "buenos",
        "días", "bien", "soy", "eres", "está",
    }),
    "fr": frozenset({
        "le", "la", "les", "de", "des", "et", "un", "une", "que", "qui",
        "dans", "pour", "pas", "sur", "avec", "est", "ce", "au", "aux",
    }),
    "de": frozenset({
        "der", "die", "das", "und", "ist", "nicht", "ein", "eine", "mit",
        "für", "auf", "von", "den", "dem", "zu", "sich", "wie", "ich",
    }),
    "pt": frozenset({
        "o", "a", "os", "as", "de", "que", "e", "em", "um", "uma", "para",
        "com", "não", "por", "se", "do", "da", "como", "mais", "está",
    }),
    "it": frozenset({
        "il", "la", "gli", "le", "di", "che", "e", "un", "una", "per",
        "con", "non", "sono", "del", "della", "come", "più", "questo",
    }),
}


def validate_language(value, *, allow_auto: bool = True) -> str:
    """Validate and canonicalize a language code, or raise ValueError."""
    try:
        canonical = normalize_language(value)
    except ValueError:
        raise
    if not allow_auto and canonical == AUTO_LANGUAGE:
        raise ValueError("Language must be a specific language code, not auto")
    return canonical


def validate_language_preference(value) -> str:
    """Normalize a preference value; empty/auto clears to the default."""
    if value is None:
        return AUTO_LANGUAGE
    if isinstance(value, str) and not value.strip():
        return AUTO_LANGUAGE
    return validate_language(value)


def base_language(code: str | None) -> str:
    """Return the lower-case primary language subtag (en-US -> en)."""
    if not code:
        return ""
    return str(code).strip().lower().replace("_", "-").split("-", 1)[0]


def language_label(code: str) -> str:
    """Human-readable label for a catalog code."""
    try:
        canonical = normalize_language(code)
    except ValueError:
        return str(code or "")
    return LANGUAGE_LABELS.get(canonical, canonical)


def detect_language(text: str) -> str:
    """Deterministic lightweight script/stopword heuristic.

    The heuristic is intentionally small and stable: it recognizes the scripts
    in the shared catalog and a few high-signal Latin stopword sets, defaulting
    to English when there is not enough evidence. Devanagari defaults to
    Marathi because Marathi is the primary Devanagari language this stack
    supports.
    """
    if not isinstance(text, str) or not text.strip():
        return ENGLISH_LANGUAGE
    if _DEVANAGARI.search(text):
        return MARATHI_LANGUAGE
    if _HIRAGANA_KATAKANA.search(text):
        return "ja"
    if _HANGUL.search(text):
        return "ko"
    if _CJK.search(text):
        return "zh"
    if _CYRILLIC.search(text):
        return "ru"
    if _ARABIC.search(text):
        return "ar"
    # Ignore single-letter tokens: paths/hashes such as ".../a/a/file.png"
    # otherwise look like common one-letter stopwords in several languages.
    words = [
        word.casefold() for word in _LATIN_WORD.findall(text) if len(word) > 1
    ]
    if not words:
        return ENGLISH_LANGUAGE
    scores = {
        language: sum(1 for word in words if word in stopwords)
        for language, stopwords in _STOPWORDS.items()
    }
    best_language, best_score = max(scores.items(), key=lambda item: item[1])
    if best_score >= 2 or (best_score == 1 and len(words) <= 4):
        return best_language
    return ENGLISH_LANGUAGE


def resolve_effective_language(
    requested: str | None = None,
    user_preference: str | None = None,
    guild_default: str | None = None,
) -> tuple[str, str]:
    """Resolve request > user preference > guild default > auto.

    Returns ``(language, source)``. An explicit ``requested='auto'`` wins as
    the requested value; auto values at the preference tiers fall through to
    the next tier so an explicit guild default still applies.
    """
    if requested is not None:
        try:
            canonical = validate_language(requested)
        except ValueError:
            canonical = None
        if canonical is not None:
            return canonical, "request"
    for value, source in (
        (user_preference, "user"),
        (guild_default, "guild"),
    ):
        if value is None:
            continue
        try:
            canonical = validate_language(value)
        except ValueError:
            continue
        if canonical != AUTO_LANGUAGE:
            return canonical, source
    return AUTO_LANGUAGE, "auto"


@dataclass(frozen=True)
class LanguagePlan:
    requested: str | None
    effective: str
    source: str
    input_language: str
    target_language: str

    def metadata(self) -> dict:
        return {
            "requested": self.requested,
            "resolved": self.effective,
            "source": self.source,
            "input_language": self.input_language,
            "target_language": self.target_language,
            "translation": "not_needed",
        }


def plan_language(
    text: str,
    *,
    requested: str | None = None,
    user_preference: str | None = None,
    guild_default: str | None = None,
) -> LanguagePlan:
    """Resolve the effective language and detected input/target languages."""
    effective, source = resolve_effective_language(
        requested=requested,
        user_preference=user_preference,
        guild_default=guild_default,
    )
    input_language = detect_language(text)
    if effective == AUTO_LANGUAGE:
        target_language = input_language
    else:
        target_language = effective
    return LanguagePlan(
        requested=requested,
        effective=effective,
        source=source,
        input_language=input_language,
        target_language=target_language,
    )


async def translate_text_content(
    text: str,
    target_language: str,
    *,
    source_language: str | None = None,
) -> tuple[str, bool]:
    """Translate text to ``target_language`` when the base language differs.

    Uses the tracked Marathi/English wrappers for that pair and a generic
    translated prompt for other catalog languages. Never logs the text.
    """
    if not isinstance(text, str) or not text.strip():
        return text, False
    try:
        target = validate_language(target_language, allow_auto=False)
    except ValueError:
        return text, False
    source = source_language or detect_language(text)
    if base_language(source) == base_language(target):
        return text, False
    from bot import lms

    if base_language(source) == "en" and base_language(target) == "mr":
        translated = await lms.translate_to_indian(text)
    elif base_language(source) == "mr" and base_language(target) == "en":
        translated = await lms.translate_to_english(text)
    else:
        translated = await lms.translate_generic(
            text, target, source_language=source
        )
    if not isinstance(translated, str) or not translated.strip():
        raise ValueError("translation returned empty text")
    return translated.strip(), True


async def translate_for_plan(text: str, plan: LanguagePlan) -> tuple[str, dict]:
    """Translate a reply to the plan's target language and return metadata."""
    metadata = {
        "status": "not_needed",
        "target_language": plan.target_language,
        "response_language": None,
    }
    if not isinstance(text, str) or not text.strip():
        return text, metadata
    response_language = detect_language(text)
    metadata["response_language"] = response_language
    if base_language(response_language) == base_language(plan.target_language):
        return text, metadata
    try:
        translated, applied = await translate_text_content(
            text,
            plan.target_language,
            source_language=response_language,
        )
    except Exception as exc:
        logger.warning(
            "language.translation_failed target=%s source=%s error=%s",
            plan.target_language,
            response_language,
            type(exc).__name__,
        )
        metadata["status"] = "failed"
        metadata["error_type"] = type(exc).__name__
        return text, metadata
    metadata["status"] = "applied" if applied else "not_needed"
    return translated, metadata


def speech_language_for_plan(plan: LanguagePlan) -> str | None:
    """Language value to carry into TTS jobs (None preserves default English)."""
    if plan.effective == AUTO_LANGUAGE and base_language(plan.target_language) == "en":
        return None
    return plan.target_language


@dataclass(frozen=True)
class TTSLanguagePlan:
    language: str | None
    lang: str | None
    voice: str
    supported: bool
    fallback_reason: str | None
    provider: str

    def metadata(self) -> dict:
        return {
            "language": self.language or AUTO_LANGUAGE,
            "provider": self.provider,
            "voice": self.voice,
            "lang": self.lang,
            "supported": self.supported,
            "fallback_reason": self.fallback_reason,
        }


def _provider_languages(provider) -> list[str]:
    try:
        capabilities = provider.capabilities() or {}
    except Exception:
        capabilities = {}
    languages = capabilities.get("languages") or []
    result = [str(item) for item in languages if isinstance(item, str) and item]
    try:
        voices = provider.voices() or []
    except Exception:
        voices = []
    for voice in voices:
        if isinstance(voice, dict):
            language = voice.get("language")
            if isinstance(language, str) and language and language not in result:
                result.append(language)
    return result


def _voice_language(provider, voice: str) -> str | None:
    try:
        voices = provider.voices() or []
    except Exception:
        voices = []
    for entry in voices:
        if isinstance(entry, dict) and entry.get("id") == voice:
            language = entry.get("language")
            return str(language) if isinstance(language, str) and language else None
    return None


def _matching_voice(provider, default_voice: str, target_base: str) -> str | None:
    default_language = _voice_language(provider, default_voice)
    if default_language is None or base_language(default_language) == target_base:
        return default_voice
    try:
        voices = provider.voices() or []
    except Exception:
        voices = []
    for entry in voices:
        if not isinstance(entry, dict):
            continue
        voice_id = entry.get("id")
        language = entry.get("language")
        if (
            isinstance(voice_id, str)
            and voice_id
            and isinstance(language, str)
            and base_language(language) == target_base
        ):
            return voice_id
    return default_voice if not voices else None


def plan_tts_language(
    provider_name: str,
    default_voice: str,
    language: str | None,
    *,
    provider=None,
) -> TTSLanguagePlan:
    """Choose the TTS language/voice or fall back to the default voice.

    ``lang`` is only returned when the provider supports the target language;
    callers pass it to the provider's ``synthesize`` keyword. If the target is
    unsupported, ``supported`` is False, ``fallback_reason`` explains why, and
    the default voice is used without a language override.
    """
    from bot import tts as tts_pkg

    fallback = TTSLanguagePlan(
        language=None,
        lang=None,
        voice=default_voice,
        supported=True,
        fallback_reason=None,
        provider=provider_name,
    )
    if language is None:
        return fallback
    try:
        canonical = validate_language(language)
    except ValueError:
        return TTSLanguagePlan(
            language=None,
            lang=None,
            voice=default_voice,
            supported=False,
            fallback_reason="invalid_language",
            provider=provider_name,
        )
    if canonical == AUTO_LANGUAGE:
        return fallback

    try:
        active = provider if provider is not None else tts_pkg.get_provider(provider_name)
    except Exception:
        return TTSLanguagePlan(
            language=canonical,
            lang=None,
            voice=default_voice,
            supported=False,
            fallback_reason="provider_unavailable",
            provider=provider_name,
        )

    provider_label = getattr(active, "name", "") or provider_name
    target_base = base_language(canonical)
    languages = _provider_languages(active)
    supported_bases = {base_language(item) for item in languages if item}
    if not supported_bases or target_base not in supported_bases:
        return TTSLanguagePlan(
            language=canonical,
            lang=None,
            voice=default_voice,
            supported=False,
            fallback_reason="unsupported_language",
            provider=provider_label,
        )

    voice = _matching_voice(active, default_voice, target_base)
    if voice is None:
        return TTSLanguagePlan(
            language=canonical,
            lang=None,
            voice=default_voice,
            supported=False,
            fallback_reason="no_voice_for_language",
            provider=provider_label,
        )

    lang_value = "en" if target_base == "en" else canonical
    return TTSLanguagePlan(
        language=canonical,
        lang=lang_value,
        voice=voice,
        supported=True,
        fallback_reason=None,
        provider=provider_label,
    )


__all__ = [
    "AUTO_LANGUAGE",
    "ENGLISH_LANGUAGE",
    "LANGUAGE_CATALOG",
    "LANGUAGE_CODES",
    "LanguagePlan",
    "MARATHI_LANGUAGE",
    "TTSLanguagePlan",
    "base_language",
    "detect_language",
    "language_label",
    "plan_language",
    "plan_tts_language",
    "resolve_effective_language",
    "speech_language_for_plan",
    "translate_for_plan",
    "translate_text_content",
    "validate_language",
    "validate_language_preference",
]
