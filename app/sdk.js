// LabCanvas widget SDK — inlined into every sandboxed widget frame.
// The frame has an opaque origin and no network access; everything goes via postMessage
// to the dashboard, which enforces this widget's granted permissions.
(() => {
  "use strict";
  const parentWin = window.parent;
  const pending = new Map();
  const propListeners = new Set();
  let seq = 0, initResolve, state = { props: {}, secrets: [], theme: {}, id: null };
  const ready = new Promise((r) => (initResolve = r));

  const send = (msg) => parentWin.postMessage({ hosted: 1, ...msg }, "*");
  const call = (type, payload) =>
    new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      send({ id, type, payload });
    });

  const applyTheme = (theme) => {
    const root = document.documentElement.style;
    for (const [k, v] of Object.entries(theme || {})) root.setProperty(k, v);
    if (theme && theme["--scheme"]) root.colorScheme = theme["--scheme"];
  };

  // Natural height of the content: let height:100% layouts collapse for one synchronous measurement.
  const contentHeight = () => {
    const undo = [];
    const set = (el, prop, value) => {
      undo.push([el, prop, el.style.getPropertyValue(prop), el.style.getPropertyPriority(prop)]);
      el.style.setProperty(prop, value, "important");
    };
    set(document.documentElement, "height", "auto");
    set(document.body, "height", "auto");
    set(document.body, "min-height", "0");
    for (const t of document.querySelectorAll("textarea")) {
      set(t, "flex", "none");
      set(t, "height", "0");
      set(t, "height", t.scrollHeight + "px");
    }
    const height = Math.ceil(document.body.getBoundingClientRect().height);
    for (const [el, prop, value, priority] of undo.reverse()) el.style.setProperty(prop, value, priority);
    return height;
  };

  addEventListener("message", (e) => {
    if (e.source !== parentWin) return;
    const m = e.data;
    if (!m || m.hosted !== 1) return;
    if (m.type === "reply") {
      const p = pending.get(m.id);
      if (!p) return;
      pending.delete(m.id);
      m.ok ? p.resolve(m.result) : p.reject(new Error(m.error || "request failed"));
    } else if (m.type === "fit") {
      send({ type: "size", payload: { height: contentHeight() } });
    } else if (m.type === "init" || m.type === "update") {
      state = { ...state, ...m.payload };
      applyTheme(state.theme);
      if (m.type === "init") initResolve(api);
      else propListeners.forEach((fn) => { try { fn(state.props); } catch (err) { report(err); } });
    }
  });

  const b64ToBytes = (b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));

  function wrapResponse(r) {
    const ctype = (r.headers["content-type"] || "").split(";")[0].trim();
    return {
      status: r.status,
      ok: r.status >= 200 && r.status < 300,
      headers: r.headers,
      text: async () => (r.body != null ? r.body : new TextDecoder().decode(b64ToBytes(r.bodyBase64 || ""))),
      json: async () => JSON.parse(r.body != null ? r.body : new TextDecoder().decode(b64ToBytes(r.bodyBase64 || ""))),
      dataUrl: async () =>
        r.bodyBase64 != null
          ? `data:${ctype};base64,${r.bodyBase64}`
          : `data:${ctype || "text/plain"};charset=utf-8,${encodeURIComponent(r.body)}`,
    };
  }

  const api = {
    ready,
    get id() { return state.id; },
    get props() { return state.props; },
    /** Names of granted secrets that are currently set. Values are never exposed. */
    hasSecret: (name) => state.secrets.includes(name),
    /** Use "{{secret.NAME}}" in url/headers/body; the server fills it in. */
    fetch: async (url, opts = {}) => {
      let { method = "GET", headers = {}, body } = opts;
      if (body != null && typeof body === "object") {
        body = JSON.stringify(body);
        if (!Object.keys(headers).some((h) => h.toLowerCase() === "content-type"))
          headers = { ...headers, "Content-Type": "application/json" };
      }
      return wrapResponse(await call("fetch", { url: String(url), method, headers, body }));
    },
    storage: {
      get: (key) => call("storage.get", { key }),
      set: (key, value) => call("storage.set", { key, value }),
      remove: (key) => call("storage.remove", { key }),
    },
    setProps: (props) => call("props.set", { props }),
    /** Open an http(s) link in a new tab. Only works from a user click (e.g. inside a click handler). */
    openUrl: (url) => call("open", { url: String(url) }),
    /** Show a web page in place of this widget (needs the "page" capability); null shows the widget again.
        False while the user hasn't approved this exact address: LabCanvas asks, then shows the page itself. */
    page: (url) => call("page", { url: url == null || url === "" ? null : String(url) }),
    onProps: (fn) => { propListeners.add(fn); return () => propListeners.delete(fn); },
    /** Host stats (needs the "system" capability): {cpu, memory, disks, io, temps, info}. */
    system: () => call("system", {}),
    /** Reachability of URLs (needs the "ping" capability): [{url, ok, status, ms}]. */
    ping: (urls) => call("ping", { urls: [].concat(urls).map(String) }),
    /** Containers on this machine (needs "containers"): [{id, name, image, state, status, health, project, ports}]. */
    containers: () => call("containers", {}),
    /** A container's log (needs "logs"): {container, lines: [{time, stream, text}], truncated}. */
    logs: (container, opts = {}) => call("logs", { container: String(container), tail: opts.tail, since: opts.since }),
    /** What a script published (needs "data"): {value, time} or null. With a list of names: {name: {value, time} or null}. */
    data: async (names) => {
      const list = [].concat(names).map(String);
      const r = await call("data", { names: list });
      return Array.isArray(names) ? r : r[list[0]];
    },
    /** Run fn now and every `ms`, but not while the page is hidden. Returns a function that stops it. */
    every: (ms, fn) => {
      let busy = false;
      const tick = async () => {
        if (document.hidden || busy) return;
        busy = true;
        try { await fn(); } catch (err) { report(err); } finally { busy = false; }
      };
      const timer = setInterval(tick, Math.max(1000, ms));
      document.addEventListener("visibilitychange", tick);
      tick();
      return () => { clearInterval(timer); document.removeEventListener("visibilitychange", tick); };
    },
    /** Inline SVG sparkline for a list of numbers. Colors default to the theme accent. */
    sparkline: (values, opts = {}) => {
      const v = (values || []).map(Number).filter((x) => isFinite(x));
      const w = opts.width || 120, h = opts.height || 32, pad = 2;
      if (v.length < 2) return `<svg width="${w}" height="${h}"></svg>`;
      const min = opts.min ?? Math.min(...v), max = opts.max ?? Math.max(...v), span = max - min || 1;
      const pts = v.map((y, i) => [pad + (i * (w - 2 * pad)) / (v.length - 1), h - pad - ((y - min) / span) * (h - 2 * pad)]);
      const line = pts.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join("");
      const color = opts.color || "var(--accent)";
      const fill = opts.fill === false ? "" :
        `<path d="${line}L${pts[pts.length - 1][0].toFixed(1)},${h}L${pts[0][0].toFixed(1)},${h}Z" fill="${color}" opacity="${opts.fillOpacity ?? 0.15}"/>`;
      return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" style="display:block;max-width:100%">` +
        `${fill}<path d="${line}" fill="none" stroke="${color}" stroke-width="${opts.strokeWidth || 1.5}" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
    },
    /** 1536 -> "1.5 KB" */
    formatBytes: (n, digits = 1) => {
      if (n == null || !isFinite(n)) return "–";
      const u = ["B", "KB", "MB", "GB", "TB", "PB"];
      let i = 0; n = Number(n);
      while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
      return `${n.toFixed(i ? digits : 0)} ${u[i]}`;
    },
  };

  // Browser extensions (MetaMask, password managers, ...) inject scripts into every frame and
  // their failures inside the sandbox ("Failed to connect to MetaMask") are not the widget's.
  const EXTENSION = /(chrome|moz|safari-web|ms-browser)-extension:\/\/|^webkit-masked-url:/;
  const EXTENSION_MSG = /metamask|ethereum provider|inpage\.js|contentscript/i;
  const fromExtension = (err, filename) =>
    EXTENSION.test(filename || "") || EXTENSION.test((err && err.stack) || "") ||
    EXTENSION_MSG.test((err && err.message) || String(err || ""));

  function report(err) {
    const msg = err && err.message ? err.message : String(err);
    send({ type: "error", payload: { message: msg.slice(0, 500) } });
  }
  addEventListener("error", (e) => {
    if (!fromExtension(e.error, e.filename)) report(e.error || e.message);
  });
  addEventListener("unhandledrejection", (e) => {
    if (!fromExtension(e.reason)) report(e.reason);
  });

  window.hosted = api;
  send({ type: "hello" });
})();
