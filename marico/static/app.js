"use strict";

const el = (id) => document.getElementById(id);
const currency = new Intl.NumberFormat("en-IN", {style: "currency", currency: "INR", maximumFractionDigits: 2});
const languages = new Intl.DisplayNames(["en"], {type: "language"});
const state = {retailers: [], call: null, busy: false, audio: null, recorder: null, timer: null};
const statusNames = {
  VERIFYING: "Checking retailer identity", DISCOVERY: "Discussing stock", CART: "Building the order",
  REVIEW: "Waiting for explicit confirmation", CALLBACK_REVIEW: "Confirming callback time", CLOSED: "Call ended",
};
const outcomeNames = {
  confirmed_order: "Order confirmed", callback_scheduled: "Callback scheduled", declined: "Order declined",
  complaint_logged: "Complaint recorded", human_handoff: "Sales handoff recorded", opted_out: "Opt-out recorded",
  wrong_party: "Wrong retailer", abandoned: "Call ended", no_answer: "No answer", no_order: "No order",
};

async function api(path, body) {
  const options = body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {};
  const response = await fetch(path, options);
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    throw Object.assign(new Error(result.message || "The request failed."), result);
  }
  return response.json();
}

function node(tag, content, className) {
  const result = document.createElement(tag);
  if (content) result.textContent = content;
  if (className) result.className = className;
  return result;
}

function showError(error) {
  el("error").hidden = !error;
  el("error").textContent = error ? error.message || String(error) : "";
}

function active() {
  return state.call && state.call.state !== "CLOSED";
}

function renderControls() {
  const voice = state.call?.channel === "voice";
  const recording = state.recorder?.state === "recording";
  const item = state.retailers.find((outlet) => outlet.id === el("retailer").value);
  const language = state.call?.state !== "CLOSED" && state.call ? state.call.language : item?.language;
  if (state.voice) {
    el("provider").textContent = state.speechRecognition === "sarvam"
      ? (language ? languages.of(language) : "Voice") + " voice · Sarvam"
      : language === "kn" ? "Kannada voice · Chirp" : "OpenRouter configured";
  }
  el("start").disabled = state.busy || active() || !item || item.blocked === "do_not_call";
  el("retailer").disabled = state.busy || active();
  el("clock").disabled = state.busy || active();
  el("channel").disabled = state.busy || active() || !state.voice;
  el("end").disabled = !active() || state.busy || recording;
  el("turn-form").hidden = Boolean(voice);
  el("utterance").disabled = !active() || state.busy || Boolean(voice);
  el("send").disabled = el("utterance").disabled;
  el("voice-controls").hidden = !voice;
  el("record").disabled = !active() || state.busy || Boolean(state.audio);
  el("record").textContent = recording ? "Stop and send" : "Start recording";
  el("record").classList.toggle("recording", recording);
  el("replay").disabled = !state.call || state.busy || Boolean(state.audio) || recording;
}

function renderCall(call) {
  state.call = call;
  const transcript = el("transcript");
  transcript.replaceChildren();
  for (const turn of call.turns) {
    if (turn.transcript) {
      const retailer = node("div", "", "bubble retailer");
      retailer.append(node("span", "Retailer"), document.createTextNode(turn.transcript));
      transcript.append(retailer);
    }
    const agent = node("div", "", "bubble");
    agent.append(node("span", "Marico AI"), document.createTextNode(turn.reply.text));
    transcript.append(agent);
  }
  transcript.scrollTop = transcript.scrollHeight;
  const callLabel = outcomeNames[call.outcome] || statusNames[call.state];
  const language = languages.of(call.language);
  el("call-state").textContent = callLabel + " · " + language;
  el("lines").replaceChildren();
  for (const line of call.cart) {
    const row = node("div", "", "line");
    const item = node("div");
    item.append(node("strong", line.product), node(
      "p", line.pack_size + " · " + line.quantity + " × " + currency.format(line.unit_billing_price_paise / 100),
      "secondary",
    ));
    row.append(item, node("strong", currency.format(line.line_total_paise / 100)));
    el("lines").append(row);
  }
  if (!call.cart.length) el("lines").append(node("p", "Products appear here as the retailer requests them.", "secondary"));
  const sum = call.cart.reduce((total, line) => total + line.line_total_paise, 0);
  el("total").textContent = currency.format(sum / 100);
  el("cart-count").textContent = call.cart.length + (call.cart.length === 1 ? " item" : " items");
  el("order-state").textContent = call.order_id ? "Confirmed and saved" : call.review ? "Read-back ready" :
    call.state === "CLOSED" ? "No order placed" : call.cart.length ? "Draft order" : "Waiting for products";
  el("download").hidden = !call.order_id;
  el("download").href = call.order_id ? "/api/orders/" + call.order_id + "?download=1" : "#";
  if (active()) sessionStorage.setItem("marico-call", call.id);
  else sessionStorage.removeItem("marico-call");
  renderControls();
}

