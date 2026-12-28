"""Pluggable TTS provider interface.

A provider turns text into a wav file on disk — that's the whole contract.
Backends (kokoro today, piper/xtts/whatever tomorrow) implement synthesize()
and register themselves; callers go through bot.tts.get_provider() and never
import a backend directly.

synthesize() is deliberately SYNC (all current engines are blocking); call
sites own their threading (to_thread / executor). The optional warm_up() and
health() hooks follow the same blocking convention.

Optional provider metadata and synthesis options are backward compatible:
legacy providers only need synthesize(); capabilities(), voices(),
validate_voice() and synthesize_with_options() have safe defaults.
"""
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)

# Registry of provider classes, keyed by provider name. Populated via
# @register_tts at class definition time — importing bot.tts does NOT import
# any backend (they register from their own lazily-imported modules).
PROVIDER_CLASSES = {}


def register_tts(cls):
    """Class decorator: add a TTSProvider subclass to the registry."""
    PROVIDER_CLASSES[cls.name] = cls
    return cls


def _contract_provider_metadata(name: str) -> dict:
    """Return shared-contract metadata for a provider, or {} if unavailable."""
    try:
        from bot.contract import CONTRACT
    except Exception:
        return {}
    tts = CONTRACT.get("tts")
    if not isinstance(tts, dict):
        return {}
    providers = tts.get("providers")
    if not isinstance(providers, dict):
        return {}
    meta = providers.get(name)
    return dict(meta) if isinstance(meta, dict) else {}


class TTSProvider(ABC):
    """A text-to-speech backend.

    name: registry key (e.g. "kokoro"), matched against TTS_PROVIDER env.
    """

    name: str = ""

    @abstractmethod
    def synthesize(self, text: str, voice: str, output_wav: str) -> None:
        """Blocking: synthesize `text` with `voice`, write a wav file to
        `output_wav` (16-bit PCM, so Godot's AudioStreamWAV can load it).
        Raises on failure.
        """
        raise NotImplementedError

    def synthesize_with_options(
        self,
        text: str,
        voice: str,
        output_wav: str,
        *,
        speed: float | None = None,
        lang: str | None = None,
        speaker: str | None = None,
    ) -> None:
        """Blocking: synthesize with optional provider-specific controls.

        The default rejects non-default options with a clear ValueError and
        otherwise delegates to the 3-argument synthesize(), so existing
        providers and fakes keep working unchanged.
        """
        requested = [
            option
            for option, value in (("speed", speed), ("lang", lang), ("speaker", speaker))
            if value is not None
        ]
        if requested:
            raise ValueError(
                f"TTS provider '{self.name or type(self).__name__}' does not support "
                f"option(s): {', '.join(requested)}"
            )
        self.synthesize(text, voice, output_wav)

    def warm_up(self) -> None:
        """Blocking: optionally preload weights/voice packs before first use.

        Workers call this once on startup off the event loop. The default is
        a no-op so existing providers keep working unchanged. Raise on
        failure; callers log it and publish an error marker.
        """
        return None

    def health(self) -> dict:
        """Blocking: return a small JSON-safe readiness snapshot.

        `{"ready": False, ...}` after warm_up() is treated as a warm-up
        failure. Providers without a separate initialization step are ready
        by default once warmed.
        """
        return {"provider": self.name, "ready": True}

    def capabilities(self) -> dict:
        """Return a JSON-safe summary of provider capabilities.

        Providers that know more (languages, speed range, speaker support,
        streaming/formats, voice count) override this. The default matches
        the shared contract metadata when present and stays safe for fakes.
        """
        meta = _contract_provider_metadata(self.name)
        speeds = meta.get("speeds")
        if not isinstance(speeds, dict):
            speeds = {"supported": False, "min": None, "max": None, "default": None}
        else:
            speeds = {
                "supported": bool(speeds.get("supported", False)),
                "min": speeds.get("min"),
                "max": speeds.get("max"),
                "default": speeds.get("default"),
            }
        languages = meta.get("languages")
        if not isinstance(languages, list):
            languages = []
        formats = meta.get("formats")
        if not isinstance(formats, list) or not formats:
            formats = ["wav"]
        try:
            voice_count = len(self.voices())
        except Exception:
            voice_count = 0
        supports_speaker = bool(meta.get("speaker", False))
        return {
            "provider": self.name,
            "name": self.name,
            "label": str(meta.get("label") or self.name or "tts"),
            "languages": list(languages),
            "speeds": speeds,
            "speaker": supports_speaker,
            "supports_speaker": supports_speaker,
            "voices": bool(voice_count),
            "supports_voices": True,
            "streaming": bool(meta.get("streaming", False)),
            "formats": list(formats),
            "format": formats[0],
            "voice_count": voice_count,
        }

    def voices(self) -> list[dict]:
        """Return known voices as dicts with id/label/language/gender/description.

        The default catalog is empty, which means the provider does not restrict
        voice identifiers.
        """
        return []

    def validate_voice(self, voice: str) -> None:
        """Validate a voice identifier; raise ValueError when invalid.

        Providers without a fixed catalog accept any non-empty string. Providers
        with a catalog (Kokoro, Piper) reject unknown IDs.
        """
        if not isinstance(voice, str) or not voice.strip():
            raise ValueError("TTS voice must be a non-empty string")
        cleaned = voice.strip()
        try:
            catalog = self.voices()
        except Exception:
            catalog = []
        ids = set()
        for entry in catalog or []:
            if isinstance(entry, dict) and entry.get("id"):
                ids.add(str(entry["id"]))
            elif isinstance(entry, str) and entry:
                ids.add(entry)
        if ids and cleaned not in ids:
            available = ", ".join(sorted(ids)[:8])
            if len(ids) > 8:
                available += f", ... (+{len(ids) - 8} more)"
            raise ValueError(
                f"Unknown voice '{cleaned[:64]}' for provider "
                f"'{self.name or type(self).__name__}'. Available: {available}"
            )
