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
let videoStarted = false;
let motorSignature = "";
let lastEventAt = 0;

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

function startVideo() {
  if (videoStarted || !config.rtsp) return;
  videoStarted = true;
  dom.videoFeed.src = `/stream.mjpg?v=${Date.now()}`;
  dom.videoFeed.addEventListener("load", () => dom.videoStage.classList.add("has-feed"));
  dom.videoFeed.addEventListener("error", () => dom.videoStage.classList.remove("has-feed"));
}

function render(data) {
  lastEventAt = Date.now();
  const attitude = data.attitude || {};
  const link = data.link || { status: "starting", note: "" };
  const video = data.video || { status: "off", note: "" };

  setStatus(dom.mavStatus, link.status, link.note);
  setStatus(dom.videoStatus, video.status, video.note);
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

  dom.videoMessage.textContent = video.note || "Menunggu video RTSP";
  dom.videoAge.textContent = video.frame_age == null
    ? (video.note || "WAITING FOR FEED").toUpperCase()
    : `FRAME AGE · ${Number(video.frame_age).toFixed(1)}S`;
  if (video.status === "live") dom.videoStage.classList.add("has-feed");
  if (["error", "off"].includes(video.status)) dom.videoStage.classList.remove("has-feed");
  startVideo();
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
  try {
    const response = await fetch("/api/config", { cache: "no-store" });
    config = await response.json();
    dom.mavEndpoint.textContent = `${config.simulated ? "SIM" : "UDP"} · ${config.mavlink}`;
    dom.rtspSource.textContent = config.rtsp || "NO SOURCE";
    if (config.rtsp) {
      dom.videoMessage.textContent = "Menghubungkan ke RTSP…";
      startVideo();
    }
  } catch (error) {
    console.error("Could not load config", error);
  }
  connectEvents();
}

setInterval(() => {
  dom.clock.textContent = new Intl.DateTimeFormat("id-ID", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }).format(new Date());
}, 250);

init();
