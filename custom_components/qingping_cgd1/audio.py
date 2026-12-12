"""Convert audio files to the clock's ringtone format.

The CGD1 plays 8-bit unsigned PCM, 8000 Hz, mono, at most 96 KiB including the
512-byte block padding (12.288 s). WAV files are decoded with the standard
library; anything else goes through ffmpeg, which the Home Assistant container
ships with.
"""

from __future__ import annotations

from array import array
import shutil
import subprocess
import sys
from typing import Final, Literal
import wave

SAMPLE_RATE: Final = 8000
MAX_AUDIO_BYTES: Final = 98_304
BLOCK_BYTES: Final = 512
# One byte stays free so the end-of-audio marker always fits.
MAX_SECONDS: Final = (MAX_AUDIO_BYTES - 1) / SAMPLE_RATE

Channel = Literal["mix", "left", "right"]

_PCM16_FULL_SCALE: Final = 32768
_FFMPEG_TIMEOUT: Final = 60


class AudioError(Exception):
    """The file could not be read or converted."""


def _downmix(samples: list[float], channels: int, channel: Channel) -> list[float]:
    if channels == 1:
        return samples
    if channel == "left":
        return samples[0::channels]
    if channel == "right":
        return samples[1::channels]
    frames = zip(*(samples[c::channels] for c in range(channels)), strict=False)
    return [sum(frame) / channels for frame in frames]


def _decode_wav(
    path: str, start: float, seconds: float, channel: Channel
) -> tuple[list[float], int]:
    with wave.open(path, "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        first = min(int(start * rate), wav.getnframes())
        wav.setpos(first)
        # One extra frame keeps the last interpolated sample exact.
        raw = wav.readframes(int(seconds * rate) + 1)
    if width == 1:
        samples = [(b - 128) / 128 for b in raw]
    elif width == 2:  # noqa: PLR2004 -- bytes per sample
        pcm = array("h", raw)
        if sys.byteorder == "big":
            pcm.byteswap()
        samples = [s / _PCM16_FULL_SCALE for s in pcm]
    elif width in (3, 4):
        full = 1 << (8 * width - 1)
        samples = [
            int.from_bytes(raw[i : i + width], "little", signed=True) / full
            for i in range(0, len(raw) - width + 1, width)
        ]
    else:
        msg = f"unsupported WAV sample width: {width} bytes"
        raise AudioError(msg)
    return _downmix(samples, channels, channel), rate


def _decode_ffmpeg(
    path: str, start: float, seconds: float, channel: Channel
) -> tuple[list[float], int]:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        msg = "not a PCM WAV file, and ffmpeg is not installed to convert it"
        raise AudioError(msg)
    # mono fills both
    cmd = [ffmpeg, "-v", "error", "-ss", str(start), "-t", str(seconds), "-i", path]
    cmd += ["-af", "pan=stereo|FL=FL+FC|FR=FR+FC"]
    cmd += ["-ar", str(SAMPLE_RATE), "-f", "s16le", "-"]
    try:
        result = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            cmd, check=True, capture_output=True, timeout=_FFMPEG_TIMEOUT
        )
    except subprocess.CalledProcessError as err:
        msg = f"ffmpeg could not read the file: {err.stderr.decode(errors='replace').strip()}"
        raise AudioError(msg) from err
    except subprocess.TimeoutExpired as err:
        msg = "ffmpeg timed out"
        raise AudioError(msg) from err
    except OSError as err:
        msg = f"cannot run ffmpeg: {err.strerror}"
        raise AudioError(msg) from err
    pcm = array("h", result.stdout[: len(result.stdout) // 4 * 4])
    if sys.byteorder == "big":
        pcm.byteswap()
    samples = [s / _PCM16_FULL_SCALE for s in pcm]
    return _downmix(samples, 2, channel), SAMPLE_RATE


def _resample(samples: list[float], rate: int) -> list[float]:
    """Linear interpolation, as the clOwOck app does."""
    if rate == SAMPLE_RATE or not samples:
        return samples
    ratio = rate / SAMPLE_RATE
    last = len(samples) - 1
    out = []
    for i in range(int(len(samples) / ratio)):
        pos = i * ratio
        j = int(pos)
        a = samples[j]
        b = samples[min(j + 1, last)]
        out.append(a + (b - a) * (pos - j))
    return out


def convert(
    path: str,
    *,
    start: float = 0.0,
    seconds: float | None = None,
    channel: Channel = "mix",
    normalize: bool = False,
) -> bytes:
    """Return the file as 8 kHz mono unsigned 8-bit PCM, trimmed to fit the clock."""
    length = MAX_SECONDS if seconds is None else min(seconds, MAX_SECONDS)
    try:
        samples, rate = _decode_wav(path, start, length, channel)
    except wave.Error, EOFError:
        samples, rate = _decode_ffmpeg(path, start, length, channel)
    except OSError as err:
        msg = f"cannot read {path}: {err.strerror}"
        raise AudioError(msg) from err
    samples = _resample(samples, rate)[: int(length * SAMPLE_RATE)]
    if not samples:
        msg = "no audio left after the start offset"
        raise AudioError(msg)
    if normalize:
        peak = max(abs(s) for s in samples)
        if peak > 0:
            samples = [s / peak for s in samples]
    return bytes(max(0, min(255, round(s * 128) + 128)) for s in samples)


def pad(pcm: bytes) -> bytes:
    """Pad to whole 512-byte blocks: one 00 end marker, then FF."""
    marked = pcm + b"\x00"
    return marked + b"\xff" * (-len(marked) % BLOCK_BYTES)
