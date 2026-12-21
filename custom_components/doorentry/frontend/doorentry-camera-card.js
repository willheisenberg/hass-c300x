/*
 * Door station card (BTicino Classe 300X integration).
 *
 *   type: custom:doorentry-camera-card
 *   entity: camera.classe_300x_gate
 *   title: Gate                      # optional, default: the camera name
 *   buttons:                         # optional: buttons pressed from the card
 *     - button.classe_300x_open_lock_21
 *     - entity: button.classe_300x_open_lock_230
 *       name: Whole gate
 *       icon: mdi:gate
 *       confirm: true                # tap twice to press
 *   ring_sound: false                # optional: no doorbell sound in this card
 *
 * Shows the last image without calling the door station. "Live" opens Home Assistant's own camera
 * player inside the card (video, sound and, with the two-way audio labs feature, the talk button),
 * with the buttons right below it. The live view stops when the gateway ends the call (60 s).
 */
const LIVE_LIMIT_MS = 170 * 1000; // safety net: the gateway ends every call after 60 s
const CONFIRM_MS = 3000;
const FOLLOW_MS = 1000; // still image refresh while the video comes in
const RING_EVERY_MS = 3000; // the doorbell sound repeats while it rings
const RING_LIMIT_MS = 60 * 1000;

// one audio context for all cards: browsers only let it play after a tap or click on the page
let audio;
function doorbellAudio() {
  if (!audio && window.AudioContext) {
    audio = new AudioContext();
    const unlock = () => audio.resume();
    for (const type of ["pointerdown", "keydown"]) document.addEventListener(type, unlock, { capture: true });
  }
  return audio;
}

function playDingDong(ctx) {
  const t0 = ctx.currentTime;
  for (const [freq, at] of [[784, 0], [622, 0.45]]) { // G5, D#5
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.value = freq;
    gain.gain.setValueAtTime(0.0001, t0 + at);
    gain.gain.exponentialRampToValueAtTime(0.4, t0 + at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, t0 + at + 1.2);
    osc.connect(gain).connect(ctx.destination);
    osc.start(t0 + at);
    osc.stop(t0 + at + 1.3);
  }
}

const TEXTS = {
  en: { live: "Live", stop: "Stop", confirm: "Tap again", unavailable: "Unavailable",
        ringing: "Ringing", sound: "Tap here to hear the doorbell" },
  de: { live: "Live", stop: "Beenden", confirm: "Nochmal tippen", unavailable: "Nicht verfügbar",
        ringing: "Es klingelt", sound: "Hier tippen, um die Klingel zu hören" },
  fr: { live: "Direct", stop: "Arrêter", confirm: "Appuyer à nouveau", unavailable: "Indisponible",
        ringing: "On sonne", sound: "Toucher ici pour entendre la sonnette" },
};

async function loadCameraPlayer(hass, stateObj) {
  // more-info-camera is loaded on demand by the more-info dialog: let more-info-content import it,
  // with an unavailable copy of the camera so that this hidden loader starts no stream
  if (customElements.get("more-info-camera")) return true;
  if (!customElements.get("more-info-content")) return false;
  const loader = document.createElement("more-info-content");
  loader.style.display = "none";
  loader.hass = hass;
  loader.stateObj = { ...stateObj, state: "unavailable" };
  document.body.appendChild(loader);
  try {
    await Promise.race([
      customElements.whenDefined("more-info-camera"),
      new Promise((resolve) => setTimeout(resolve, 10000)),
    ]);
  } finally {
    loader.remove();
  }
  return Boolean(customElements.get("more-info-camera"));
}

class DoorentryCameraCard extends HTMLElement {
  static getStubConfig(hass) {
    const camera = Object.keys(hass.states).find((id) => id.startsWith("camera."));
    return { entity: camera || "camera.classe_300x", buttons: [] };
  }

