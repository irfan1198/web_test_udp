const dom = {
  clock: document.querySelector("#clock"),
  mavStatus: document.querySelector("#mav-status"),
  videoStatus: document.querySelector("#video-status"),
  mavEndpoint: document.querySelector("#mav-endpoint"),
  rtspSource: document.querySelector("#rtsp-source"),
  uptime: document.querySelector("#uptime"),
  horizonWorld: document.querySelector("#horizon-world"),
  roll: document.querySelector("#roll-value"),
  pitch: document.querySelector("#pitch-value"),
  yaw: document.querySelector("#yaw-value"),
  rollRate: document.querySelector("#roll-rate"),
  pitchRate: document.querySelector("#pitch-rate"),
  yawRate: document.querySelector("#yaw-rate"),
  attitudeAge: document.querySelector("#attitude-age"),
  motorSource: document.querySelector("#motor-source"),
  motorsGrid: document.querySelector("#motors-grid"),
  videoStage: document.querySelector("#video-stage"),
  videoFeed: document.querySelector("#video-feed"),
  videoMessage: document.querySelector("#video-message"),
  videoAge: document.querySelector("#video-age"),
};

let config = {};
let motorSignature = "";
let lastEventAt = 0;
let videoPeer = null;
let videoSessionUrl = null;
let videoRetryTimer = null;
let videoRetryCount = 0;
let videoGeneration = 0;

const statusLabels = {
  live: "LIVE",
  simulated: "SIM",
  listening: "LISTENING",
  connecting: "CONNECTING",
  starting: "STARTING",
  stale: "STALE",
  error: "ERROR",
  stopped: "STOPPED",
  off: "OFFLINE",
};

function setStatus(element, status, title) {
  element.dataset.status = status;
  element.title = title || status;
  element.querySelector("strong").textContent = statusLabels[status] || status.toUpperCase();
}

function formatAngle(value) {
  const numeric = Number(value || 0);
  return `${numeric >= 0 ? "+" : ""}${numeric.toFixed(1)}°`;
}

function formatYaw(value) {
  return `${Number(value || 0).toFixed(1)}°`;
}

function formatRate(value) {
  return `${Number(value || 0).toFixed(1)}°/s`;
}

function formatAge(timestamp) {
  if (!timestamp) return "NO DATA";
  const age = Math.max(0, Date.now() / 1000 - timestamp);
  if (age < 1) return "LIVE · < 1S";
  return `AGE · ${age.toFixed(1)}S`;
}

function formatDuration(totalSeconds) {
  const seconds = Math.max(0, Math.floor(totalSeconds || 0));
  const h = String(Math.floor(seconds / 3600)).padStart(2, "0");
  const m = String(Math.floor((seconds % 3600) / 60)).padStart(2, "0");
  const s = String(seconds % 60).padStart(2, "0");
  return `${h}:${m}:${s}`;
}

function ensureMotors(motors) {
  const signature = motors.map((motor) => motor.channel).join(",");
  if (signature === motorSignature) return;
  motorSignature = signature;
  dom.motorsGrid.innerHTML = "";
  motors.forEach((motor, index) => {
    const article = document.createElement("article");
    article.className = "motor";
    article.dataset.channel = String(motor.channel);
    article.innerHTML = `
      <div class="motor-header">
        <span class="motor-name">MOTOR ${String(index + 1).padStart(2, "0")}</span>
        <span class="motor-channel">CH ${motor.channel}</span>
      </div>
      <div class="motor-reading"><strong>0</strong><span>µs</span></div>
      <div class="motor-track"><i class="motor-fill"></i></div>
      <div class="motor-scale"><span>1000</span><span>1500</span><span>2000</span></div>`;
    dom.motorsGrid.appendChild(article);
  });
}

function renderMotors(motors) {
  ensureMotors(motors);
  motors.forEach((motor) => {
    const article = dom.motorsGrid.querySelector(`[data-channel="${motor.channel}"]`);
    if (!article) return;
    article.querySelector("strong").textContent = String(motor.value || 0);
    article.querySelector(".motor-fill").style.width = `${motor.percent || 0}%`;
  });
}

