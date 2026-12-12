"""AudioCapture class to capture and save audio per user."""

import os
import json
import wave
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import Callable
import asyncio
import logging
import uuid

from pydub import AudioSegment
from discord.ext.voice_recv import AudioSink, VoiceData
from bot.redis_client import redis_client
from bot.constants import WHISPER_QUEUE
from bot.voice_jobs import voice_time_us

logger = logging.getLogger(__name__)

# Keep capture conversion and queue writes off the event loop.
_FLUSH_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="capture-flush")
# Reuse allocations across pauses in conversation, then free silent speakers.
_IDLE_BUFFER_SECONDS = 30.0


class RingBuffer:
    """Thread-safe circular byte buffer.

    Invariant: unread bytes live at [read_ptr, read_ptr + available) (wrapping),
    i.e. read_ptr == (write_ptr - available) % size at all times. Writes that
    would overflow capacity discard the oldest unread bytes first, so reads are
    always chronological.
    """

    def __init__(self, size: int):
        self.buffer = bytearray(size)
        self.size = size
        self.write_ptr = 0
        self.read_ptr = 0
        self.available = 0
        self.lock = threading.Lock()

    def write(self, data: bytes):
        n = len(data)
        with self.lock:
            if n > self.size:
                # Keep only the newest `size` bytes.
                data = data[-self.size :]
                n = self.size
            # Discard oldest unread bytes the write would overwrite.
            discard = max(0, self.available + n - self.size)
            self.available = self.available + n - discard
            end = self.write_ptr + n
            if end <= self.size:
                self.buffer[self.write_ptr : end] = data
            else:
                first = self.size - self.write_ptr
                self.buffer[self.write_ptr :] = data[:first]
                self.buffer[: end - self.size] = data[first:]
            self.write_ptr = end % self.size
            self.read_ptr = (self.write_ptr - self.available) % self.size

    def _read_locked(self, reset_ptrs: bool) -> bytes:
        if self.available == 0:
            return b""
        if self.read_ptr + self.available <= self.size:
            data = bytes(self.buffer[self.read_ptr : self.read_ptr + self.available])
        else:
            first = self.size - self.read_ptr
            data = bytes(self.buffer[self.read_ptr :]) + bytes(
                self.buffer[: self.available - first]
            )
        if reset_ptrs:
            self.read_ptr = 0
            self.write_ptr = 0
        else:
            self.read_ptr = self.write_ptr
        self.available = 0
        return data

    def read_all(self) -> bytes:
        """Read all unread bytes and mark them read."""
        with self.lock:
            return self._read_locked(reset_ptrs=False)

    def drain(self) -> bytes:
        """Atomically read everything and reset the buffer.

        Audio written while a chunk is being converted lands in a fresh buffer
        instead of being wiped by a post-conversion clear().
        """
        with self.lock:
            return self._read_locked(reset_ptrs=True)

    def is_empty(self) -> bool:
        with self.lock:
            return self.available == 0

    def clear(self):
        with self.lock:
            self.write_ptr = 0
            self.read_ptr = 0
            self.available = 0


@dataclass
class _UserAudio:
    buffer: RingBuffer
    started_at: float | None = None
    last_packet_at: float = 0.0
    last_packet_at_us: int = 0