function retailerChanged() {
  const item = state.retailers.find((outlet) => outlet.id === el("retailer").value);
  if (!item) return;
  el("clock").value = item.suggested_at.slice(0, 16);
  el("outlet-detail").textContent = [item.city, languages.of(item.language), item.window + " IST",
    "Distributor " + item.distributor, item.blocked === "do_not_call" ? "Do not call" : null].filter(Boolean).join(" · ");
  renderControls();
}

async function playReply() {
  if (!state.call || state.call.channel !== "voice" || state.audio) return;
  const {id, reply, review} = state.call;
  const started = performance.now();
  const audio = new Audio();
  state.audio = audio;
  renderControls();
  el("voice-state").textContent = "Preparing spoken reply…";
  let url;
  try {
    const response = await fetch("/api/calls/" + id + "/speech/" + reply.id);
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.message || "Speech playback is unavailable.");
    }
    url = URL.createObjectURL(await response.blob());
    const done = new Promise((resolve, reject) => {
      audio.addEventListener("ended", resolve, {once: true});
      audio.addEventListener("error", () => reject(new Error("Could not play the reply.")), {once: true});
      audio.addEventListener("playing", () => {
        el("voice-state").textContent = "Agent speaking · " + ((performance.now() - started) / 1000).toFixed(1) + " s to playback";
      }, {once: true});
    });
    audio.src = url;
    await Promise.all([audio.play(), done]);
    if (review && state.call?.review?.id === review.id && !review.presented) {
      renderCall(await api("/api/calls/" + id + "/playback", {reply_id: reply.id, review_id: review.id}));
    }
    el("voice-state").textContent = active() ? "Ready to record" : "Call ended";
  } catch (error) {
    el("voice-state").textContent = "Use Replay reply to try again.";
    showError(error);
  } finally {
    audio.pause();
    if (url) URL.revokeObjectURL(url);
    state.audio = null;
    renderControls();
  }
}

async function run(task, {speak = false} = {}) {
  if (state.busy) return;
  showError(null);
  state.busy = true;
  renderControls();
  try {
    await task();
    if (speak) await playReply();
  } catch (error) {
    showError(error);
  } finally {
    state.busy = false;
    renderControls();
  }
}

async function sendTurn(payload) {
  const call = state.call;
  if (!active()) return;
  const path = "/api/calls/" + call.id + "/turns";
  const request = {
    turn_id: crypto.randomUUID(), expected_version: call.version,
    active_review_id: call.review?.id ?? null, ...payload,
  };
  try {
    renderCall(await api(path, request));
  } catch (error) {
    // A committed turn may survive a dropped HTTP response.
    const current = await api("/api/calls/" + call.id).catch(() => null);
    if (current && current.version !== call.version) renderCall(current);
    throw error;
  }
  if (state.call.followup_id) await refreshFollowups();
}

function recordingConfig() {
  const types = [["audio/webm;codecs=opus", "webm"], ["audio/ogg;codecs=opus", "ogg"], ["audio/mp4", "mp4"]];
  return types.find(([type]) => MediaRecorder.isTypeSupported(type));
}

async function encodeWav(recording) {
  // Resample decoded browser recordings to linear PCM WAV at
  // mono 16 kHz to keep a 20-second turn within the upload limit.
  const sampleRate = 16000;
  const decoder = new OfflineAudioContext(1, 1, sampleRate);
  const samples = await decoder.decodeAudioData(await recording.arrayBuffer());
  const render = new OfflineAudioContext(1, Math.max(1, Math.ceil(samples.duration * sampleRate)), sampleRate);
  const source = render.createBufferSource();
  source.buffer = samples;
  source.connect(render.destination);
  source.start();
  const pcm = (await render.startRendering()).getChannelData(0);
  const wav = new DataView(new ArrayBuffer(44 + 2 * pcm.length));
  function tag(offset, label) {
    for (let i = 0; i < label.length; i++) wav.setUint8(offset + i, label.charCodeAt(i));
  }
  tag(0, "RIFF");
  wav.setUint32(4, wav.byteLength - 8, true);
  tag(8, "WAVE");
  tag(12, "fmt ");
  wav.setUint32(16, 16, true);
  wav.setUint16(20, 1, true);
  wav.setUint16(22, 1, true);
  wav.setUint32(24, sampleRate, true);
  wav.setUint32(28, sampleRate * 2, true);
  wav.setUint16(32, 2, true);
  wav.setUint16(34, 16, true);
  tag(36, "data");
  wav.setUint32(40, pcm.length * 2, true);
  for (let i = 0; i < pcm.length; i++) {
    const value = Math.max(-1, Math.min(1, pcm[i]));
    wav.setInt16(44 + i * 2, value < 0 ? value * 32768 : value * 32767, true);
  }
  return new Uint8Array(wav.buffer);
}

