/* Live subtitles: mic -> Deepgram (source language) -> Claude (English).
 *
 * Chunking is the whole trick. MediaRecorder's timeslice mode emits fragments
 * where only the first carries container headers, so those slices are not
 * independently decodable and Deepgram rejects them. Instead we spin up a
 * FRESH recorder on a fixed interval — each one produces a complete, valid
 * webm/mp4 clip.
 *
 * Those recorders deliberately OVERLAP (each lives CHUNK + OVERLAP ms, a new
 * one starts every CHUNK ms), because the gap between stop() and start() on a
 * single recorder swallows syllables at the seam, and a lost syllable is a
 * lost line. The duplicated audio is not deduped here: the translator gets the
 * previous lines as context and is told to translate only what is new, which
 * handles overlap far better than string-matching ASR output that never
 * repeats a phrase the same way twice.
 *
 * Transcription runs in parallel across chunks (it is order-independent);
 * translation is serialized through a promise chain so lines land in the order
 * they were spoken and each call sees the real previous line as context.
 */
(function () {
  "use strict";

  var CHUNK_MS = 4000;    // new recorder every 4s
  var OVERLAP_MS = 700;   // ...each living 4.7s, so seams are always covered
  var KEEP_LINES = 3;     // lines kept on screen
  var CONTEXT_LINES = 2;  // previous lines handed to the translator

  var goBtn = document.getElementById("go");
  var origBtn = document.getElementById("orig");
  var langSel = document.getElementById("lang");
  var linesEl = document.getElementById("lines");
  var hintEl = document.getElementById("hint");
  var stateEl = document.getElementById("state");
  var lagEl = document.getElementById("lag");
  var dotEl = document.getElementById("dot");

  var running = false;
  var stream = null;
  var timer = null;
  var wakeLock = null;
  var chain = Promise.resolve();
  var pending = 0;
  var recent = [];        // [{src, en}] newest last, for translator context

  function setState(text, cls) {
    stateEl.textContent = text;
    dotEl.className = "dot" + (cls ? " " + cls : "");
  }

  function pickMime() {
    var options = [
      "audio/webm;codecs=opus",  // Chrome, Firefox, Edge
      "audio/webm",
      "audio/mp4",               // Safari (iOS + macOS)
      "audio/ogg;codecs=opus",
    ];
    if (typeof MediaRecorder === "undefined" ||
        !MediaRecorder.isTypeSupported) {
      return "";
    }
    for (var i = 0; i < options.length; i++) {
      if (MediaRecorder.isTypeSupported(options[i])) return options[i];
    }
    return "";
  }

  function render() {
    linesEl.textContent = "";
    var slice = recent.slice(-KEEP_LINES);
    for (var i = 0; i < slice.length; i++) {
      var item = slice[i];
      var wrap = document.createElement("div");
      wrap.className = "line" + (i < slice.length - 1 ? " past" : "");

      var src = document.createElement("div");
      src.className = "it";
      src.textContent = item.src;
      wrap.appendChild(src);

      var en = document.createElement("div");
      en.className = "en";
      en.textContent = item.en;
      wrap.appendChild(en);

      linesEl.appendChild(wrap);
    }
  }

  function contextText() {
    return recent.slice(-CONTEXT_LINES).map(function (l) {
      return l.src + "  =>  " + l.en;
    }).join("\n");
  }

  async function transcribe(blob, mime, language) {
    var form = new FormData();
    form.append("audio", blob, "clip");
    form.append("mime", mime || blob.type || "application/octet-stream");
    form.append("language", language);
    var resp = await fetch("/api/transcribe", {
      method: "POST",
      body: form,
      credentials: "same-origin",
    });
    if (!resp.ok) {
      var err = await resp.json().catch(function () { return {}; });
      throw new Error(err.error || "transcribe_" + resp.status);
    }
    var data = await resp.json();
    return (data.text || "").trim();
  }

  async function translate(text, language) {
    var resp = await fetch("/api/translate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        text: text,
        source_lang: language,
        target_lang: "en",
        context: contextText(),
      }),
    });
    if (!resp.ok) {
      var err = await resp.json().catch(function () { return {}; });
      throw new Error(err.error || "translate_" + resp.status);
    }
    var data = await resp.json();
    return (data.text || "").trim();
  }

  function handleChunk(blob, mime, language) {
    if (!blob || blob.size < 2000) return;   // effectively silence/noise
    var started = Date.now();
    pending++;
    setState("Listening", "work");

    // STT in parallel; translation serialized so lines stay in spoken order.
    var sttPromise = transcribe(blob, mime, language);

    chain = chain.then(async function () {
      var src = await sttPromise;
      if (!src) return;
      var en = await translate(src, language);
      if (!en) return;              // silence, or fully covered by the overlap
      recent.push({ src: src, en: en });
      if (recent.length > 40) recent.shift();
      hintEl.classList.add("gone");
      render();
      lagEl.textContent = ((Date.now() - started) / 1000).toFixed(1) + "s behind";
    }).catch(function (e) {
      setState(String(e.message || e), "err");
    }).then(function () {
      pending--;
      if (running && dotEl.className.indexOf("err") === -1) {
        setState(pending > 0 ? "Listening" : "Listening", "live");
      }
    });
  }

  async function start() {
    var mime = pickMime();
    if (!mime && typeof MediaRecorder === "undefined") {
      setState("This browser cannot record audio", "err");
      return;
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          // Defaults are tuned for a person talking into a headset and would
          // gate/duck film audio as if it were background noise. Off.
          echoCancellation: false,
          noiseSuppression: false,
          autoGainControl: false,
        },
      });
    } catch (e) {
      setState("Mic permission denied", "err");
      return;
    }

    // Keep the screen awake — this page's whole job is to be looked at.
    try {
      if (navigator.wakeLock) wakeLock = await navigator.wakeLock.request("screen");
    } catch (e) { /* not fatal */ }

    running = true;
    goBtn.textContent = "Stop";
    goBtn.classList.add("live");
    setState("Listening", "live");

    var language = langSel.value;
    langSel.disabled = true;

    var spawn = function () {
      if (!running) return;
      var rec;
      try {
        rec = mime ? new MediaRecorder(stream, { mimeType: mime })
                   : new MediaRecorder(stream);
      } catch (e) {
        setState("Recorder failed to start", "err");
        return;
      }
      var parts = [];
      rec.ondataavailable = function (e) {
        if (e.data && e.data.size) parts.push(e.data);
      };
      rec.onstop = function () {
        handleChunk(new Blob(parts, { type: mime || "audio/webm" }), mime, language);
      };
      rec.start();
      setTimeout(function () {
        if (rec.state !== "inactive") rec.stop();
      }, CHUNK_MS + OVERLAP_MS);
    };

    spawn();
    timer = setInterval(spawn, CHUNK_MS);
  }

  function stop() {
    running = false;
    if (timer) { clearInterval(timer); timer = null; }
    if (stream) {
      stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null;
    }
    if (wakeLock) { wakeLock.release().catch(function () {}); wakeLock = null; }
    langSel.disabled = false;
    goBtn.textContent = "Start listening";
    goBtn.classList.remove("live");
    setState("Stopped");
    lagEl.textContent = "";
  }

  goBtn.addEventListener("click", function () {
    if (running) stop(); else start();
  });

  origBtn.addEventListener("click", function () {
    var on = document.body.classList.toggle("show-orig");
    origBtn.setAttribute("aria-pressed", on ? "true" : "false");
    origBtn.textContent = on ? "Hide original" : "Show original";
  });

  // Losing the screen (tab switch, lock) drops the wake lock; take it back.
  document.addEventListener("visibilitychange", async function () {
    if (running && !wakeLock && document.visibilityState === "visible") {
      try {
        if (navigator.wakeLock) wakeLock = await navigator.wakeLock.request("screen");
      } catch (e) { /* not fatal */ }
    }
  });

  window.addEventListener("pagehide", stop);
})();
