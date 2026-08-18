"""
Thin async client for Google Gemini's Live API (full-duplex speech-to-speech).

Docs: https://ai.google.dev/gemini-api/docs/live
Endpoint: wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent
(WebSocket only, API key passed as a `?key=` query param -- no native WebRTC
endpoint, same structural situation as xAI's voice API).

Protocol notes (BidiGenerateContent), confirmed against ai.google.dev/api/live:
  - First client message must be `setup` (model, generation_config,
    system_instruction, and turning on input/output audio transcription).
    Server replies with a `setupComplete` message before anything else.
  - Client sends mic audio as `realtime_input.media_chunks` -- base64 PCM16
    mono, 16kHz (Gemini Live requires 16kHz on the way in; this is a hard
    format requirement, not a default like xAI's).
  - Server sends spoken audio back as `serverContent.modelTurn.parts[].
    inlineData.data` -- base64 PCM16 mono, 24kHz.
  - Barge-in is fully automatic server-side (default VAD, no config needed):
    when the server detects you talking over its own reply, it sends
    `serverContent.interrupted: true` in the same stream. Unlike xAI, there's
    no separate truncate call to make -- we just drop whatever's still
    queued locally for playback so it stops immediately.
  - `serverContent.turnComplete: true` marks the end of one assistant turn.
  - Transcripts, once turned on in `setup`, arrive as
    `serverContent.inputTranscription` / `outputTranscription`.

This class owns exactly one voice session (= one WebRTC caller). It:
  - sends `setup` to configure voice/instructions/transcription
  - accepts PCM16 mic audio via `send_audio()` (16kHz) and forwards it as
    `realtime_input.media_chunks` events
  - reads server events off the socket, splits spoken-audio-out
    (`serverContent.modelTurn.parts[].inlineData`) into `output_queue` and
    everything else (transcripts, tool calls, errors, ...) into
    `event_queue` so the caller can relay it to the browser over a WebRTC
    data channel.

NOTE: this is a proof-of-concept written against Gemini's published docs as
of Aug 2026. The Live API (model names especially -- e.g. `gemini-3.1-
flash-live-preview`) moves fast; if the exact event/field names or model id
have shifted since, check `_recv_loop` below and `GEMINI_LIVE_MODEL` against
the current docs first.
"""
from __future__ import annotations

import asyncio
import audioop  # TEMP debug: peak-amplitude check on mic audio
import base64
import json
import logging
import os

import websockets

logger = logging.getLogger("gemini_bridge")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_LIVE_MODEL = os.environ.get("GEMINI_LIVE_MODEL", "models/gemini-3.1-flash-live-preview")
GEMINI_LIVE_URL = os.environ.get(
    "GEMINI_LIVE_URL",
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
)


