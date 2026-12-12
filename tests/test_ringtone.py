"""Custom ringtone tests: audio conversion, the BLE upload, the service and the select."""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
import subprocess
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
import wave

from bleak.backends.device import BLEDevice
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest

from custom_components.qingping_cgd1.audio import (
    MAX_AUDIO_BYTES,
    SAMPLE_RATE,
    AudioError,
    convert,
    pad,
)
from custom_components.qingping_cgd1.client import QingpingClient, pick_custom_slot
from custom_components.qingping_cgd1.const import DOMAIN, RINGTONES
from qingping_cgd1.const import DATA_WRITE_UUID
from tests.conftest import sample_settings
from tests.test_services import _device_id, _setup

if TYPE_CHECKING:
    from pathlib import Path

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry

ALARM_SOUND = "select.qingping_alarm_clock_alarm_sound"
FFMPEG = shutil.which("ffmpeg")


def _write_wav(
    path: Path, rate: int, channels: int, frames: list[tuple[int, ...]]
) -> str:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(
            b"".join(s.to_bytes(2, "little", signed=True) for f in frames for s in f)
        )
    return str(path)


def _to_flac(wav: str, flac: Path) -> str:
    assert FFMPEG is not None
    subprocess.run([FFMPEG, "-v", "error", "-i", wav, str(flac)], check=True)  # noqa: S603
    return str(flac)


# ---------- audio ----------


def test_convert_resamples_and_mixes_stereo(tmp_path: Path) -> None:
    """16 kHz stereo becomes 8 kHz mono; the channel option picks or mixes."""
    frames = [(16384, -16384)] * 1600  # 0.1 s
    path = _write_wav(tmp_path / "a.wav", 16000, 2, frames)
    assert len(convert(path)) == 800
    assert set(convert(path)) == {128}
    assert set(convert(path, channel="left")) == {192}
    assert set(convert(path, channel="right")) == {64}


def test_convert_trims_to_the_clock_limit(tmp_path: Path) -> None:
    """Long files are cut to 12.28 s; start and duration trim further."""
    path = _write_wav(tmp_path / "long.wav", SAMPLE_RATE, 1, [(0,)] * SAMPLE_RATE * 20)
    assert len(convert(path)) == MAX_AUDIO_BYTES - 1
    assert len(convert(path, seconds=2)) == 2 * SAMPLE_RATE
    assert len(convert(path, start=19)) == SAMPLE_RATE


def test_convert_normalize(tmp_path: Path) -> None:
    """Normalize scales the peak to full volume."""
    path = _write_wav(tmp_path / "q.wav", SAMPLE_RATE, 1, [(8192,), (-8192,)])
    assert list(convert(path, normalize=True)) == [255, 0]


def test_convert_errors(tmp_path: Path) -> None:
    """Missing files and an empty selection raise AudioError."""
    with pytest.raises(AudioError):
        convert(str(tmp_path / "missing.wav"))
    path = _write_wav(tmp_path / "s.wav", SAMPLE_RATE, 1, [(0,)] * 10)
    with pytest.raises(AudioError):
        convert(path, start=5)


def test_pad_aligns_to_blocks() -> None:
    """Padding is one 00 end marker, then FF, up to a 512-byte boundary."""
    padded = pad(b"\x80" * 600)
    assert len(padded) == 1024
    assert padded[600] == 0
    assert set(padded[601:]) == {0xFF}


def test_pad_adds_end_marker_to_aligned_audio() -> None:
    """Audio that already fills whole blocks still gets the 00 end marker."""
    padded = pad(b"\x80" * 512)
    assert len(padded) == 1024
    assert padded[512] == 0
    assert set(padded[513:]) == {0xFF}


def test_pad_fits_the_longest_clip(tmp_path: Path) -> None:
    """The longest converted clip plus its end marker fits the clock."""
    path = _write_wav(tmp_path / "long.wav", SAMPLE_RATE, 1, [(0,)] * SAMPLE_RATE * 20)
    padded = pad(convert(path))
    assert len(padded) == MAX_AUDIO_BYTES
    assert padded[-1] == 0


@pytest.mark.skipif(FFMPEG is None, reason="needs ffmpeg")
def test_convert_mono_non_wav_with_channel(tmp_path: Path) -> None:
    """left/right on a mono non-WAV file use its only channel, as for WAV."""
    wav = _write_wav(tmp_path / "m.wav", SAMPLE_RATE, 1, [(16384,)] * 800)
    flac = _to_flac(wav, tmp_path / "m.flac")
    assert set(convert(flac, channel="right")) == {192}
    assert set(convert(flac, channel="left")) == {192}


