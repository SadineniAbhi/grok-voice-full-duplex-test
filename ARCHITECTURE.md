# Architecture

A browser talks to xAI's Grok Voice Agent over WebRTC, even though Grok's
API itself is WebSocket-only. This document covers how, and why each piece
exists.

## One-line summary

**Browser ⇄ WebRTC ⇄ FastAPI/aiortc backend ⇄ WebSocket ⇄ xAI Grok Voice
Agent**, with the backend doing real-time PCM resampling in both
directions and relaying non-audio events to the browser over a WebRTC
data channel.

## Why a backend bridge exists at all

xAI's voice model (`grok-voice-latest`) is exposed at
`wss://api.x.ai/v1/realtime` — WebSocket only, OpenAI-Realtime-API
compatible, no native WebRTC endpoint. The ask was a WebRTC UI, so
something has to terminate WebRTC on one end and speak xAI's WebSocket
protocol on the other. That's the backend's entire reason for existing —
it is not a generic API gateway, it is specifically a protocol bridge for
one call at a time.

## System diagram

```
Browser                          Backend (FastAPI + aiortc)                xAI
--------                         ---------------------------               ---
getUserMedia() mic  ──┐
                       │  WebRTC audio track
RTCPeerConnection ─────┼──────────────────────►  RTCPeerConnection
  (offer/answer via                                 │
   POST /offer)                                      ▼ resample to PCM16/24kHz
                                              XAIVoiceSession (xai_bridge.py)
                                                      │  input_audio_buffer.append
                                                      ▼
                                              wss://api.x.ai/v1/realtime ───► Grok Voice Agent
                                                      ▲
                                                      │  response.output_audio.delta
                                              XAIAudioTrack (audio_track.py)
<audio> element  ◄─────────────────────────────  resample to 48kHz, pace to real time
"events" data channel  ◄────────────────────────  everything else (transcripts, tool
                                                    calls, errors, lifecycle)
```

## Components

### Frontend (`frontend/`)

Plain HTML/CSS/vanilla JS, no build step, served by nginx in Docker.

- `app.js` owns the whole call lifecycle: `getUserMedia` → fetch
  `/ice-servers` → create `RTCPeerConnection` → create offer → `POST
  /offer` → `setRemoteDescription(answer)`. It also opens a `"events"`
  data channel before the offer, and renders whatever JSON arrives on it
  as a live log.
- `config.js` is generated at container start (`docker-entrypoint.sh`,
  `envsubst`) from `config.js.template`, so the backend's URL is a runtime
  env var (`BACKEND_URL`), not baked into the image at build time.
- nginx's own `listen` port is templated the same way, so the container
  binds to whatever `$PORT` the platform assigns (needed on some PaaS
  targets; Fly.io lets you fix it via `internal_port` in `fly.toml`
  instead).

### Backend (`backend/`)

FastAPI app, one Python process per deployment (not per call).

| File | Responsibility |
|---|---|
| `main.py` | `POST /offer` signaling endpoint; wires everything together per call: creates the `RTCPeerConnection`, the `XAIVoiceSession`, the outbound `XAIAudioTrack`, and the mic→xAI forwarding task. Also `GET /health`, `GET /ice-servers`. |
| `xai_bridge.py` | Owns exactly one WebSocket connection to xAI. Sends `session.update`/`input_audio_buffer.append`; splits incoming events into an audio queue (`response.output_audio.delta`) and an "everything else" queue (transcripts, tool calls, errors) for the data channel. |
| `audio_track.py` | A custom aiortc `MediaStreamTrack` that drains xAI's PCM16 audio queue, resamples 24kHz → 48kHz, and paces frames to wall-clock time (20ms/frame) so aiortc's RTP sender doesn't get a burst — WebRTC audio has to arrive from the track at roughly real-time cadence, unlike a normal API response. |

ICE servers are a hardcoded constant (`ICE_SERVERS` in `main.py`) rather
than their own module right now — see "STUN only, no TURN" below.

**Why the audio needs resampling at all:** xAI speaks PCM16 at 24kHz
(configurable, 24kHz is its default); WebRTC's standard audio clock rate
is 48kHz. Both directions of the bridge — mic-in and speech-out — convert
between the two using `av.AudioResampler` (PyAV).

