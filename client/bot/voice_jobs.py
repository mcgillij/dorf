"""Voice destinations and the queue messages shared by speech workers."""

import json
import os
import time
from dataclasses import dataclass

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

    def is_expired(self) -> bool:
        return self.expires_at_us is not None and voice_time_us() >= self.expires_at_us

    def payload(self) -> dict:
        return {
            "guild_id": self.room.guild_id,
            "channel_id": self.room.channel_id,
            "persona": self.persona,
            "trace_id": self.trace_id,
            "started_at_us": self.started_at_us,
            "expires_at_us": self.expires_at_us,
        }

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
        return cls(room, persona, payload["trace_id"], started_at_us, expires_at_us)


@dataclass(frozen=True)
class TTSJob:
    unique_id: str
    line_number: int
    text: str
    speech: SpeechRequest

    def encode(self) -> str:
        return json.dumps(
            {
                **self.speech.payload(),
                "unique_id": self.unique_id,
                "line_number": self.line_number,
                "text": self.text,
            }
        )

    @classmethod
    def decode(cls, raw, *, room, persona):
        if raw.startswith("{"):
            data = json.loads(raw)
            return cls(
                data["unique_id"],
                data["line_number"],
                data["text"],
                SpeechRequest.from_payload(data),
            )
        unique_id, line_number, text = raw.split("|", 2)
        return cls(unique_id, int(line_number), text, SpeechRequest(room, persona, unique_id, 0))


@dataclass(frozen=True)
class PlaybackJob:
    unique_id: str
    opus_path: str
    speech: SpeechRequest

    def encode(self) -> str:
        return json.dumps(
            {
                **self.speech.payload(),
                "unique_id": self.unique_id,
                "opus_path": self.opus_path,
            }
        )

    @classmethod
    def decode(cls, raw, *, room, persona):
        if raw.startswith("{"):
            data = json.loads(raw)
            return cls(data["unique_id"], data["opus_path"], SpeechRequest.from_payload(data))
        unique_id, opus_path = raw.split("|", 1)
        return cls(unique_id, opus_path, SpeechRequest(room, persona, unique_id, 0))