@pytest.mark.skipif(FFMPEG is None, reason="needs ffmpeg")
def test_convert_stereo_non_wav_picks_channel(tmp_path: Path) -> None:
    """The ffmpeg path picks or mixes stereo channels like the WAV path."""
    wav = _write_wav(tmp_path / "s.wav", SAMPLE_RATE, 2, [(16384, -16384)] * 800)
    flac = _to_flac(wav, tmp_path / "s.flac")
    assert set(convert(flac, channel="left")) == {192}
    assert set(convert(flac, channel="right")) == {64}
    assert set(convert(flac)) == {128}


def test_convert_reports_unrunnable_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ffmpeg that cannot be started is an AudioError, not a raw OSError."""
    broken = tmp_path / "ffmpeg"
    broken.write_text("not a program")
    monkeypatch.setattr(shutil, "which", lambda _: str(broken))
    song = tmp_path / "song.mp3"
    song.write_bytes(b"ID3 not really audio")
    with pytest.raises(AudioError, match="ffmpeg"):
        convert(str(song))


def test_pick_custom_slot_alternates() -> None:
    """Auto uses the custom slot that is not active."""
    assert pick_custom_slot("auto", RINGTONES["beep"]) == RINGTONES["custom_1"]
    assert pick_custom_slot("auto", RINGTONES["custom_1"]) == RINGTONES["custom_2"]
    assert pick_custom_slot("auto", RINGTONES["custom_2"]) == RINGTONES["custom_1"]
    assert pick_custom_slot("custom_2", RINGTONES["custom_2"]) == RINGTONES["custom_2"]


# ---------- BLE upload ----------


class _FakeLink:
    """Answers audio writes the way the clock does."""

    def __init__(self, client: QingpingClient, block_status: int = 0) -> None:
        self._client = client
        self.block_status = block_status
        self.early_status: int | None = None
        self.writes: list[bytes] = []
        self.is_connected = True

    async def write_gatt_char(self, char: str, data: bytes, **_: Any) -> None:
        assert char == DATA_WRITE_UUID
        self.writes.append(bytes(data))
        if data[:2] == b"\x08\x10":
            self._client._on_notify(None, bytearray(b"\x04\xff\x10\x00\x09"))
        elif data[:2] == b"\x81\x08" and len(self.writes) % 4 == 2:
            if self.early_status is not None:
                self._client._on_notify(
                    None, bytearray(b"\x04\xff\x08\x00" + bytes([self.early_status]))
                )
        elif data[:2] == b"\x81\x08" and len(self.writes) % 4 == 1:
            self._client._on_notify(
                None, bytearray(b"\x04\xff\x08\x00" + bytes([self.block_status]))
            )


def _client() -> tuple[QingpingClient, _FakeLink]:
    client = QingpingClient(MagicMock(spec=BLEDevice), b"\x00" * 16, command_timeout=1)
    link = _FakeLink(client)
    client._client = link  # type: ignore[assignment]
    return client, link


async def test_upload_sends_init_then_128_byte_packets() -> None:
    """Init carries size and signature; audio goes out in 4-packet blocks."""
    client, link = _client()
    audio = bytes(range(256)) * 4  # two blocks
    await client.upload_ringtone(audio, b"\xde\xad\xde\xad")
    assert link.writes[0] == b"\x08\x10\x00\x04\x00\xde\xad\xde\xad"
    packets = link.writes[1:]
    assert len(packets) == 8
    assert all(p[:2] == b"\x81\x08" and len(p) == 130 for p in packets)
    assert b"".join(p[2:] for p in packets) == audio
    client._cancel_idle_timer()


async def test_upload_fails_on_block_error() -> None:
    """A non-zero block ACK aborts the upload."""
    client, link = _client()
    link.block_status = 0x07
    with pytest.raises(Exception, match="0x07"):
        await client.upload_ringtone(b"\x80" * 512, b"\xde\xad\xde\xad")


async def test_upload_sends_whole_block_after_early_ok_ack() -> None:
    """An OK ACK before a block's 4th packet does not cut the block short."""
    client, link = _client()
    link.early_status = 0
    audio = bytes(range(256)) * 4  # two blocks
    await client.upload_ringtone(audio, b"\xde\xad\xde\xad")
    packets = link.writes[1:]
    assert len(packets) == 8
    assert b"".join(p[2:] for p in packets) == audio
    client._cancel_idle_timer()


async def test_upload_stops_on_early_error_ack() -> None:
    """An error ACK before a block's 4th packet aborts at once."""
    client, link = _client()
    link.early_status = 0x07
    with pytest.raises(Exception, match="0x07"):
        await client.upload_ringtone(b"\x80" * 1024, b"\xde\xad\xde\xad")
    assert len(link.writes) == 2  # init and the first packet
    client._cancel_idle_timer()


async def test_upload_rejects_unaligned_audio() -> None:
    """Audio must be whole blocks and fit the clock."""
    client, _ = _client()
    with pytest.raises(ValueError, match="blocks"):
        await client.upload_ringtone(b"\x80" * 100, b"\xde\xad\xde\xad")
    with pytest.raises(ValueError, match="blocks"):
        await client.upload_ringtone(
            b"\x80" * (MAX_AUDIO_BYTES + 512), b"\xde\xad\xde\xad"
        )


