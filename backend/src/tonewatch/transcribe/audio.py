"""Decode the voice portion of a finished recording to 16 kHz mono PCM."""

from __future__ import annotations

import io
import wave
from typing import TYPE_CHECKING, Any, cast

import av
import numpy as np

if TYPE_CHECKING:
    from pathlib import Path

SAMPLE_RATE = 16_000


def decode_voice(path: Path, *, offset_s: float, max_s: float) -> np.ndarray:
    """Return signed 16-bit mono samples from ``offset_s`` for at most ``max_s`` seconds.

    Decoding stops once enough audio is read, so a long file costs no more than the cap.
    """
    start = max(0, round(offset_s * SAMPLE_RATE))
    limit = start + max(0, round(max_s * SAMPLE_RATE))
    chunks: list[np.ndarray] = []
    total = 0
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = cast("Any", av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE))
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                samples = np.asarray(out.to_ndarray(), dtype=np.int16).reshape(-1)
                chunks.append(samples)
                total += samples.size
            if total >= limit:
                break
        else:
            for out in resampler.resample(None):
                samples = np.asarray(out.to_ndarray(), dtype=np.int16).reshape(-1)
                chunks.append(samples)
    pcm = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
    return pcm[start:limit]


def wav_bytes(pcm: np.ndarray) -> bytes:
    """Wrap 16 kHz mono 16-bit samples in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(SAMPLE_RATE)
        output.writeframes(np.asarray(pcm, dtype="<i2").tobytes())
    return buffer.getvalue()
