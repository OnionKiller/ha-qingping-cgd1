"""Custom ringtone tests: audio conversion, the BLE upload, the service and the select."""

from __future__ import annotations

import dataclasses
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
    assert pad(b"\x80" * 512) == b"\x80" * 512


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
        self.writes: list[bytes] = []
        self.is_connected = True

    async def write_gatt_char(self, char: str, data: bytes, **_: Any) -> None:
        assert char == DATA_WRITE_UUID
        self.writes.append(bytes(data))
        if data[:2] == b"\x08\x10":
            self._client._on_notify(None, bytearray(b"\x04\xff\x10\x00\x09"))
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