class GeminiVoiceSession:
    def __init__(
        self,
        instructions: str = "You are a helpful, friendly voice assistant. Keep replies concise.",
        voice: str = "Puck",
        input_rate: int = 16000,
        output_rate: int = 24000,
    ):
        self.instructions = instructions
        self.voice = voice
        self.input_rate = input_rate
        self.output_rate = output_rate

        self._ws: "websockets.WebSocketClientProtocol | None" = None
        self._recv_task: "asyncio.Task | None" = None
        self._chunks_sent = 0  # TEMP debug
        self._bytes_sent = 0  # TEMP debug

        # bytes chunks of assistant speech (PCM16 @ output_rate), None = stream ended
        self.output_queue: "asyncio.Queue[bytes | None]" = asyncio.Queue()
        # every other server event (transcripts, tool calls, errors, lifecycle)
        self.event_queue: "asyncio.Queue[dict]" = asyncio.Queue()

        self._response_in_progress: bool = False

    async def connect(self) -> None:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not set on the backend")

        self._ws = await websockets.connect(
            f"{GEMINI_LIVE_URL}?key={GEMINI_API_KEY}",
            max_size=None,
        )
        await self._send(
            {
                "setup": {
                    "model": GEMINI_LIVE_MODEL,
                    "generation_config": {
                        "response_modalities": ["AUDIO"],
                        "speech_config": {
                            "voice_config": {"prebuilt_voice_config": {"voice_name": self.voice}}
                        },
                    },
                    "system_instruction": {"parts": [{"text": self.instructions}]},
                    # Turn on transcripts so the "events" data channel has
                    # something readable to show, same role xAI's transcript
                    # events play. Default (automatic) VAD handles barge-in
                    # server-side -- see _recv_loop's `interrupted` handling.
                    "input_audio_transcription": {},
                    "output_audio_transcription": {},
                },
            }
        )
        self._recv_task = asyncio.create_task(self._recv_loop())
        logger.info("Gemini Live voice session connected (voice=%s, model=%s)", self.voice, GEMINI_LIVE_MODEL)

    async def _send(self, payload: dict) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps(payload))

    async def send_audio(self, pcm16_bytes: bytes) -> None:
        """Push a chunk of mic audio (PCM16LE @ self.input_rate, must be
        16kHz for Gemini Live) to Gemini."""
        if not pcm16_bytes or self._ws is None:
            return

        self._chunks_sent += 1
        self._bytes_sent += len(pcm16_bytes)
        if self._chunks_sent % 50 == 1:  # TEMP debug: are we actually sending real audio?
            peak = audioop.max(pcm16_bytes, 2)
            logger.info(
                "mic audio: chunk #%d, %d bytes sent so far, this chunk's peak amplitude=%d/32767 (near 0 = silence)",
                self._chunks_sent,
                self._bytes_sent,
                peak,
            )

        await self._send(
            {
                "realtime_input": {
                    "media_chunks": [
                        {
                            "mime_type": f"audio/pcm;rate={self.input_rate}",
                            "data": base64.b64encode(pcm16_bytes).decode("ascii"),
                        }
                    ]
                }
            }
        )

    def _flush_output_audio(self) -> int:
        """Drop everything currently queued for playback. Returns how many
        chunks were dropped (for logging)."""
        dropped = 0
        while True:
            try:
                self.output_queue.get_nowait()
                dropped += 1
            except asyncio.QueueEmpty:
                break
        return dropped

    async def _recv_loop(self) -> None:
        try:
            async for raw in self._ws:  # type: ignore[union-attr]
                if isinstance(raw, (bytes, bytearray)):
                    # We asked for JSON transport (default), so binary frames
                    # aren't expected; ignore defensively.
                    continue

                event = json.loads(raw)
                etype = next(iter(event), "")  # top-level key: setupComplete/serverContent/toolCall/...
                logger.info("Gemini event: %s", etype)  # TEMP debug logging

                if etype == "serverContent":
                    server_content = event["serverContent"]

                    model_turn = server_content.get("modelTurn")
                    if model_turn:
                        for part in model_turn.get("parts", []):
                            inline_data = part.get("inlineData")
                            if inline_data and inline_data.get("data"):
                                self._response_in_progress = True
                                logger.info("  -> audio delta len=%d", len(inline_data["data"]))
                                await self.output_queue.put(base64.b64decode(inline_data["data"]))

                    if server_content.get("interrupted"):
                        # The real, confirmed barge-in signal: Gemini's
                        # server-side VAD detected you talking over its own
                        # reply. Unlike xAI, there's nothing to tell the
                        # server -- it already knows -- so we just drop
                        # whatever's still queued locally so playback stops
                        # immediately instead of finishing the sentence.
                        dropped = self._flush_output_audio()
                        logger.info("barge-in: dropped %d queued audio chunk(s)", dropped)
                        self._response_in_progress = False

                    if server_content.get("turnComplete"):
                        self._response_in_progress = False

                if etype == "error" or "error" in event:
                    logger.warning("Gemini error event: %s", event)

                await self.event_queue.put(event)
        except websockets.ConnectionClosed as exc:
            logger.info("Gemini websocket closed: %s", exc)
        except Exception:
            logger.exception("Gemini recv loop crashed")
        finally:
            await self.output_queue.put(None)
            await self.event_queue.put({"type": "session.closed"})

    async def close(self) -> None:
        if self._recv_task:
            self._recv_task.cancel()
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