# ---------- service and select ----------


async def test_upload_service_converts_uploads_and_selects(
    hass: HomeAssistant,
    enable_bluetooth: None,
    mock_entry: MockConfigEntry,
    mock_client: MagicMock,
    tmp_path: Path,
) -> None:
    """The service converts the file, uploads to the free slot and selects it."""
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    path = _write_wav(tmp_path / "r.wav", SAMPLE_RATE, 1, [(0,)] * 1000)
    await _setup(hass, mock_entry)
    await hass.services.async_call(
        DOMAIN,
        "upload_ringtone",
        {"device_id": await _device_id(hass), "file": path},
        blocking=True,
    )
    audio, signature = mock_client.upload_ringtone.await_args.args
    assert len(audio) == 1024
    assert signature == RINGTONES["custom_1"]
    written = mock_client.write_settings.await_args.args[0]
    assert written.ringtone_signature == RINGTONES["custom_1"]


async def test_upload_blocks_other_connections(
    hass: HomeAssistant,
    enable_bluetooth: None,
    mock_entry: MockConfigEntry,
    mock_client: MagicMock,
    tmp_path: Path,
) -> None:
    """A refresh during an upload waits instead of opening a second link."""
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    path = _write_wav(tmp_path / "r.wav", SAMPLE_RATE, 1, [(0,)] * 100)
    await _setup(hass, mock_entry)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_upload(*_: Any) -> None:
        started.set()
        await release.wait()

    mock_client.upload_ringtone.side_effect = slow_upload
    upload = hass.async_create_task(
        hass.services.async_call(
            DOMAIN,
            "upload_ringtone",
            {"device_id": await _device_id(hass), "file": path, "select": False},
            blocking=True,
        )
    )
    await started.wait()
    reads = mock_client.read_firmware.await_count
    coordinator = mock_entry.runtime_data.control
    refresh = hass.async_create_task(coordinator.async_refresh())
    for _ in range(10):
        await asyncio.sleep(0)
    overlapped = mock_client.read_firmware.await_count != reads
    release.set()
    await upload
    await refresh
    assert not overlapped
    assert mock_client.read_firmware.await_count > reads


async def test_upload_service_without_select(
    hass: HomeAssistant,
    enable_bluetooth: None,
    mock_entry: MockConfigEntry,
    mock_client: MagicMock,
    tmp_path: Path,
) -> None:
    """select: false uploads but leaves the alarm sound alone."""
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    path = _write_wav(tmp_path / "r.wav", SAMPLE_RATE, 1, [(0,)] * 100)
    mock_client.read_settings.return_value = dataclasses.replace(
        sample_settings(), ringtone_signature=RINGTONES["custom_1"]
    )
    await _setup(hass, mock_entry)
    mock_client.write_settings.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        "upload_ringtone",
        {"device_id": await _device_id(hass), "file": path, "select": False},
        blocking=True,
    )
    assert mock_client.upload_ringtone.await_args.args[1] == RINGTONES["custom_2"]
    mock_client.write_settings.assert_not_awaited()


async def test_upload_service_rejects_disallowed_path(
    hass: HomeAssistant,
    enable_bluetooth: None,
    mock_entry: MockConfigEntry,
    mock_client: MagicMock,
    tmp_path: Path,
) -> None:
    """Files outside the allowlisted folders are refused."""
    path = _write_wav(tmp_path / "r.wav", SAMPLE_RATE, 1, [(0,)] * 100)
    await _setup(hass, mock_entry)
    with pytest.raises(ServiceValidationError, match="not in an allowed folder"):
        await hass.services.async_call(
            DOMAIN,
            "upload_ringtone",
            {"device_id": await _device_id(hass), "file": path},
            blocking=True,
        )
    mock_client.upload_ringtone.assert_not_awaited()


async def test_upload_service_reports_bad_audio(
    hass: HomeAssistant,
    enable_bluetooth: None,
    mock_entry: MockConfigEntry,
    mock_client: MagicMock,
    tmp_path: Path,
) -> None:
    """A file that cannot be read is a validation error."""
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    await _setup(hass, mock_entry)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "upload_ringtone",
            {"device_id": await _device_id(hass), "file": str(tmp_path / "x.wav")},
            blocking=True,
        )
    mock_client.upload_ringtone.assert_not_awaited()


async def test_alarm_sound_select(
    hass: HomeAssistant,
    enable_bluetooth: None,
    mock_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Unknown signatures show as unknown; choosing a sound writes its signature."""
    await _setup(hass, mock_entry)
    assert hass.states.get(ALARM_SOUND).state == "unknown"
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": ALARM_SOUND, "option": "cuckoo"},
        blocking=True,
    )
    written = mock_client.write_settings.await_args.args[0]
    assert written.ringtone_signature == RINGTONES["cuckoo"]
