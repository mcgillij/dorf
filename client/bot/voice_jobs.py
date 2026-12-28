"""Voice destinations and the queue messages shared by speech workers."""

import json
import os
import time
from dataclasses import dataclass

from bot import language as language_module

VOICE_SPEECH_MAX_AGE_US = max(1, int(os.getenv("VOICE_SPEECH_MAX_AGE_S", "300"))) * 1_000_000


def voice_time_us() -> int:
    return time.time_ns() // 1_000


@dataclass(frozen=True)
class VoiceRoom:
    guild_id: int
    channel_id: int

    @classmethod
    def from_payload(cls, payload, *, fallback=None):
        guild_id = payload.get("guild_id")
        channel_id = payload.get("channel_id")
        if guild_id is None and channel_id is None:
            return fallback
        try:
            room = cls(int(guild_id), int(channel_id))
        except (TypeError, ValueError):
            return None
        return room if room.guild_id > 0 and room.channel_id > 0 else None


@dataclass(frozen=True)
class SpeechRequest:
    room: VoiceRoom
    persona: str
    trace_id: str
    started_at_us: int
    expires_at_us: int | None = None
    text_channel_id: int | None = None
    language: str | None = None

    def is_expired(self) -> bool:
        return self.expires_at_us is not None and voice_time_us() >= self.expires_at_us

    def payload(self) -> dict:
        payload = {
            "guild_id": self.room.guild_id,
            "channel_id": self.room.channel_id,
            "persona": self.persona,
            "trace_id": self.trace_id,
            "started_at_us": self.started_at_us,
            "expires_at_us": self.expires_at_us,
            "text_channel_id": self.text_channel_id,
        }
        if self.language is not None:
            payload["language"] = self.language
        return payload

    @classmethod
    def from_payload(cls, payload):
        room = VoiceRoom.from_payload(payload)
        persona = payload["persona"]
        started_at_us = payload["started_at_us"]
        if room is None or persona not in ("derf", "nic") or not isinstance(started_at_us, int):
            raise ValueError("Invalid speech request")
        expires_at_us = payload.get("expires_at_us")
        if expires_at_us is not None and not isinstance(expires_at_us, int):
            raise ValueError("Invalid speech expiry")
        # Timestamped voice turns already carried an expiry. Older text relays
        # carried neither an expiry nor the channel needed to check the audience.
        if "text_channel_id" not in payload and started_at_us > 0 and expires_at_us is None:
            expires_at_us = 0
        text_channel_id = payload.get("text_channel_id")
        if text_channel_id is not None and (type(text_channel_id) is not int or text_channel_id <= 0):
            raise ValueError("Invalid speech source channel")
        language_value = payload.get("language")
        if language_value is not None:
            try:
                language_value = language_module.validate_language(language_value)
            except ValueError:
                raise ValueError("Invalid speech language") from None
            if language_value == language_module.AUTO_LANGUAGE:
                language_value = None
        return cls(
            room,
            persona,
            payload["trace_id"],
            started_at_us,
            expires_at_us,
            text_channel_id,
            language_value,
        )


@dataclass(frozen=True)
class TTSJob:
    unique_id: str
    line_number: int
    text: str
    speech: SpeechRequest
    attempt: int = 1

    def encode(self) -> str:
        return json.dumps(
            {
                **self.speech.payload(),
                "unique_id": self.unique_id,
                "line_number": self.line_number,
                "text": self.text,
                "attempt": self.attempt,
            }
        )

    @classmethod
    def decode(cls, raw, *, room, persona):
        if raw.startswith("{"):
            data = json.loads(raw)
            job = cls(
                data["unique_id"],
                data["line_number"],
                data["text"],
                SpeechRequest.from_payload(data),
                data.get("attempt", 1),
            )
        else:
            unique_id, line_number, text = raw.split("|", 2)
            job = cls(unique_id, int(line_number), text, SpeechRequest(room, persona, unique_id, 0))
        if (
            not isinstance(job.unique_id, str)
            or not job.unique_id
            or type(job.line_number) is not int
            or job.line_number < 1
            or not isinstance(job.text, str)
            or not job.text.strip()
            or type(job.attempt) is not int
            or job.attempt < 1
        ):
            raise ValueError("Invalid TTS job")
        return job


@dataclass(frozen=True)
class PlaybackJob:
    unique_id: str
    opus_path: str
    speech: SpeechRequest
    line_number: int = 1

    def encode(self) -> str:
        return json.dumps(
            {
                **self.speech.payload(),
                "unique_id": self.unique_id,
                "opus_path": self.opus_path,
                "line_number": self.line_number,
            }
        )

    @classmethod
    def decode(cls, raw, *, room, persona):
        if raw.startswith("{"):
            data = json.loads(raw)
            job = cls(
                data["unique_id"],
                data["opus_path"],
                SpeechRequest.from_payload(data),
                data.get("line_number", 1),
            )
        else:
            unique_id, opus_path = raw.split("|", 1)
            job = cls(unique_id, opus_path, SpeechRequest(room, persona, unique_id, 0), 1)
        if not isinstance(job.unique_id, str) or not job.unique_id:
            raise ValueError("Invalid playback job ID")
        if not isinstance(job.opus_path, str) or not job.opus_path or "\x00" in job.opus_path:
            raise ValueError("Invalid playback path")
        if type(job.line_number) is not int or job.line_number < 1:
            raise ValueError("Invalid playback line number")
        return job
