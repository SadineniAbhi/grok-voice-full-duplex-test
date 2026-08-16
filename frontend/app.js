const BACKEND_URL = (window.__CONFIG__ && window.__CONFIG__.BACKEND_URL) || "http://localhost:8000";

const connectBtn = document.getElementById("connectBtn");
const disconnectBtn = document.getElementById("disconnectBtn");
const muteBtn = document.getElementById("muteBtn");
const statusEl = document.getElementById("status");
const remoteAudio = document.getElementById("remoteAudio");
const logEl = document.getElementById("log");
const voiceInput = document.getElementById("voice");
const instructionsInput = document.getElementById("instructions");

let pc = null;
let localStream = null;
let eventsChannel = null;
let muted = false;

function setStatus(text, cls) {
  statusEl.textContent = text;
  statusEl.className = `status ${cls}`;
}

function log(entry) {
  const div = document.createElement("div");
  div.className = "entry";
  const time = new Date().toLocaleTimeString();
  const text = typeof entry === "string" ? entry : JSON.stringify(entry);
  div.innerHTML = `<span class="t">[${time}]</span> ${escapeHtml(text)}`;
  logEl.appendChild(div);
  logEl.scrollTop = logEl.scrollHeight;
}

function escapeHtml(s) {
  return s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
}

async function fetchIceServers() {
  const fallback = [{ urls: "stun:stun.l.google.com:19302" }];
  try {
    const resp = await fetch(`${BACKEND_URL}/ice-servers`);
    if (!resp.ok) throw new Error(`status ${resp.status}`);
    const data = await resp.json();
    return data.iceServers && data.iceServers.length ? data.iceServers : fallback;
  } catch (err) {
    log(`/ice-servers fetch failed (${err.message}), falling back to public STUN only`);
    return fallback;
  }
}

async function connect() {
  setStatus("connecting", "connecting");
  connectBtn.disabled = true;
  log(`backend: ${BACKEND_URL}`);

  try {
    localStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    setStatus("mic denied", "error");
    connectBtn.disabled = false;
    log(`getUserMedia failed: ${err.message}`);
    return;
  }

  const iceServers = await fetchIceServers();
  log(`ice servers: ${iceServers.map((s) => s.urls).join(", ")}`);
  pc = new RTCPeerConnection({ iceServers });

  localStream.getTracks().forEach((track) => pc.addTrack(track, localStream));

  pc.ontrack = (event) => {
    remoteAudio.srcObject = event.streams[0];
  };

  pc.onconnectionstatechange = () => {
    log(`connection state: ${pc.connectionState}`);
    if (pc.connectionState === "connected") {
      setStatus("connected", "connected");
      disconnectBtn.disabled = false;
      muteBtn.disabled = false;
    } else if (["failed", "disconnected", "closed"].includes(pc.connectionState)) {
      setStatus(pc.connectionState, "error");
      teardown();
    }
  };

  eventsChannel = pc.createDataChannel("events");
  eventsChannel.onmessage = (msg) => {
    try {
      const event = JSON.parse(msg.data);
      log(event);
    } catch {
      log(msg.data);
    }
  };
  eventsChannel.onopen = () => log("events channel open");

  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  await waitForIceGathering(pc);

  const resp = await fetch(`${BACKEND_URL}/offer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      sdp: pc.localDescription.sdp,
      type: pc.localDescription.type,
      voice: voiceInput.value.trim() || undefined,
      instructions: instructionsInput.value.trim() || undefined,
    }),
  });

  if (!resp.ok) {
    const body = await resp.text();
    setStatus("error", "error");
    log(`backend /offer failed (${resp.status}): ${body}`);
    teardown();
    return;
  }

  const answer = await resp.json();
  await pc.setRemoteDescription(answer);
  log(`call_id: ${answer.call_id}`);
}

function waitForIceGathering(peerConnection) {
  if (peerConnection.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    function check() {
      if (peerConnection.iceGatheringState === "complete") {
        peerConnection.removeEventListener("icegatheringstatechange", check);
        resolve();
      }
    }
    peerConnection.addEventListener("icegatheringstatechange", check);
    // Safety timeout so we don't hang forever on flaky networks.
    setTimeout(resolve, 2000);
  });
}

function toggleMute() {
  if (!localStream) return;
  muted = !muted;
  localStream.getAudioTracks().forEach((t) => (t.enabled = !muted));
  muteBtn.textContent = muted ? "Unmute mic" : "Mute mic";
}

function teardown() {
  if (pc) {
    pc.close();
    pc = null;
  }
  if (localStream) {
    localStream.getTracks().forEach((t) => t.stop());
    localStream = null;
  }
  eventsChannel = null;
  connectBtn.disabled = false;
  disconnectBtn.disabled = true;
  muteBtn.disabled = true;
  muteBtn.textContent = "Mute mic";
  muted = false;
  if (statusEl.className.includes("connected") || statusEl.className.includes("connecting")) {
    setStatus("idle", "idle");
  }
}

connectBtn.addEventListener("click", connect);
disconnectBtn.addEventListener("click", () => {
  log("disconnecting");
  teardown();
  setStatus("idle", "idle");
});
muteBtn.addEventListener("click", toggleMute);
