# Architecture

A browser talks to Google's Gemini Live voice model over WebRTC, even
though Gemini's API itself is WebSocket-only. This document covers how,
and why each piece exists.

## One-line summary

**Browser ⇄ WebRTC ⇄ FastAPI/aiortc backend ⇄ WebSocket ⇄ Google Gemini
Live API**, with the backend doing real-time PCM resampling in both
directions and relaying non-audio events to the browser over a WebRTC
data channel.

## Why a backend bridge exists at all

Gemini's voice model (`gemini-3.1-flash-live-preview`, via the Live API) is
exposed at
`wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`
— WebSocket only, its own `BidiGenerateContent` protocol, no native WebRTC
endpoint. The ask was a WebRTC UI, so something has to terminate WebRTC on
one end and speak Gemini's WebSocket protocol on the other. That's the
backend's entire reason for existing — it is not a generic API gateway, it
is specifically a protocol bridge for one call at a time.

## System diagram

```
Browser                          Backend (FastAPI + aiortc)                Gemini
--------                         ---------------------------               ------
getUserMedia() mic  ──┐
                       │  WebRTC audio track
RTCPeerConnection ─────┼──────────────────────►  RTCPeerConnection
  (offer/answer via                                 │
   POST /offer)                                      ▼ resample to PCM16/16kHz
                                              GeminiVoiceSession (gemini_bridge.py)
                                                      │  realtime_input.media_chunks
                                                      ▼
                                              wss://generativelanguage.googleapis.com/... ───► Gemini Live model
                                                      ▲
                                                      │  serverContent.modelTurn (PCM16/24kHz)
                                              GeminiAudioTrack (audio_track.py)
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
| `main.py` | `POST /offer` signaling endpoint; wires everything together per call: creates the `RTCPeerConnection`, the `GeminiVoiceSession`, the outbound `GeminiAudioTrack`, and the mic→Gemini forwarding task. Also `GET /health`, `GET /ice-servers`. |
| `gemini_bridge.py` | Owns exactly one WebSocket connection to Gemini. Sends `setup`/`realtime_input.media_chunks`; splits incoming events into an audio queue (`serverContent.modelTurn.parts[].inlineData`) and an "everything else" queue (transcripts, tool calls, errors) for the data channel. |
| `audio_track.py` | A custom aiortc `MediaStreamTrack` that drains Gemini's PCM16 audio queue, resamples 24kHz → 48kHz, and paces frames to wall-clock time (20ms/frame) so aiortc's RTP sender doesn't get a burst — WebRTC audio has to arrive from the track at roughly real-time cadence, unlike a normal API response. |

ICE servers are a hardcoded constant (`ICE_SERVERS` in `main.py`) rather
than their own module right now — see "STUN only, no TURN" below.

**Why the audio needs resampling at all, and why it's asymmetric:**
Gemini Live requires PCM16 at 16kHz on the way in and always sends PCM16
at 24kHz back out — two different, Google-mandated rates, unlike xAI's
single symmetric rate. WebRTC's standard audio clock rate is 48kHz. Both
directions of the bridge — mic-in (→16kHz) and speech-out (24kHz→48kHz) —
convert using `av.AudioResampler` (PyAV).

**State model:** each `POST /offer` call spins up one `RTCPeerConnection`
+ one `GeminiVoiceSession` (one WebSocket to Gemini) that both live for
exactly the duration of that call, then get torn down together on
`connectionstatechange` → `failed`/`closed`/`disconnected`. There's no
session pooling or reuse across calls — this is deliberately the simplest
thing that works for a POC, not something built to hold many concurrent
calls efficiently.

### External services

- **Google Gemini Live API** — the actual model. Reached over WebSocket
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
   - opens the WebSocket to Gemini and sends `setup` (voice, system
     instruction, transcription flags, audio format implied by the
     model's fixed rates);
   - creates its own `RTCPeerConnection`, registers the mic-forwarding
     coroutine on `pc.on("track")` and the event-relay coroutine on
     `pc.on("datachannel")`;
   - adds a `GeminiAudioTrack` as the outbound track;
   - answers the SDP offer and returns it.
4. ICE negotiation happens in parallel/after signaling — both sides
   gather and test candidate pairs (host, STUN-reflexive — no relay
   candidates right now, see below) until one connects.
5. Once connected: mic audio flows browser → backend → resampled to
   16kHz → `realtime_input.media_chunks` → Gemini, continuously, for the
   whole call. Gemini's spoken replies (24kHz) flow the reverse path.
   Everything else Gemini sends (transcripts, turn lifecycle, errors)
   goes out over the `"events"` data channel as JSON, rendered live in
   the UI.
6. Either side disconnecting (tab closed, network drop, etc.) fires
   `connectionstatechange`, which tears down both the `RTCPeerConnection`
   and the Gemini WebSocket together.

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
  event loop for its duration (mic resampling loop, Gemini recv loop,
  audio pacing loop). Running many concurrent calls means running
  multiple backend instances behind a normal load balancer — there's no
  cross-instance session sharing, and nothing here manages that for you.
- **No session resumption or reconnect logic.** A dropped WebSocket to
  Gemini or a dropped `RTCPeerConnection` just ends the call. The Live
  API supports session resumption; it's not wired up here.
- **Barge-in relies entirely on Gemini's default server-side VAD.** No
  tuning of VAD sensitivity, no manual interruption/cancellation path —
  `serverContent.interrupted` is trusted as-is (see `gemini_bridge.py`).
- **Auth is server-side only.** The backend holds `GEMINI_API_KEY`
  directly; the browser never sees it, and there's no ephemeral-token flow
  to swap in (not needed, since the browser never talks to Gemini
  directly).