  setConfig(config) {
    if (!config || !config.entity || !config.entity.startsWith("camera.")) {
      throw new Error("entity: a camera is required");
    }
    const buttons = (config.buttons || []).map((b) => (typeof b === "string" ? { entity: b } : { ...b }));
    if (buttons.some((b) => !b.entity)) throw new Error("buttons: every button needs an entity");
    this._config = { ...config, buttons };
    this._armed = undefined;
    this._built = false;
    if (this._hass) this._render();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._live) {
      const camera = hass.states[this._config.entity];
      // the gateway ends every call after 60 s, like in the app: stop here rather than call again
      if (camera?.state === "streaming") this._liveSeen = true;
      else if (this._liveSeen) this._stopLive();
    }
    if (this._live) {
      this._live.hass = hass;
      this._live.stateObj = hass.states[this._config.entity];
    }
    this._render();
  }

  getCardSize() {
    return 6;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  disconnectedCallback() {
    this._stopLive(); // leaving the dashboard ends the call to the door station
    this._follow(false);
    this._ring(false);
  }

  get _t() {
    const lang = (this._hass?.locale?.language || this._hass?.language || "en").slice(0, 2);
    return TEXTS[lang] || TEXTS.en;
  }

  _build() {
    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        ha-card { overflow: hidden; }
        .head { display: flex; align-items: center; justify-content: space-between; padding: 12px 16px 8px; }
        .title { font-size: 1.1em; font-weight: 500; }
        .media { position: relative; background: #000; min-height: 120px; }
        .media img { display: block; width: 100%; aspect-ratio: 400 / 288; object-fit: cover; cursor: pointer; }
        .buttons { display: flex; flex-wrap: wrap; gap: 8px; padding: 12px 16px 16px; }
        .btn { flex: 1 1 120px; display: flex; align-items: center; justify-content: center; gap: 8px;
               min-height: 44px; padding: 0 12px; border-radius: 12px; border: none; cursor: pointer;
               font: inherit; color: var(--primary-text-color);
               background: var(--secondary-background-color, rgba(127, 127, 127, 0.15)); }
        .btn.sent { animation: sent 1.2s ease-out; }
        .btn.failed { background: var(--error-color, #db4437); color: #fff; }
        @keyframes sent { 0%, 40% { background: var(--primary-color); color: var(--text-primary-color, #fff); } }
        .btn.armed { background: var(--error-color, #db4437); color: #fff; }
        .btn:disabled { opacity: 0.4; cursor: default; }
        .ring { display: none; padding: 8px 16px; cursor: pointer; font-weight: 500;
                color: #fff; background: var(--error-color, #db4437); }
        .ring.on { display: block; }
        .live { min-height: 36px; border-radius: 18px; padding: 0 16px; border: none; cursor: pointer;
                font: inherit; color: var(--text-primary-color, #fff); background: var(--primary-color); }
      </style>
      <ha-card>
        <div class="head"><span class="title"></span><button class="live"></button></div>
        <div class="ring"></div>
        <div class="media"></div>
        <div class="buttons"></div>
      </ha-card>`;
    root.querySelector(".live").addEventListener("click", () => (this._live ? this._stopLive() : this._startLive()));
    root.querySelector(".ring").addEventListener("click", () => {
      doorbellAudio()?.resume();
      this._render();
    });
    root.querySelector(".media").appendChild(this._image());
    this._built = true;
    this._buttonsKey = undefined;
  }

  _image() {
    // no image yet (nothing called the door station since Home Assistant started): a black frame
    const img = document.createElement("img");
    img.alt = "";
    img.addEventListener("error", () => (img.style.visibility = "hidden"));
    img.addEventListener("load", () => (img.style.visibility = ""));
    img.addEventListener("click", () => this._startLive());
    return img;
  }

  _render() {
    if (!this._config || !this._hass) return;
    if (!this._built) this._build();
    const root = this.shadowRoot;
    const camera = this._hass.states[this._config.entity];
    root.querySelector(".title").textContent =
      this._config.title ?? camera?.attributes.friendly_name ?? this._config.entity;
    root.querySelector(".live").textContent = this._live ? this._t.stop : this._t.live;
    root.querySelector(".live").disabled = !camera || camera.state === "unavailable";
    const img = root.querySelector("img");
    const picture = camera?.attributes.entity_picture;
    // the picture URL only changes every few minutes: load it again when the video starts or stops
    if (img && picture && (img.dataset.src !== picture || this._cameraState !== camera.state)) {
      img.dataset.src = picture;
      img.src = `${picture}&t=${Date.now()}`;
    }
    this._cameraState = camera?.state;
    this._follow(camera?.state === "streaming" && !this._live);
    // answered (from any card or automation): the live view brings the visitor's voice and the microphone
    const answered = Boolean(camera?.attributes.answered);
    if (answered && !this._answered && !this._live) this._startLive();
    this._answered = answered;
    const ringing = Boolean(camera?.attributes.ringing);
    this._ring(ringing && this._config.ring_sound !== false && !this._live);
    const banner = root.querySelector(".ring");
    banner.classList.toggle("on", ringing);
    banner.textContent = ringing && this._ringTimer && audio?.state !== "running"
      ? `${this._t.ringing} – ${this._t.sound}` : this._t.ringing;
    this._renderButtons();
  }

  _ring(on) {
    // the doorbell sound, while this door station rings (at most a minute)
    if (!on || this._ringDone) {
      clearInterval(this._ringTimer);
      this._ringTimer = undefined;
      if (!on) this._ringDone = false;
      return;
    }
    if (this._ringTimer) return;
    const ctx = doorbellAudio();
    if (!ctx) return;
    this._ringSince = Date.now();
    const tick = () => {
      if (Date.now() - this._ringSince > RING_LIMIT_MS) {
        this._ringDone = true; // quiet until the next ring
        return this._ring(true);
      }
      if (ctx.state === "running") playDingDong(ctx);
      else ctx.resume().catch(() => {}); // blocked until a tap on the page: the banner asks for it
    };
    this._ringTimer = setInterval(tick, RING_EVERY_MS);
    tick();
  }

  _follow(on) {
    // while the door station rings (or another view calls it), its video is coming in: show it
    if (!on) {
      clearInterval(this._followTimer);
      this._followTimer = undefined;
      return;
    }
    if (this._followTimer) return;
    this._followTimer = setInterval(() => {
      const img = this.shadowRoot?.querySelector("img");
      if (img?.dataset.src && img.complete) img.src = `${img.dataset.src}&t=${Date.now()}`;
    }, FOLLOW_MS);
  }

  _renderButtons() {
    const box = this.shadowRoot.querySelector(".buttons");
    const key = this._config.buttons.map((b) => b.entity).join(",");
    if (this._buttonsKey !== key) {
      this._buttonsKey = key;
      box.innerHTML = "";
      for (const b of this._config.buttons) {
        const el = document.createElement("button");
        el.className = "btn";
        el.dataset.entity = b.entity;
        el.innerHTML = `<ha-icon></ha-icon><span></span>`;
        el.addEventListener("click", () => this._press(b));
        box.appendChild(el);
      }
      box.style.display = this._config.buttons.length ? "" : "none";
    }
    const address = this._hass.states[this._config.entity]?.attributes.address;
    for (const el of box.children) {
      const b = this._config.buttons.find((x) => x.entity === el.dataset.entity);
      const st = this._hass.states[b.entity];
      const armed = this._armed === b.entity;
      el.disabled = !this._usable(st, address);
      el.classList.toggle("armed", armed);
      el.title = el.disabled ? this._t.unavailable : "";
      el.querySelector("ha-icon").icon = b.icon || st?.attributes.icon || "mdi:gesture-tap-button";
      el.querySelector("span").textContent = armed ? this._t.confirm : b.name || st?.attributes.friendly_name || b.entity;
    }
  }

  _usable(st, address) {
    // Answer / hang up carry the door station that rings or talks: only usable in its own card
    // (anywhere while the bus has not named it yet)
    const station = st?.attributes.station;
    return Boolean(st) && st.state !== "unavailable" && (!station || !address || station === address);
  }

  _press(b) {
    const st = this._hass.states[b.entity];
    if (!this._usable(st, this._hass.states[this._config.entity]?.attributes.address)) return;
    if (b.confirm && this._armed !== b.entity) {
      this._armed = b.entity;
      clearTimeout(this._armTimer);
      this._armTimer = setTimeout(() => {
        this._armed = undefined;
        this._renderButtons();
      }, CONFIRM_MS);
      this._renderButtons();
      return;
    }
    this._armed = undefined;
    clearTimeout(this._armTimer);
    this._renderButtons();
    const el = [...this.shadowRoot.querySelectorAll(".btn")].find((x) => x.dataset.entity === b.entity);
    this._flash(el, "sent"); // the press is seen right away
    const domain = b.entity.split(".")[0];
    const service = domain === "button" ? "press" : domain === "lock" ? "open" : "turn_on";
    this._hass.callService(domain, service, { entity_id: b.entity }).catch((err) => {
      this._flash(el, "failed");
      this.dispatchEvent(new CustomEvent("hass-notification", {
        detail: { message: err?.message || String(err) }, bubbles: true, composed: true,
      }));
    });
  }

  _flash(el, cls) {
    if (!el) return;
    el.classList.remove("sent", "failed");
    void el.offsetWidth; // restart the animation on a quick second press
    el.classList.add(cls);
    clearTimeout(el._flashTimer);
    el._flashTimer = setTimeout(() => el.classList.remove(cls), cls === "failed" ? 3000 : 1200);
  }

  async _startLive() {
    if (this._live || this._starting) return;
    const camera = this._hass.states[this._config.entity];
    if (!camera || camera.state === "unavailable") return;
    this._starting = true;
    try {
      if (!(await loadCameraPlayer(this._hass, camera))) {
        // fallback: Home Assistant's own dialog
        this.dispatchEvent(new CustomEvent("hass-more-info", {
          detail: { entityId: this._config.entity }, bubbles: true, composed: true,
        }));
        return;
      }
      const live = document.createElement("more-info-camera");
      live.hass = this._hass;
      live.stateObj = this._hass.states[this._config.entity];
      const media = this.shadowRoot.querySelector(".media");
      media.replaceChildren(live);
      this._live = live;
      // already streaming when it starts (an answered ring): Home Assistant may send no update in
      // between, and the end of that call would then go unnoticed (seen 2026-12-14)
      this._liveSeen = this._hass.states[this._config.entity]?.state === "streaming";
      this._liveTimer = setTimeout(() => this._stopLive(), LIVE_LIMIT_MS);
    } finally {
      this._starting = false;
      this._render();
    }
  }

  _stopLive() {
    clearTimeout(this._liveTimer);
    if (!this._live) return;
    this._live.remove();
    this._live = undefined;
    this.shadowRoot?.querySelector(".media")?.replaceChildren(this._image());
    this._render();
  }
}

if (!customElements.get("doorentry-camera-card")) {
  customElements.define("doorentry-camera-card", DoorentryCameraCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "doorentry-camera-card",
    name: "Door station",
    description: "BTicino Classe 300X door station: image, live view with sound and talk, and its door buttons.",
  });
}