async function record() {
  if (state.recorder?.state === "recording") {
    state.recorder.stop();
    el("record").disabled = true;
    return;
  }
  showError(null);
  if (!navigator.mediaDevices || !window.MediaRecorder) {
    showError("Microphone recording needs a compatible browser on localhost.");
    return;
  }
  const choice = recordingConfig();
  if (!choice) {
    showError("This browser has no supported audio recording format.");
    return;
  }
  let stream;
  try {
    el("record").disabled = true;
    stream = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true}});
    const recorder = new MediaRecorder(stream, {mimeType: choice[0], audioBitsPerSecond: 32000});
    const chunks = [];
    state.recorder = recorder;
    recorder.addEventListener("dataavailable", (event) => { if (event.data.size) chunks.push(event.data); });
    recorder.addEventListener("stop", () => {
      stream.getTracks().forEach((track) => track.stop());
      clearTimeout(state.timer);
      state.recorder = null;
      el("voice-state").textContent = "Processing recording…";
      run(async () => {
        const recording = new Blob(chunks, {type: recorder.mimeType});
        const useWav = state.speechRecognition === "sarvam" || state.call?.language === "kn";
        const buffer = useWav ? await encodeWav(recording) : new Uint8Array(await recording.arrayBuffer());
        let encoded = "";
        for (let i = 0; i < buffer.length; i += 8192) encoded += String.fromCharCode(...buffer.subarray(i, i + 8192));
        await sendTurn({audio: btoa(encoded), format: useWav ? "wav" : choice[1]});
      }, {speak: true});
    }, {once: true});
    recorder.start();
    state.timer = setTimeout(() => { if (recorder.state === "recording") recorder.stop(); }, 20000);
    el("voice-state").textContent = "Recording · stop when the retailer finishes";
  } catch (error) {
    stream?.getTracks().forEach((track) => track.stop());
    state.recorder = null;
    showError(error);
  } finally {
    renderControls();
  }
}

async function refreshFollowups() {
  const followups = await api("/api/followups");
  const container = el("followups");
  container.replaceChildren();
  for (const item of followups.slice(0, 8)) {
    const row = node("div", "", "followup");
    row.append(node("strong", item.kind.replaceAll("_", " ") + " · " + item.retailer));
    const detail = item.due ? item.due.slice(0, 16).replace("T", " ") + " IST" : item.reason;
    row.append(node("p", item.status + " · " + detail, "secondary"));
    container.append(row);
  }
  if (!followups.length) container.append(node("p", "No follow-ups recorded.", "secondary"));
}

el("retailer").addEventListener("change", retailerChanged);
el("start").addEventListener("click", () => run(async () => {
  const clock = el("clock").value;
  if (!clock) throw new Error("Choose a simulated date and time.");
  const payload = {
    request_id: crypto.randomUUID(), retailer_id: el("retailer").value,
    effective_at: clock + (clock.length === 16 ? ":00" : "") + "+05:30",
    channel: el("channel").value, mode: "manual",
  };
  try {
    renderCall(await api("/api/calls", payload));
  } catch (error) {
    if (error.call_id) renderCall(await api("/api/calls/" + error.call_id));
    else throw error;
  }
}, {speak: true}));
el("end").addEventListener("click", () => run(async () => renderCall(await api("/api/calls/" + state.call.id + "/end", {}))));
el("replay").addEventListener("click", () => run(() => playReply()));
el("record").addEventListener("click", record);
el("refresh").addEventListener("click", () => run(refreshFollowups));
el("turn-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = el("utterance");
  const utterance = input.value.trim();
  if (!utterance) return;
  run(async () => { await sendTurn({utterance}); input.value = ""; }).then(() => input.focus());
});

async function init() {
  try {
    const [health, outlets, scenarios] = await Promise.all([api("/api/health"), api("/api/retailers"), api("/api/scenarios")]);
    state.voice = health.voice_configured;
    state.speechRecognition = health.speech_recognition;
    el("provider").textContent = state.voice ? "OpenRouter configured" : "Local typed mode";
    el("channel").value = state.voice ? "voice" : "text";
    state.retailers = outlets;
    for (const item of outlets) {
      const option = node("option", item.id + " · " + item.name);
      option.value = item.id;
      el("retailer").append(option);
    }
    el("retailer").value = "R002";
    retailerChanged();
    for (const scenario of scenarios) {
      const row = node("div", "", "scenario");
      row.append(node("strong", scenario.id + " · " + scenario.name), node("p", scenario.setup), node("p", scenario.criteria));
      el("scenarios").append(row);
    }
    const existing = sessionStorage.getItem("marico-call");
    if (existing) {
      try {
        const call = await api("/api/calls/" + existing);
        el("retailer").value = call.retailer_id;
        retailerChanged();
        el("clock").value = call.business_time.slice(0, 16);
        el("channel").value = call.channel;
        renderCall(call);
      } catch {
        sessionStorage.removeItem("marico-call");
      }
    }
    await refreshFollowups();
  } catch (error) {
    showError(error);
  }
}
init();