**State model:** each `POST /offer` call spins up one `RTCPeerConnection`
+ one `XAIVoiceSession` (one WebSocket to xAI) that both live for exactly
the duration of that call, then get torn down together on
`connectionstatechange` → `failed`/`closed`/`disconnected`. There's no
session pooling or reuse across calls — this is deliberately the simplest
thing that works for a POC, not something built to hold many concurrent
calls efficiently.

### External services

- **xAI Grok Voice Agent** — the actual model. Reached over WebSocket
  only; the backend is its only client, never the browser.
- **STUN** — Google's public STUN server, hardcoded. No TURN relay is
  configured right now (see "STUN only, no TURN" in `README.md`), so this
  only carries audio when both peers can reach each other directly —
  local/LAN testing, not most PaaS deployments. See the published artifact
  ["WebRTC for REST
  People"](https://claude.ai/code/artifact/f84dbf7f-ad07-445b-825a-3df0d530ac53)
  for the full explanation of ICE/STUN/TURN if any of this is unfamiliar.

## Request/call lifecycle

1. Browser fetches `GET /ice-servers` — same ICE server list the backend
   itself will use.
2. Browser calls `getUserMedia`, builds an `RTCPeerConnection`, opens an
   `"events"` data channel, creates an SDP offer.
3. Browser `POST /offer`s that SDP. Backend, in one handler:
   - opens the WebSocket to xAI and sends `session.update` (voice,
     instructions, `turn_detection: server_vad`, audio format);
   - creates its own `RTCPeerConnection`, registers the mic-forwarding
     coroutine on `pc.on("track")` and the event-relay coroutine on
     `pc.on("datachannel")`;
   - adds an `XAIAudioTrack` as the outbound track;
   - answers the SDP offer and returns it.
4. ICE negotiation happens in parallel/after signaling — both sides
   gather and test candidate pairs (host, STUN-reflexive — no relay
   candidates right now, see below) until one connects.
5. Once connected: mic audio flows browser → backend → resampled →
   `input_audio_buffer.append` → xAI, continuously, for the whole call.
   xAI's spoken replies flow the reverse path. Everything else xAI sends
   (transcripts, tool calls, turn lifecycle, errors) goes out over the
   `"events"` data channel as JSON, rendered live in the UI.
6. Either side disconnecting (tab closed, network drop, etc.) fires
   `connectionstatechange`, which tears down both the `RTCPeerConnection`
   and the xAI WebSocket together.

## Deployment topology

Two independently deployable units, always:

- **`docker-compose.yml`** — local dev, both containers on one Docker
  network, default STUN is enough on one machine.
- **Fly.io** — two separate Fly apps (`backend/fly.toml`,
  `frontend/fly.toml`), deployed backend-first so the frontend's
  `BACKEND_URL` can point at its real `.fly.dev` address. Audio won't
  work there yet, for the same structural reason it wouldn't on most PaaS
  platforms without inbound UDP — see "STUN only, no TURN" in
  `README.md` for the full rationale, including why a TURN relay (rather
  than Fly's raw-UDP path) is the planned fix.

Nothing here assumes a specific platform beyond "runs a Docker container
and can reach the internet" — the `Dockerfile`s are the actual portable
unit; `fly.toml` is just Fly's dialect for describing how to run them.

## Deliberate non-goals (POC scope)

- **No horizontal scaling story.** Each call pins one Python process's
  event loop for its duration (mic resampling loop, xAI recv loop, audio
  pacing loop). Running many concurrent calls means running multiple
  backend instances behind a normal load balancer — there's no
  cross-instance session sharing, and nothing here manages that for you.
- **No session resumption or reconnect logic.** A dropped WebSocket to
  xAI or a dropped `RTCPeerConnection` just ends the call. xAI's API
  supports resumption (`resumption.enabled` + `conversation_id`); it's
  not wired up here.
- **No barge-in/interruption handling beyond what `server_vad` gives for
  free.** No explicit `response.cancel` on user speech during assistant
  playback.
- **Auth is server-side only.** The backend holds `XAI_API_KEY` directly;
  the browser never sees it, and there's no ephemeral-token flow to swap
  in (not needed, since the browser never talks to xAI directly).
