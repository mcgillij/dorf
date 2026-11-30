"""Decode Discord DAVE audio before handing it to the capture sink."""

import logging
import time

import davey
from discord.ext.voice_recv import VoiceRecvClient
from discord.ext.voice_recv.opus import Decoder, PacketDecoder, VoiceData
from discord.ext.voice_recv.rtp import OPUS_SILENCE
from discord.opus import OpusError

logger = logging.getLogger(__name__)


class CaptureVoiceClient(VoiceRecvClient):
    def _remove_ssrc(self, *, user_id: int) -> None:
        # The gateway can deliver a disconnect after the audio reader stops.
        ssrc = self._id_to_ssrc.pop(user_id, None)
        if ssrc is not None:
            self._ssrc_to_id.pop(ssrc, None)
            if self._reader:
                self._reader.speaking_timer.drop_ssrc(ssrc)


def _warn_dropped_packet(decoder, stage, reason):
    now = time.monotonic()
    if now - getattr(decoder, "_dorf_last_drop", float("-inf")) >= 10:
        decoder._dorf_last_drop = now
        logger.warning("voice_receive.packet_dropped stage=%s reason=%s", stage, reason)


def _process_packet(decoder, packet):
    sink = decoder.sink
    client = sink.voice_client
    if decoder._cached_id is None:
        decoder._cached_id = client._get_id_from_ssrc(decoder.ssrc)
    member = decoder._get_cached_member()
    decoder._last_seq = packet.sequence
    decoder._last_ts = packet.timestamp

    state = client._connection
    uses_dave = state.dave_protocol_version > 0
    decrypted = False
    if packet:
        data = packet.decrypted_data
        if not data:
            return None
        if uses_dave and data != OPUS_SILENCE:
            session = state.dave_session
            user_id = decoder._cached_id
            if session is None or not session.ready or user_id is None:
                _warn_dropped_packet(decoder, "dave", "session or sender unavailable")
                return None
            try:
                packet.decrypted_data = session.decrypt(user_id, davey.MediaType.audio, data)
                decrypted = packet.decrypted_data != data
            except ValueError as error:
                _warn_dropped_packet(decoder, "dave", error)
                return None

    pcm = None
    if not sink.wants_opus():
        try:
            if uses_dave and not packet:
                # The next buffered frame is encrypted. Conceal this loss without
                # passing its ciphertext to the decoder for forward error correction.
                pcm = decoder._decoder.decode(None, fec=False)
            else:
                packet, pcm = decoder._decode_packet(packet)
        except OpusError as error:
            _warn_dropped_packet(decoder, "opus", error)
            decoder._decoder = Decoder()
            return None

    if decrypted and not getattr(decoder, "_dorf_dave_ready", False):
        decoder._dorf_dave_ready = True
        logger.info("voice_receive.dave_decoded speaker_is_bot=%s", getattr(member, "bot", None))
    return VoiceData(packet, member, pcm=pcm)


def patch_voice_recv_opus_decoder() -> None:
    """Install the receive adapter for the locked voice_recv PacketDecoder."""
    PacketDecoder._process_packet = _process_packet


def failed_reader_parts(voice_client) -> list[str]:
    # A quiet room does not send RTP. Check the reader, not packet timestamps.
    reader = getattr(voice_client, "_reader", None)
    if not reader or not voice_client.is_listening():
        return []

    failed = []
    for name in ("packet_router", "event_router", "keepalive"):
        part = getattr(reader, name, None)
        if hasattr(part, "is_alive") and not part.is_alive():
            failed.append(name)
    if getattr(reader, "error", None) is not None:
        failed.append("reader_error")
    return failed
