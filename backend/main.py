"""
FastAPI signaling + media-bridge server.

Browser <--WebRTC--> this server <--WebSocket--> Google Gemini Live API

One POST /offer = one call: we spin up an RTCPeerConnection, a
GeminiVoiceSession, wire the browser's mic track into Gemini and Gemini's
spoken audio back out as a WebRTC track, and (if the browser opened an
"events" data channel) relay every non-audio server event (transcripts,
tool calls, errors, ...) to the browser as JSON.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid

import av
import numpy as np
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamTrack
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from audio_track import GeminiAudioTrack
from gemini_bridge import GeminiVoiceSession

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("backend")

# Gemini Live is asymmetric, unlike xAI: it requires 16kHz PCM16 on the way
# in and always sends 24kHz PCM16 back out. Both get resampled to/from
# WebRTC's standard 48kHz clock rate.
MIC_INPUT_RATE = 16000  # rate we resample the browser's mic audio to before sending to Gemini
GEMINI_OUTPUT_RATE = 24000  # rate Gemini's spoken audio comes back at

# STUN only for now -- no TURN relay configured. Fine for local/LAN testing
# and any deployment where the backend has real inbound UDP reachability;
# won't carry audio on a host that doesn't (e.g. Railway, or Fly.io without
# extra UDP setup) -- see README.md if/when that's needed again.
ICE_SERVERS = [{"urls": "stun:stun.l.google.com:19302"}]

app = FastAPI(title="Gemini Full-Duplex Voice POC")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

pcs: set[RTCPeerConnection] = set()


class OfferBody(BaseModel):
    sdp: str
    type: str
    instructions: str | None = None
    voice: str | None = None


@app.get("/health")
async def health():
    return {"ok": True, "gemini_api_key_configured": bool(os.environ.get("GEMINI_API_KEY"))}


@app.get("/ice-servers")
async def ice_servers():
    """The browser fetches this to configure its RTCPeerConnection with the
    same ICE servers the backend uses (single source of truth)."""
    return {"iceServers": ICE_SERVERS}


@app.post("/offer")
async def offer(body: OfferBody):
    if not os.environ.get("GEMINI_API_KEY"):
        raise HTTPException(500, "GEMINI_API_KEY is not configured on the backend (.env)")

    call_id = str(uuid.uuid4())[:8]
    logger.info("[%s] new call", call_id)

    pc = RTCPeerConnection(
        configuration=RTCConfiguration(iceServers=[RTCIceServer(urls=s["urls"]) for s in ICE_SERVERS])
    )
    pcs.add(pc)

    session = GeminiVoiceSession(
        instructions=body.instructions or "You are a helpful, friendly voice assistant. Keep replies concise.",
        voice=body.voice or "Puck",
        input_rate=MIC_INPUT_RATE,
        output_rate=GEMINI_OUTPUT_RATE,
    )
    await session.connect()

    mic_resampler = av.AudioResampler(format="s16", layout="mono", rate=MIC_INPUT_RATE)

    async def forward_mic_audio(track: MediaStreamTrack):
        try:
            while True:
                frame = await track.recv()
                out_frames = mic_resampler.resample(frame)
                if not isinstance(out_frames, list):
                    out_frames = [out_frames] if out_frames is not None else []
                for out_frame in out_frames:
                    pcm_bytes = out_frame.to_ndarray().astype(np.int16).tobytes()
                    await session.send_audio(pcm_bytes)
        except Exception:
            logger.info("[%s] mic track ended", call_id)

    async def forward_events(channel):
        try:
            while True:
                event = await session.event_queue.get()
                if channel.readyState == "open":
                    channel.send(json.dumps(event))
        except Exception:
            logger.info("[%s] event relay ended", call_id)

    @pc.on("track")
    def on_track(track: MediaStreamTrack):
        logger.info("[%s] received %s track from browser", call_id, track.kind)
        if track.kind == "audio":
            asyncio.ensure_future(forward_mic_audio(track))

    @pc.on("datachannel")
    def on_datachannel(channel):
        logger.info("[%s] data channel opened: %s", call_id, channel.label)
        if channel.label == "events":
            asyncio.ensure_future(forward_events(channel))

    @pc.on("connectionstatechange")
    async def on_connectionstatechange():
        logger.info("[%s] connection state -> %s", call_id, pc.connectionState)
        if pc.connectionState in ("failed", "closed", "disconnected"):
            await session.close()
            await pc.close()
            pcs.discard(pc)

    pc.addTrack(GeminiAudioTrack(session, source_rate=GEMINI_OUTPUT_RATE))

    await pc.setRemoteDescription(RTCSessionDescription(sdp=body.sdp, type=body.type))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)

    return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type, "call_id": call_id}


@app.on_event("shutdown")
async def shutdown():
    await asyncio.gather(*(pc.close() for pc in pcs), return_exceptions=True)
