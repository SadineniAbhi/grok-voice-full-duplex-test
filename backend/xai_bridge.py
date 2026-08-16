"""
Thin async client for xAI's Grok Voice Agent (Realtime) API.

Docs: https://docs.x.ai/developers/model-capabilities/audio/voice-agent
Endpoint: wss://api.x.ai/v1/realtime?model=grok-voice-latest  (WebSocket only).

Note: xAI advertises this as "OpenAI-Realtime-API-compatible". Confirmed
directly against docs.x.ai/developers/rest-api-reference/inference/voice
(the full event reference -- an earlier guide page turned out to be an
incomplete source, don't trust that one). Barge-in support, confirmed:
  - input_audio_buffer.speech_started / speech_stopped: server VAD's
    detection events.
  - response.output_audio.delta carries item_id + content_index on every
    chunk, alongside the base64 delta itself.
  - conversation.item.truncate (client -> server): {type, item_id,
    content_index, audio_end_ms} -- tells xAI's own conversation record
    how much of a given assistant item's audio was actually heard before
    interruption; server confirms with conversation.item.truncated.
  - response.cancel exists too, but per xAI's own docs is only needed for
    *manual* (non-VAD) cancellation -- "In VAD mode, interruptions are
    automatic." So with server_vad (what this project uses), we don't
    send response.cancel ourselves.

This class owns exactly one voice session (= one WebRTC caller). It:
  - sends `session.update` to configure voice/instructions/turn-detection
  - accepts PCM16 mic audio via `send_audio()` and forwards it as
    `input_audio_buffer.append` events
  - reads server events off the socket, splits spoken-audio-out
    (`response.output_audio.delta`) into `output_queue` and everything else
    (transcripts, tool calls, errors, ...) into `event_queue` so the caller
    can relay it to the browser over a WebRTC data channel.

NOTE: this is a proof-of-concept written against xAI's published docs as of
Aug 2026. If the exact event/field names have shifted since, check the
`_recv_loop` below against the current docs first.
"""
from __future__ import annotations

import asyncio
import audioop  # TEMP debug: peak-amplitude check on mic audio
import base64
import json
import logging
import os

import websockets

logger = logging.getLogger("xai_bridge")

XAI_REALTIME_URL = os.environ.get(
    "XAI_REALTIME_URL", "wss://api.x.ai/v1/realtime?model=grok-voice-latest"
)
XAI_API_KEY = os.environ.get("XAI_API_KEY")


class XAIVoiceSession:
    def __init__(
        self,
        instructions: str = "You are a helpful, friendly voice assistant. Keep replies concise.",
        voice: str = "eve",
        input_rate: int = 24000,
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

        # Barge-in bookkeeping: which assistant item is currently playing
        # (item_id/content_index, read straight off each delta event) and
        # how many bytes of *its* audio we've actually handed off for
        # playback -- not just received -- so that on
        # input_audio_buffer.speech_started we can tell xAI exactly how
        # much of it you really heard via conversation.item.truncate.
        self._current_item_id: str | None = None
        self._current_content_index: int = 0
        self._bytes_played_current_item: int = 0
        self._response_in_progress: bool = False

    async def connect(self) -> None:
        if not XAI_API_KEY:
            raise RuntimeError("XAI_API_KEY is not set on the backend")

        self._ws = await websockets.connect(
            XAI_REALTIME_URL,
            extra_headers={"Authorization": f"Bearer {XAI_API_KEY}"},
            max_size=None,
        )
        await self._send(
            {
                "type": "session.update",
                "session": {
                    "voice": self.voice,
                    "instructions": self.instructions,
                    # Plain server_vad, xAI's own defaults (threshold 0.85,
                    # prefix_padding_ms 333, silence_duration_ms unset) --
                    # no custom tuning. xAI's docs state server_vad barge-in
                    # is fully automatic server-side; see _recv_loop's
                    # input_audio_buffer.speech_started handling for how we
                    # deal with our own leftover audio backlog + tell xAI
                    # how much of the interrupted item you actually heard.
                    "turn_detection": {"type": "server_vad"},
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": self.input_rate}},
                        "output": {"format": {"type": "audio/pcm", "rate": self.output_rate}},
                    },
                },
            }
        )
        self._recv_task = asyncio.create_task(self._recv_loop())
        logger.info("xAI voice session connected (voice=%s)", self.voice)

    async def _send(self, payload: dict) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps(payload))

    async def send_audio(self, pcm16_bytes: bytes) -> None:
        """Push a chunk of mic audio (PCM16LE @ self.input_rate) to Grok."""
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
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm16_bytes).decode("ascii"),
            }
        )

    def mark_played(self, n_bytes: int) -> None:
        """Called by XAIAudioTrack every time it actually hands off a real
        (non-silence) chunk for playback, so we know how much of the
        current item you've actually heard by the time you interrupt."""
        self._bytes_played_current_item += n_bytes

    async def _truncate_current_item(self) -> None:
        """Tell xAI how much of the current assistant item you actually
        heard before interrupting, so its own conversation record doesn't
        keep the part you never heard."""
        if not self._current_item_id:
            return
        audio_end_ms = int(self._bytes_played_current_item / (2 * self.output_rate / 1000))
        await self._send(
            {
                "type": "conversation.item.truncate",
                "item_id": self._current_item_id,
                "content_index": self._current_content_index,
                "audio_end_ms": audio_end_ms,
            }
        )
        logger.info(
            "sent conversation.item.truncate for item=%s content_index=%d audio_end_ms=%d",
            self._current_item_id,
            self._current_content_index,
            audio_end_ms,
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
                etype = event.get("type", "")
                logger.info("xAI event: %s", etype)  # TEMP debug logging

                if etype == "response.output_audio.delta":
                    item_id = event.get("item_id")
                    content_index = event.get("content_index", 0)
                    if item_id and item_id != self._current_item_id:
                        # A new assistant item started speaking.
                        self._current_item_id = item_id
                        self._current_content_index = content_index
                        self._bytes_played_current_item = 0

                    delta = event.get("delta") or event.get("audio")
                    logger.info("  -> audio delta present=%s len=%s", bool(delta), len(delta) if delta else 0)
                    if delta:
                        await self.output_queue.put(base64.b64decode(delta))
                    continue

                if etype == "response.created":
                    self._response_in_progress = True

                if etype == "response.done":
                    self._response_in_progress = False

                if etype == "input_audio_buffer.speech_started":
                    # The real, confirmed barge-in signal: xAI's server VAD
                    # just detected you talking. If a response is actively
                    # playing, tell xAI exactly how much of it you actually
                    # heard (conversation.item.truncate), then drop whatever
                    # of it is still sitting in our local queue so it stops
                    # playing immediately instead of finishing the sentence.
                    if self._response_in_progress and self._current_item_id:
                        await self._truncate_current_item()
                        dropped = self._flush_output_audio()
                        logger.info("barge-in: dropped %d queued audio chunk(s)", dropped)
                        self._current_item_id = None
                        self._bytes_played_current_item = 0

                if etype == "error":
                    logger.warning("xAI error event: %s", event)

                await self.event_queue.put(event)
        except websockets.ConnectionClosed as exc:
            logger.info("xAI websocket closed: %s", exc)
        except Exception:
            logger.exception("xAI recv loop crashed")
        finally:
            await self.output_queue.put(None)
            await self.event_queue.put({"type": "session.closed"})

    async def close(self) -> None:
        if self._recv_task:
            self._recv_task.cancel()
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