function setVideoState(status, note) {
  setStatus(dom.videoStatus, status, note);
  dom.videoMessage.textContent = note || "Menunggu video WebRTC";
  dom.videoAge.textContent = status === "live" ? "WEBRTC · LIVE" : (note || "WAITING FOR FEED").toUpperCase();
  if (status === "live") dom.videoStage.classList.add("has-feed");
  if (["error", "off", "connecting"].includes(status)) dom.videoStage.classList.remove("has-feed");
}

function resolveWhepUrl(video) {
  if (video.whep_url) return new URL(video.whep_url, window.location.href).toString();
  const protocol = window.location.protocol === "https:" ? "https:" : "http:";
  const path = String(video.path || "camera").replace(/^\/+|\/+$/g, "");
  return `${protocol}//${window.location.hostname}:${video.port || 8889}/${path}/whep`;
}

function parseIceServers(header) {
  if (!header) return [];
  return header.split(/,\s*(?=<)/).flatMap((entry) => {
    const match = entry.match(
      /^<(.+?)>;\s*rel="ice-server"(?:;\s*username="(.*?)";\s*credential="(.*?)";\s*credential-type="password")?/i,
    );
    if (!match) return [];
    const server = { urls: [match[1]] };
    if (match[2] !== undefined) {
      server.username = JSON.parse(`"${match[2]}"`);
      server.credential = JSON.parse(`"${match[3]}"`);
      server.credentialType = "password";
    }
    return [server];
  });
}

async function getIceServers(whepUrl) {
  const response = await fetch(whepUrl, { method: "OPTIONS" });
  if (!response.ok) throw new Error(`WHEP OPTIONS ${response.status}`);
  return parseIceServers(response.headers.get("Link"));
}

function waitForIceGathering(peer) {
  if (peer.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    const finish = () => {
      clearTimeout(timeout);
      peer.removeEventListener("icegatheringstatechange", handleState);
      resolve();
    };
    const handleState = () => {
      if (peer.iceGatheringState === "complete") finish();
    };
    const timeout = setTimeout(finish, 5000);
    peer.addEventListener("icegatheringstatechange", handleState);
  });
}

async function closeVideoSession() {
  videoGeneration += 1;
  clearTimeout(videoRetryTimer);
  videoRetryTimer = null;
  const peer = videoPeer;
  const sessionUrl = videoSessionUrl;
  videoPeer = null;
  videoSessionUrl = null;
  if (peer) peer.close();
  dom.videoFeed.srcObject = null;
  if (sessionUrl) {
    try {
      await fetch(sessionUrl, { method: "DELETE", keepalive: true });
    } catch (_) {
      // The server also cleans up abandoned peer connections.
    }
  }
}

function scheduleVideoReconnect(note) {
  if (videoRetryTimer || !config.video?.enabled) return;
  dom.videoStage.classList.remove("has-feed");
  setVideoState("connecting", note);
  const delay = Math.min(8000, 1000 * (2 ** Math.min(videoRetryCount, 3)));
  videoRetryCount += 1;
  videoRetryTimer = setTimeout(() => {
    videoRetryTimer = null;
    connectVideo();
  }, delay);
}

