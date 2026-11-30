from types import SimpleNamespace
from unittest.mock import Mock

from discord.ext.voice_recv.rtp import FakePacket

from bot.voice_receive import OPUS_SILENCE, CaptureVoiceClient, _process_packet


def make_decoder(protocol_version=1):
    session = Mock(ready=True)
    state = SimpleNamespace(dave_protocol_version=protocol_version, dave_session=session)
    client = Mock(_connection=state)
    client._get_id_from_ssrc.return_value = 123
    decoder = Mock(ssrc=7, _cached_id=None, _dorf_dave_ready=False, _dorf_last_drop=float("-inf"))
    decoder.sink.voice_client = client
    decoder.sink.wants_opus.return_value = False
    decoder._decode_packet.side_effect = lambda packet: (packet, packet.decrypted_data)
    return decoder, session


def test_resolves_sender_and_decrypts_before_opus():
    decoder, session = make_decoder()
    session.decrypt.return_value = b"opus"
    packet = SimpleNamespace(decrypted_data=b"ciphertext", sequence=6, timestamp=960)

    result = _process_packet(decoder, packet)

    session.decrypt.assert_called_once()
    user, _, data = session.decrypt.call_args.args
    assert (user, data) == (123, b"ciphertext")
    assert result.pcm == b"opus"


def test_drops_failed_dave_packet_before_opus():
    decoder, session = make_decoder()
    session.decrypt.side_effect = ValueError("Failed to decrypt")
    packet = SimpleNamespace(decrypted_data=b"ciphertext", sequence=6, timestamp=960)

    assert _process_packet(decoder, packet) is None
    decoder._decode_packet.assert_not_called()
    assert (decoder._last_seq, decoder._last_ts) == (6, 960)


def test_conceals_missing_dave_frame_without_decoding_buffered_ciphertext():
    decoder, session = make_decoder()
    decoder._decoder.decode.return_value = b"concealed"

    result = _process_packet(decoder, FakePacket(7, 6, 960))

    assert result.pcm == b"concealed"
    decoder._decoder.decode.assert_called_once_with(None, fec=False)
    decoder._decode_packet.assert_not_called()
    session.decrypt.assert_not_called()


def test_passes_clear_audio_and_discord_silence():
    for protocol, data in ((0, b"opus"), (1, OPUS_SILENCE)):
        decoder, session = make_decoder(protocol)
        packet = SimpleNamespace(decrypted_data=data, sequence=6, timestamp=960)

        assert _process_packet(decoder, packet).pcm == data
        session.decrypt.assert_not_called()


def test_gateway_can_remove_speaker_after_reader_stops():
    client = SimpleNamespace(_id_to_ssrc={123: 7}, _ssrc_to_id={7: 123}, _reader=None)

    CaptureVoiceClient._remove_ssrc(client, user_id=123)

    assert client._id_to_ssrc == client._ssrc_to_id == {}
