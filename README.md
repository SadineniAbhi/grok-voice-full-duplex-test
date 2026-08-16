# Grok Full-Duplex Voice — WebRTC POC

A minimal proof of concept that lets a browser talk to xAI's **Grok Voice
Agent** (`grok-voice-latest`, full-duplex speech-to-speech) over **WebRTC**.

## Why there's a backend bridge at all

xAI's voice model is exposed over a **WebSocket-only** realtime API
(`wss://api.x.ai/v1/realtime?model=grok-voice-latest`, OpenAI-Realtime-API
compatible) — there's no native WebRTC endpoint on xAI's side. So this POC
puts a small Python bridge in the middle:

```
Browser  <──WebRTC (audio + data channel)──>  FastAPI/aiortc backend  <──WebSocket──>  xAI Grok Voice Agent
```

- The browser gets a real `RTCPeerConnection`, mic capture, and a live
  remote audio track — the actual "WebRTC" experience you asked for.
- The backend terminates that WebRTC connection with
  [aiortc](https://github.com/aiortc/aiortc), resamples mic audio to PCM16,
  forwards it to xAI over the WebSocket session, and turns Grok's spoken
  replies back into an outbound WebRTC audio track.
- A WebRTC data channel (`"events"`) relays every other realtime event
  (transcripts, tool calls, turn lifecycle, errors) to the browser as JSON
  for the on-page log.

## Layout

```
backend/    FastAPI + aiortc signaling/media bridge, talks to xAI over WS
frontend/   Static HTML/JS WebRTC client (nginx in Docker)
docker-compose.yml
```

## Run it

```bash
cp .env.example .env
# edit .env and set XAI_API_KEY=...

docker compose up --build
```

Then open **http://localhost:8080**, hit **Connect**, allow mic access, and
talk. Assistant audio plays back live; the "Live events" panel shows
transcripts/tool calls/etc. as they arrive.

## Run without Docker (dev loop)

```bash
# backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export XAI_API_KEY=...
uvicorn main:app --reload --port 8000

# frontend (separate terminal) — just needs a static file server
cd frontend
cp config.js.template config.js   # or hand-edit BACKEND_URL in it
python -m http.server 8080
```

## Deploying to Fly.io

Both `backend/` and `frontend/` have a `fly.toml` + `Dockerfile` ready to
go, deployed as **two separate Fly apps**.

```bash
# 1. Backend first
cd backend
fly launch --no-deploy   # rename the app if "fullduplex-voice-backend" is taken
fly secrets set XAI_API_KEY=...
fly deploy

# 2. Frontend — point it at the backend's real URL, then deploy
cd ../frontend
fly launch --no-deploy   # rename the app if needed
# edit fly.toml: set [env] BACKEND_URL = "https://<your-backend-app>.fly.dev"
fly deploy
```

`XAI_API_KEY` goes through `fly secrets set`, not `fly.toml`'s `[env]`
block — that file gets committed to your repo, `fly secrets` doesn't.

### Current limitation: STUN only, no TURN relay

ICE is hardcoded to public STUN in `backend/main.py` — no TURN relay is
configured. That's enough for local/Docker/LAN testing, where both peers
can reach each other directly. It is **not** enough once the backend is
deployed somewhere without real inbound UDP reachability from arbitrary
browsers on the internet — which, as configured above (plain HTTPS
service, no special UDP setup), includes this Fly.io deployment: the call
will connect (signaling is HTTPS) but you'll hear nothing, because there's
no path for the actual audio packets to reach the container.

Fly *can* do real inbound UDP, unlike some PaaS platforms, but using that
here would mean a paid dedicated IPv4 address plus patching aiortc's ICE
gathering to bind to Fly's special `fly-global-services` address — real
surgery on a third-party library. A TURN relay sidesteps all of that (both
peers just make outbound connections to it), and this project used to have
one wired up via an `ICE_SERVERS_JSON` env var + `GET /ice-servers`
endpoint — removed for now to keep things simple while STUN-only is enough
for what's being tested. Re-adding it is straightforward if/when this gets
deployed somewhere that needs it: parse a JSON list of ice servers from an
env var, pass it into `RTCConfiguration` on the backend and
`RTCPeerConnection` on the frontend, done.

## Notes / known POC limitations

- **STUN only, no TURN.** See above — works locally/LAN, not once deployed
  somewhere without direct inbound UDP reachability to the backend.
- **Auth stays server-side.** The backend uses your `XAI_API_KEY` directly
  when opening the WebSocket to xAI (never sent to the browser). If you'd
  rather have the browser hold a short-lived credential, swap this for
  xAI's ephemeral-token flow (`xai-client-secret.` tokens) — not needed
  here since the browser never talks to xAI directly.
- **One xAI session per WebRTC call.** No session resumption, reconnect
  logic, or barge-in cancellation handling beyond what `server_vad`
  gives you for free — fine for a POC, not for production.
- **Event schema may drift.** This was built against xAI's docs
  (`docs.x.ai/developers/model-capabilities/audio/voice-agent`) as of
  Aug 2026. `response.output_audio.delta` (with a base64 `delta` field) is
  the field it reads for audio-out; if xAI changes event/field names,
  check `backend/xai_bridge.py`'s `_recv_loop` first — everything else
  in the pipeline is decoupled from that.
- **Codec/rate choices:** PCM16 at 24kHz between backend↔xAI (xAI's
  default), resampled to/from 48kHz for the WebRTC leg since that's the
  standard WebRTC audio clock rate. Swap the `INPUT_RATE` constant in
  `backend/main.py` if you want a different xAI-side rate.
# grok-voice-full-duplex-test