async function connectVideo() {
  if (!config.video?.enabled) {
    setVideoState("off", "RTSP_URL belum diatur");
    return;
  }

  const gateway = config.video.gateway || {};
  if (gateway.status === "error") {
    setVideoState("error", gateway.note || "MediaMTX tidak tersedia");
    return;
  }

  await closeVideoSession();
  const generation = videoGeneration;
  setVideoState("connecting", "Negosiasi WebRTC…");

  try {
    const whepUrl = resolveWhepUrl(config.video);
    const iceServers = await getIceServers(whepUrl);
    if (generation !== videoGeneration) return;

    const peer = new RTCPeerConnection({ iceServers });
    videoPeer = peer;
    peer.addTransceiver("video", { direction: "recvonly" });

    peer.ontrack = (event) => {
      if (generation !== videoGeneration) return;
      dom.videoFeed.srcObject = event.streams[0] || new MediaStream([event.track]);
      dom.videoFeed.play().catch(() => {});
    };
    peer.onconnectionstatechange = () => {
      if (generation !== videoGeneration) return;
      if (peer.connectionState === "connected") {
        videoRetryCount = 0;
        setVideoState("live", "Video WebRTC aktif");
      } else if (["failed", "closed"].includes(peer.connectionState)) {
        scheduleVideoReconnect("Koneksi WebRTC terputus");
      } else if (peer.connectionState === "disconnected") {
        scheduleVideoReconnect("Mencoba menyambungkan kembali…");
      }
    };

    await peer.setLocalDescription(await peer.createOffer());
    await waitForIceGathering(peer);
    if (generation !== videoGeneration) return;

    const response = await fetch(whepUrl, {
      method: "POST",
      headers: {
        "Accept": "application/sdp",
        "Content-Type": "application/sdp",
      },
      body: peer.localDescription.sdp,
    });
    if (!response.ok) throw new Error(`WHEP ${response.status}`);

    const location = response.headers.get("Location");
    videoSessionUrl = location ? new URL(location, whepUrl).toString() : null;
    await peer.setRemoteDescription({ type: "answer", sdp: await response.text() });
  } catch (error) {
    console.error("Could not start WebRTC video", error);
    if (generation === videoGeneration) scheduleVideoReconnect(`WebRTC gagal: ${error.message}`);
  }
}

function render(data) {
  lastEventAt = Date.now();
  const attitude = data.attitude || {};
  const link = data.link || { status: "starting", note: "" };

  setStatus(dom.mavStatus, link.status, link.note);
  dom.roll.textContent = formatAngle(attitude.roll);
  dom.pitch.textContent = formatAngle(attitude.pitch);
  dom.yaw.textContent = formatYaw(attitude.yaw);
  dom.rollRate.textContent = formatRate(attitude.roll_rate);
  dom.pitchRate.textContent = formatRate(attitude.pitch_rate);
  dom.yawRate.textContent = formatRate(attitude.yaw_rate);
  dom.attitudeAge.textContent = formatAge(data.updated?.attitude);
  dom.motorSource.textContent = data.motor_source || "NO DATA";
  dom.uptime.textContent = `UP ${formatDuration(data.uptime)}`;

  const roll = Math.max(-60, Math.min(60, Number(attitude.roll || 0)));
  const pitch = Math.max(-30, Math.min(30, Number(attitude.pitch || 0)));
  dom.horizonWorld.style.transform = `translateY(${pitch * 2.6}px) rotate(${-roll}deg)`;
  renderMotors(data.motors || []);
}

function connectEvents() {
  const events = new EventSource("/events");
  events.onmessage = (event) => {
    try { render(JSON.parse(event.data)); } catch (error) { console.error(error); }
  };
  events.onerror = () => {
    if (Date.now() - lastEventAt > 2000) {
      setStatus(dom.mavStatus, "error", "Koneksi dashboard terputus");
    }
  };
}

async function init() {
  connectEvents();
  try {
    const response = await fetch("/api/config", { cache: "no-store" });
    config = await response.json();
    dom.mavEndpoint.textContent = `${config.simulated ? "SIM" : "UDP"} · ${config.mavlink}`;
    dom.rtspSource.textContent = config.video?.source
      ? `${String(config.video.mode || "passthrough").toUpperCase()} · ${config.video.source}`
      : "NO SOURCE";
    connectVideo();
  } catch (error) {
    console.error("Could not load config", error);
    setVideoState("error", "Konfigurasi dashboard gagal dimuat");
  }
}

setInterval(() => {
  dom.clock.textContent = new Intl.DateTimeFormat("id-ID", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }).format(new Date());
}, 250);

dom.videoFeed.addEventListener("loadeddata", () => setVideoState("live", "Video WebRTC aktif"));
window.addEventListener("beforeunload", () => {
  closeVideoSession();
});

init();
