# Gemini Full-Duplex Voice — WebRTC POC

A minimal proof of concept that lets a browser talk to Google's **Gemini
Live API** (full-duplex speech-to-speech, e.g. `gemini-3.1-flash-live-preview`)
over **WebRTC**.

## Why there's a backend bridge at all

Gemini's voice model is exposed over a **WebSocket-only** realtime API
(`wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`)
— there's no native WebRTC endpoint on Google's side. So this POC puts a
small Python bridge in the middle:

```
Browser  <──WebRTC (audio + data channel)──>  FastAPI/aiortc backend  <──WebSocket──>  Gemini Live API
```

- The browser gets a real `RTCPeerConnection`, mic capture, and a live
  remote audio track — the actual "WebRTC" experience you asked for.
- The backend terminates that WebRTC connection with
  [aiortc](https://github.com/aiortc/aiortc), resamples mic audio to PCM16
  16kHz, forwards it to Gemini over the WebSocket session, and turns
  Gemini's spoken replies (PCM16 24kHz) back into an outbound WebRTC audio
  track.
- A WebRTC data channel (`"events"`) relays every other realtime event
  (transcripts, tool calls, turn lifecycle, errors) to the browser as JSON
  for the on-page log.

## Layout

```
backend/    FastAPI + aiortc signaling/media bridge, talks to Gemini over WS
frontend/   Static HTML/JS WebRTC client (nginx in Docker)
docker-compose.yml
```

## Run it

```bash
cp .env.example .env
# edit .env and set GEMINI_API_KEY=...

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
export GEMINI_API_KEY=...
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
fly launch --no-deploy   # rename the app if "gemini-fullduplex-voice-backend" is taken
fly secrets set GEMINI_API_KEY=...
fly deploy

# 2. Frontend — point it at the backend's real URL, then deploy
cd ../frontend
fly launch --no-deploy   # rename the app if needed
# edit fly.toml: set [env] BACKEND_URL = "https://<your-backend-app>.fly.dev"
fly deploy
```

`GEMINI_API_KEY` goes through `fly secrets set`, not `fly.toml`'s `[env]`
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
- **Auth stays server-side.** The backend uses your `GEMINI_API_KEY`
  directly when opening the WebSocket to Gemini (never sent to the
  browser). If you'd rather have the browser hold a short-lived credential,
  swap this for Gemini's ephemeral-token flow — not needed here since the
  browser never talks to Gemini directly.
- **One Gemini session per WebRTC call.** No session resumption or
  reconnect logic — fine for a POC, not for production. Barge-in
  *is* handled: Gemini's default server-side VAD sends
  `serverContent.interrupted` and the bridge drops queued audio
  immediately, no extra config needed (see `backend/gemini_bridge.py`).
- **Event schema may drift.** This was built against Gemini's docs
  (`ai.google.dev/gemini-api/docs/live` and `ai.google.dev/api/live`) as of
  Aug 2026. `serverContent.modelTurn.parts[].inlineData` (base64 PCM audio)
  is the field it reads for audio-out; if Google changes event/field names
  or the live model id, check `backend/gemini_bridge.py`'s `_recv_loop`
  first — everything else in the pipeline is decoupled from that.
- **Codec/rate choices:** Gemini Live is asymmetric — PCM16 at 16kHz
  in, PCM16 at 24kHz out (both Google-mandated, not configurable per the
  API) — resampled to/from 48kHz for the WebRTC leg since that's the
  standard WebRTC audio clock rate. See `MIC_INPUT_RATE` /
  `GEMINI_OUTPUT_RATE` in `backend/main.py`.