class RingBufferAudioSink(AudioSink):
    def __init__(
        self,
        voice_client,
        channel,
        buffer_size=1024 * 1024,
        output_dir="user_audio",
        silence_seconds: float = 0.5,
        max_chunk_seconds: float = 10.0,
        *,
        audible_persona: Callable[[], str | None],
    ):
        super().__init__()
        self._state_lock = threading.Lock()
        self._closed = False
        self._users: dict[tuple[int, str | None], _UserAudio] = {}
        self._flush_task = None
        self._loop = asyncio.get_running_loop()
        self._client = voice_client
        self._guild_id = channel.guild.id
        self._channel_id = channel.id
        self.buffer_size = buffer_size
        self.output_dir = output_dir
        self.silence_seconds = silence_seconds
        self.max_chunk_seconds = max_chunk_seconds
        self._audible_persona = audible_persona
        os.makedirs(self.output_dir, exist_ok=True)
        self._flush_task = self._loop.create_task(
            self._flush_audio(), name=f"voice-capture:{self._channel_id}"
        )

    def write(self, member, data: VoiceData):
        if member is None or member.bot or not data.pcm:
            return
        member_channel = getattr(getattr(member, "voice", None), "channel", None)
        if getattr(member_channel, "id", None) != self._channel_id:
            return

        now = time.monotonic()
        with self._state_lock:
            # The receive thread can outlive stop_listening() or a channel move.
            if self._closed or getattr(self._client.channel, "id", None) != self._channel_id:
                return
            # Keep ordinary speech apart from audio that could contain a reply.
            key = (member.id, self._audible_persona())
            state = self._users.get(key)
            if state is None:
                state = self._users[key] = _UserAudio(RingBuffer(self.buffer_size))
            if state.started_at is None:
                state.started_at = now
            state.buffer.write(data.pcm)
            state.last_packet_at = now
            state.last_packet_at_us = voice_time_us()

    def _drain_ready(self, key, now: float) -> tuple[bytes, int] | None:
        with self._state_lock:
            state = self._users.get(key)
            if state is None:
                return None
            idle = now - state.last_packet_at
            if state.started_at is None:
                if idle >= _IDLE_BUFFER_SECONDS:
                    del self._users[key]
                return None
            if idle < self.silence_seconds and now - state.started_at < self.max_chunk_seconds:
                return None
            pcm = state.buffer.drain()
            state.started_at = None
            return pcm, state.last_packet_at_us

    async def _flush_audio(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            with self._state_lock:
                users = list(self._users)
            for key in users:
                chunk = self._drain_ready(key, time.monotonic())
                if chunk is not None:
                    user_id, playing_persona = key
                    await self._loop.run_in_executor(
                        _FLUSH_EXECUTOR,
                        self._save_user_audio,
                        user_id,
                        *chunk,
                        playing_persona,
                    )

    def forget_user(self, user_id: int) -> None:
        with self._state_lock:
            for persona in (None, "derf", "nic"):
                self._users.pop((user_id, persona), None)

    def _save_user_audio(
        self, user_id: int, pcm: bytes, captured_at_us: int, playing_persona: str | None
    ) -> None:
        try:
            with self._state_lock:
                if self._closed:
                    return
            converted_path = save_audio(user_id, pcm, self.output_dir)
            if not converted_path:
                return
            with self._state_lock:
                closed = self._closed
            if closed:
                os.remove(converted_path)
                return

            # A flushed chunk keeps its capture room if the speaker subsequently moves.
            trace_id = str(uuid.uuid4())
            payload = json.dumps(
                {
                    "user_id": user_id,
                    "audio_path": converted_path,
                    "trace_id": trace_id,
                    "guild_id": self._guild_id,
                    "channel_id": self._channel_id,
                    "captured_at_us": captured_at_us,
                    "playing_persona": playing_persona,
                }
            )
            new_len = redis_client.lpush(WHISPER_QUEUE, payload)
            logger.info(
                "whisper.enqueue_ok user_id=%s trace_id=%s guild_id=%s channel_id=%s queue=%s new_len=%s payload_bytes=%s path=%s",
                user_id,
                trace_id,
                self._guild_id,
                self._channel_id,
                WHISPER_QUEUE,
                new_len,
                len(payload.encode("utf-8")),
                converted_path,
            )
        except Exception:
            logger.exception(
                "capture.flush_failed user_id=%s channel_id=%s", user_id, self._channel_id
            )

    def cleanup(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._users.clear()
        if self._flush_task is not None:
            try:
                self._loop.call_soon_threadsafe(self._flush_task.cancel)
            except RuntimeError:
                # The reader can finish after its event loop has closed.
                pass

    def wants_opus(self):
        return False


def save_audio(user_id: int, pcm_data: bytes, output_dir: str) -> str | None:
    user_dir = os.path.join(output_dir, str(user_id))
    chunk_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex}"
    path = os.path.join(user_dir, f"chunk-{chunk_id}.wav")
    try:
        os.makedirs(user_dir, exist_ok=True)
        audio = AudioSegment(pcm_data, sample_width=2, frame_rate=48000, channels=2)
        audio = audio.set_channels(1).set_frame_rate(16000)
        with wave.open(path, "wb") as wav_file:
            wav_file.setnchannels(audio.channels)
            wav_file.setsampwidth(audio.sample_width)
            wav_file.setframerate(audio.frame_rate)
            wav_file.writeframes(audio.raw_data)
        return path
    except Exception:
        logger.exception("capture.wav_write_failed path=%s", path)
        with suppress(OSError):
            os.remove(path)
        return None
