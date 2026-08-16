"""
aiortc MediaStreamTrack that turns the PCM16 audio chunks coming back from
an XAIVoiceSession into a real-time-paced WebRTC audio track the browser
can play.
"""
from __future__ import annotations

import asyncio
import fractions
import time

import av
import numpy as np
from aiortc.mediastreams import MediaStreamTrack

from xai_bridge import XAIVoiceSession

OUTPUT_SAMPLE_RATE = 48000  # standard WebRTC audio clock rate
FRAME_MS = 20
SAMPLES_PER_FRAME = OUTPUT_SAMPLE_RATE * FRAME_MS // 1000  # 960


class XAIAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, session: XAIVoiceSession, source_rate: int = 24000):
        super().__init__()
        self._session = session
        self._source_rate = source_rate
        self._buffer = bytearray()
        self._timestamp = 0
        self._start_time: float | None = None
        self._resampler = (
            av.AudioResampler(format="s16", layout="mono", rate=OUTPUT_SAMPLE_RATE)
            if source_rate != OUTPUT_SAMPLE_RATE
            else None
        )

    async def recv(self):
        if self._start_time is None:
            self._start_time = time.time()

        pcm_bytes = await self._next_frame_bytes()

        arr = np.frombuffer(pcm_bytes, dtype=np.int16).reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
        frame.sample_rate = OUTPUT_SAMPLE_RATE
        frame.pts = self._timestamp
        frame.time_base = fractions.Fraction(1, OUTPUT_SAMPLE_RATE)
        self._timestamp += SAMPLES_PER_FRAME

        # Pace ourselves to real time so aiortc's RTP sender doesn't get a
        # burst of frames all at once.
        target_wall_time = self._start_time + (self._timestamp / OUTPUT_SAMPLE_RATE)
        wait = target_wall_time - time.time()
        if wait > 0:
            await asyncio.sleep(wait)

        return frame

    async def _next_frame_bytes(self) -> bytes:
        needed = SAMPLES_PER_FRAME * 2  # 16-bit samples -> bytes
        while len(self._buffer) < needed:
            try:
                raw = await asyncio.wait_for(self._session.output_queue.get(), timeout=FRAME_MS / 1000)
            except asyncio.TimeoutError:
                # Nothing to speak right now -> pad with silence so playback
                # stays smooth between assistant turns.
                self._buffer.extend(b"\x00" * (needed - len(self._buffer)))
                break

            if raw is None:
                # Session ended.
                self._buffer.extend(b"\x00" * (needed - len(self._buffer)))
                break

            if raw:
                # Tell the session how much of the current item's audio has
                # actually been handed off for playback (in xAI's own
                # source-rate bytes), so it can tell xAI the right
                # audio_end_ms if you interrupt mid-response.
                self._session.mark_played(len(raw))
                self._buffer.extend(self._to_output_rate(raw))

        data = bytes(self._buffer[:needed])
        del self._buffer[:needed]
        return data

    def _to_output_rate(self, raw: bytes) -> bytes:
        if self._resampler is None:
            return raw
        arr = np.frombuffer(raw, dtype=np.int16).reshape(1, -1)
        in_frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
        in_frame.sample_rate = self._source_rate
        out_frames = self._resampler.resample(in_frame)
        if not isinstance(out_frames, list):
            out_frames = [out_frames] if out_frames is not None else []
        return b"".join(f.to_ndarray().tobytes() for f in out_frames)
