import { h, render } from "preact";
import { useState, useEffect, useRef } from "preact/hooks";
import htm from "htm";
import { api, dataQuery, logQuery } from "/api.js";
import { Chat } from "/chat.js";
import { Editor } from "/editor.js";
import { Account, Gate } from "/login.js";
import { Plugins } from "/plugins.js";
import { Tasks, waiting } from "/tasks.js";
import { pageUrl, DefMeta, Modal, Permissions, permissionSummary } from "/ui.js";

const html = htm.bind(h);
const COLS = 12, GAP = 12, ROW = 80, MAX_H = 20;

const COMPACT = 700; // below this grid width, widgets stack in one or two columns (phones, small tablets)

// Phone layout: keep the saved 12-column layout untouched and derive a stacked one from it,
// in reading order (top to bottom, left to right). Wide widgets span the full width.
function stackLayout(widgets, width) {
  const cols = width < 480 ? 1 : 2;
  const colW = (width - GAP * (cols - 1)) / cols;
  const tops = Array(cols).fill(0);
  const pos = {};
  for (const w of [...widgets].sort((a, b) => a.y - b.y || a.x - b.x)) {
    const span = cols === 1 || w.w > 6 ? cols : 1;
    const height = w.h * ROW + (w.h - 1) * GAP;
    let col = 0, top = Infinity;
    for (let c = 0; c + span <= cols; c++) {
      const t = Math.max(...tops.slice(c, c + span));
      if (t < top) { top = t; col = c; }
    }
    pos[w.id] = { left: col * (colW + GAP), top, width: span * colW + (span - 1) * GAP, height };
    for (let c = col; c < col + span; c++) tops[c] = top + height + GAP;
  }
  return { pos, height: Math.max(0, ...tops) };
}

const css = (r) => Object.fromEntries(Object.entries(r).map(([k, v]) => [k, v + "px"])); // Preact 11 won't add px

// Heights and rows snap to quarter rows, so a card can hug its content instead of leaving a blank strip.
const STEP = 0.25;
const snap = (v) => Math.round(v / STEP) * STEP;

const overlaps = (a, b) =>
  a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;

// Close vertical gaps: every widget slides up until it meets the one above it. `active` is the widget
// being dragged ({...w, x, y, w, h} at its new slot) and `from` its rect before the drag; whatever it
// lands on makes room instead of blocking the drop.
function settle(widgets, active, from) {
  const list = active ? widgets.map((w) => (w.id === active.id ? active : w)) : widgets;
  const order = (w) => {
    if (!active || w.id === active.id || !overlaps(w, active)) return w.y;
    const middle = w.y + w.h / 2;
    const resized = from.w !== active.w || from.h !== active.h;
    const above = !resized && (active.y > from.y ? active.y + active.h > middle : active.y >= middle);
    return active.y + (above ? -0.01 : 0.01);
  };
  const tops = Array(COLS).fill(0);
  const y = {};
  for (const w of [...list].sort((a, b) => order(a) - order(b) || a.x - b.x)) {
    const cols = tops.slice(w.x, w.x + w.w);
    y[w.id] = Math.max(0, ...cols);
    tops.fill(y[w.id] + w.h, w.x, w.x + w.w);
  }
  return list.map((w) => (w.y === y[w.id] ? w : { ...w, y: y[w.id] }));
}

// Mirror of store.theme_css(): the server inlines the same rule on first paint.
const themeCss = (vars) =>
  `:root{${Object.entries(vars).map(([k, v]) => `${k}:${v};`).join("")}color-scheme:${vars["--scheme"] || "dark"};}`;

const propsFor = (w, def) => {
  const defaults = Object.fromEntries(Object.entries(def?.props || {}).map(([k, p]) => [k, p.default]));
  return { ...defaults, ...(w.config.props || {}) };
};

// For web pages shown in a widget. They keep their own origin, or logins wouldn't work there; pageUrl()
// refuses ours. Not allowed: replacing the dashboard (top navigation), camera, microphone or location.
const PAGE_SANDBOX = "allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads";
const PAGE_ALLOW = "autoplay; fullscreen; encrypted-media; picture-in-picture; clipboard-write";

function App({ auth }) {
  const [widgets, setWidgetsState] = useState([]);
  const latest = useRef([]); // always-current list, so rapid actions never use stale state
  const setWidgets = (list) => { latest.current = list; setWidgetsState(list); };
  const [defs, setDefs] = useState({});
  const [secretNames, setSecretNames] = useState([]);
  const [modal, setModal] = useState(null); // "picker" | "secrets" | "history" | "tasks" | "plugins" | "account" | null
  const [tasksOff, setTasksOff] = useState(0); // tasks waiting to be reviewed and turned on
  const [editing, setEditing] = useState(null); // widget id with settings open
  const [frameErrors, setFrameErrors] = useState({}); // wid -> message
  const [drag, setDrag] = useState(null);
  const [theme, setTheme] = useState({ vars: {} }); // {id, name, overrides, vars}
  const [themes, setThemes] = useState([]);
  const [chatOpen, setChatOpen] = useState(localStorage.getItem("hosted.chat") === "1" && innerWidth > 760); // a full-screen sheet on phones, so don't reopen it there
  const [nonces, setNonces] = useState({}); // wid -> manual reload counter (part of the frame key)
  const [pages, setPages] = useState({}); // wid -> address of the web page the widget wants to show
  const gridRef = useRef();
  const frames = useRef({}); // wid -> iframe element
  const loads = useRef({}); // frame key -> load count (navigation detection)
  const ctx = useRef({}); // always-current data for the message handler
  ctx.current = { defs, secretNames, theme };
  const [width, setWidth] = useState(1000);

  // Show a new layout and save the widgets whose place differs from `before` (what the server has).
  const saves = useRef(Promise.resolve());
  // `auto`: the page is only closing gaps after another change, so undoing that change covers both.
  const applyLayout = (before, after, auto = false) => {
    setWidgets(after);
    const old = Object.fromEntries(before.map((w) => [w.id, w]));
    const moved = after.filter((w) => ["x", "y", "w", "h"].some((k) => old[w.id]?.[k] !== w[k]));
    if (!moved.length) return;
    const rects = moved.map(({ id, x, y, w, h }) => ({ id, x, y, w, h }));
    // One at a time: with overlapping requests an older layout could be stored last.
    return (saves.current = saves.current.then(() => api("/layout" + (auto ? "?auto=1" : ""), "PUT", rects))
      .catch((e) => alert("Could not save the layout: " + e.message)));
  };

  // A removed widget can come back (undo) with the same frame key, so its load count must start over.
  const forgetFrame = (id) => {
    delete frames.current[id];
    for (const k of Object.keys(loads.current)) if (k.startsWith(id + ":")) delete loads.current[k];
  };

  const refresh = async () => {
    const [ws, ds, th, tl] = await Promise.all([api("/widgets"), api("/widget-defs"), api("/theme"), api("/themes")]);
    setThemes(tl);
    for (const k of Object.keys(frames.current)) if (!ws.some((w) => w.id === k)) forgetFrame(k);
    setDefs(Object.fromEntries(ds.map((d) => [d.id, d])));
    applyLayout(ws, settle(ws), true);
    setTheme(th);
    api("/tasks").then((d) => setTasksOff(waiting(d))).catch(() => {});
  };
  useEffect(() => {
    refresh();
    api("/secrets").then(setSecretNames);
  }, []);
  useEffect(() => { localStorage.setItem("hosted.chat", chatOpen ? "1" : "0"); }, [chatOpen]);
  useEffect(() => {
    if (!theme.id) return;
    document.getElementById("theme-vars").textContent = themeCss(theme.vars);
    latest.current.forEach(pushUpdate);
  }, [theme]);
  useEffect(() => {
    const ro = new ResizeObserver(() => gridRef.current && setWidth(gridRef.current.clientWidth));
    ro.observe(gridRef.current);
    return () => ro.disconnect();
  }, []);

  // ---------- widget runtime bridge ----------
  const framePayload = (w) => ({
    id: w.id,
    props: propsFor(w, ctx.current.defs[w.config.type]),
    secrets: (w.grants?.secrets || []).filter((n) => ctx.current.secretNames.includes(n)),
    theme: ctx.current.theme.vars,
  });
  const post = (wid, msg) => frames.current[wid]?.contentWindow?.postMessage({ hosted: 1, ...msg }, "*");
  const pushUpdate = (w) => post(w.id, { type: "update", payload: framePayload(w) });

  useEffect(() => { latest.current.forEach(pushUpdate); }, [secretNames, defs]);

  const saveWidget = async (w, byWidget = false) => {
    const saved = await api("/widgets/" + w.id + (byWidget ? "?by_widget=1" : ""), "PUT", w);
    setWidgets(latest.current.map((x) => (x.id === w.id ? saved : x)));
    pushUpdate(saved);
    return saved;
  };

  // The approval is for one exact address: a widget that could pick any address could send data in it.
  const pageAllowed = (w, url) => w.grants?.page === url && (w.grants.capabilities || []).includes("page")
    && !!ctx.current.defs[w.config.type]?.permissions.capabilities.includes("page");

  const handlers = {
    fetch: (w, p) => api(`/widgets/${w.id}/proxy`, "POST", p),
    "storage.get": async (w, p) => (await api(`/widgets/${w.id}/storage/${encodeURIComponent(p.key)}`)).value,
    "storage.set": (w, p) => api(`/widgets/${w.id}/storage/${encodeURIComponent(p.key)}`, "PUT", { value: p.value ?? null }),
    "storage.remove": (w, p) => api(`/widgets/${w.id}/storage/${encodeURIComponent(p.key)}`, "DELETE"),
    system: (w) => api(`/widgets/${w.id}/system`),
    ping: (w, p) => api(`/widgets/${w.id}/ping`, "POST", { urls: (p.urls || []).slice(0, 40) }),
    containers: (w) => api(`/widgets/${w.id}/containers`),
    data: (w, p) => api(`/widgets/${w.id}/data?${dataQuery(p)}`),
    logs: (w, p) => api(`/widgets/${w.id}/logs?${logQuery(p)}`),
    open: async (w, p) => {
      // A user click inside the frame also activates this page (activation propagates to
      // ancestors), so requiring it means a widget cannot open tabs on its own.
      const url = new URL(p.url);
      if (!["http:", "https:"].includes(url.protocol)) throw new Error("only http(s) links can be opened");
      if (!navigator.userActivation?.isActive) throw new Error("links can only be opened from a click");
      window.open(url.href, "_blank", "noopener,noreferrer");
      return null;
    },
    page: async (w, p) => {
      const url = p.url == null ? null : pageUrl(p.url);
      setPages((s) => ({ ...s, [w.id]: url }));
      return !!url && pageAllowed(w, url);
    },
    "props.set": async (w, p) => {
      const props = { ...(w.config.props || {}), ...(p.props || {}) };
      await saveWidget({ ...w, config: { ...w.config, props } }, true);
      return null;
    },
  };

  useEffect(() => {
    const onMessage = async (e) => {
      const m = e.data;
      if (!m || m.hosted !== 1) return;
      // Identify the sender by its window object: a frame cannot impersonate another widget.
      const wid = Object.keys(frames.current).find((k) => frames.current[k]?.contentWindow === e.source);
      const w = wid && latest.current.find((x) => x.id === wid);
      if (!w) return;
      if (m.type === "hello") {
        setPages((s) => (s[wid] ? { ...s, [wid]: null } : s));
        return post(wid, { type: "init", payload: framePayload(w) });
      }
      if (m.type === "error") return setFrameErrors((s) => ({ ...s, [wid]: String(m.payload?.message || "error") }));
      if (m.type === "size") return fitTo.current(w, Number(m.payload?.height));
      const handler = handlers[m.type];
      if (!handler) return post(wid, { type: "reply", id: m.id, ok: false, error: `unknown call ${m.type}` });
      try {
        post(wid, { type: "reply", id: m.id, ok: true, result: await handler(w, m.payload || {}) });
      } catch (err) {
        post(wid, { type: "reply", id: m.id, ok: false, error: err.message });
      }
    };
    addEventListener("message", onMessage);
    return () => removeEventListener("message", onMessage);
  }, []);

  const frameKey = (w) => `${w.id}:${defs[w.config.type]?.revision || 0}:${nonces[w.id] || 0}`;
  const onFrameLoad = (wid, key, el) => {
    // Each frame key is a fresh iframe element. Its first load is our document; any later
    // load means the widget navigated itself away.
    loads.current[key] = (loads.current[key] || 0) + 1;
    if (loads.current[key] === 1) setFrameErrors((s) => (s[wid] ? { ...s, [wid]: undefined } : s));
    if (loads.current[key] > 1) {
      el.src = "about:blank";
      setFrameErrors((s) => ({ ...s, [wid]: "Widget was stopped: it tried to navigate away from its frame." }));
    }
  };

  // ---------- layout ----------
  const cw = (width - GAP * (COLS - 1)) / COLS;
  const px = (w) => ({
    left: w.x * (cw + GAP), top: w.y * (ROW + GAP),
    width: w.w * cw + (w.w - 1) * GAP, height: w.h * ROW + (w.h - 1) * GAP,
  });
  const compact = width < COMPACT; // no drag/resize here: touch drags would fight page scrolling
  const stacked = compact && stackLayout(widgets, width);

  const queue = useRef(Promise.resolve()); // serialise adds so rapid clicks get distinct slots
  const add = (def) => (queue.current = queue.current.then(() => doAdd(def)).catch((e) => alert(e.message)));
  const doAdd = async (def) => {
    const probe = { w: def.size.w, h: def.size.h };
    const cur = latest.current;
    for (const y of [0, ...cur.map((o) => o.y + o.h).sort((a, b) => a - b)])
      for (let x = 0; x <= COLS - probe.w; x++) {
        const cand = { ...probe, x, y };
        if (!cur.some((o) => overlaps(cand, o))) {
          const created = await api("/widgets", "POST", { title: def.name, ...cand, config: { type: def.id, props: {} } });
          const all = [...latest.current, created];
          return applyLayout(all, settle(all), true);
        }
      }
  };

  const remove = async (id) => {
    await api("/widgets/" + id, "DELETE");
    forgetFrame(id);
    const left = latest.current.filter((w) => w.id !== id);
    applyLayout(left, settle(left), true);
  };

  const reload = (id) => setNonces((n) => ({ ...n, [id]: (n[id] || 0) + 1 }));

  const allow = async (id) => {
    const w = await api(`/widgets/${id}/grant`, "POST");
    setWidgets(latest.current.map((x) => (x.id === id ? w : x)));
    reload(id);
  };

  const allowPage = async (id, url) => {
    const w = await api(`/widgets/${id}/page`, "POST", { url });
    setWidgets(latest.current.map((x) => (x.id === id ? w : x)));
  };

  const start = (e, w, mode) => {
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    setDrag({ id: w.id, mode, sx: e.clientX, sy: e.clientY, dx: 0, dy: 0 });
  };

  const slotFor = (w, d) => {
    if (d.mode === "move") {
      const x = Math.min(COLS - w.w, Math.max(0, Math.round((w.x * (cw + GAP) + d.dx) / (cw + GAP))));
      const y = Math.max(0, snap(w.y + d.dy / (ROW + GAP)));
      return { ...w, x, y };
    }
    const nw = Math.min(COLS - w.x, Math.max(1, Math.round((w.w * (cw + GAP) + d.dx) / (cw + GAP))));
    const nh = Math.min(MAX_H, Math.max(1, snap(w.h + d.dy / (ROW + GAP))));
    return { ...w, w: nw, h: nh };
  };

  const move = (e) => {
    if (drag) setDrag({ ...drag, dx: e.clientX - drag.sx, dy: e.clientY - drag.sy });
  };

  const end = async () => {
    if (!drag) return;
    const w = widgets.find((x) => x.id === drag.id);
    const s = slotFor(w, drag);
    setDrag(null);
    if (s.x === w.x && s.y === w.y && s.w === w.w && s.h === w.h) return;
    await applyLayout(widgets, settle(widgets, s, w));
  };

  // Double-clicking the resize corner asks the widget how tall its content is (see app/sdk.js).
  const fit = (w) => editing !== w.id && post(w.id, { type: "fit" });
  const fitTo = useRef();
  fitTo.current = (w, content) => {
    const frame = frames.current[w.id];
    if (!(content > 0) || !frame?.offsetHeight) return;
    const chrome = frame.parentElement.offsetHeight - frame.offsetHeight; // title bar, notices, borders
    const h = Math.min(MAX_H, Math.max(1, Math.ceil((content + chrome + GAP) / (ROW + GAP) / STEP) * STEP));
    if (h !== w.h) applyLayout(latest.current, settle(latest.current, { ...w, h }, w));
  };

  const dragged = drag && widgets.find((w) => w.id === drag.id);
  const slot = dragged && slotFor(dragged, drag);
  // While dragging, show where everything will end up.
  const preview = slot ? settle(widgets, slot, dragged) : widgets;
  const placed = Object.fromEntries(preview.map((w) => [w.id, w]));
  const bottom = Math.max(slot ? slot.y + slot.h : 0, ...preview.map((w) => w.y + w.h));

  return html`
    <header>
      <h1>Lab<span>Canvas</span></h1>
      <div class="actions">
        <select class="theme-select" title="Theme" value=${theme.id}
                onChange=${async (e) => setTheme(await api("/theme", "PUT", { id: e.currentTarget.value }))}>
          ${themes.map((t) => html`<option value=${t.id}>${t.name}${t.source !== "builtin" ? " (custom)" : ""}</option>`)}
        </select>
        <button class="ghost" title="See and undo changes" onClick=${() => setModal("history")}>History</button>
        <button class="ghost" title=${tasksOff ? `${tasksOff} turned off` : "Schedules and cleanup"} onClick=${() => setModal("tasks")}>Tasks${tasksOff > 0 && html` <span class="count">${tasksOff}</span>`}</button>
        <button class="ghost" title="Install widgets, themes and tasks from GitHub" onClick=${() => setModal("plugins")}>Plugins</button>
        <button class="ghost" onClick=${() => setModal("secrets")}>Secrets</button>
        ${auth.enabled && html`<button class="ghost" onClick=${() => setModal("account")}>Account</button>`}
        <button class="ghost" onClick=${() => setModal("picker")}>+ Add widget</button>
        <button class=${chatOpen ? "ghost active" : ""} onClick=${() => setChatOpen(!chatOpen)}>✦ Assistant</button>
      </div>
    </header>
    <div class="body">
    <main>
    <div class=${"grid" + (drag ? " is-dragging" : "") + (compact ? " compact" : "")} ref=${gridRef}
         style=${css({ height: compact ? stacked.height : (bottom + (drag ? 1 : 0)) * (ROW + GAP) })}
         onPointerMove=${move} onPointerUp=${end} onPointerCancel=${() => setDrag(null)}>
      ${slot && html`<div class="ghost-slot" style=${css(px(placed[slot.id]))}></div>`}
      ${widgets.map((w) => {
        const isDrag = drag && drag.id === w.id;
        const style = compact ? { ...stacked.pos[w.id] } : px(isDrag ? w : placed[w.id]);
        if (isDrag && drag.mode === "move") { style.left += drag.dx; style.top += drag.dy; }
        if (isDrag && drag.mode === "resize") {
          style.width = Math.max(cw, style.width + drag.dx);
          style.height = Math.max(ROW, style.height + drag.dy);
        }
        const def = defs[w.config.type];
        const pending = { hosts: [], secrets: [], capabilities: [], ...(w.pending || {}) };
        const declares = def?.permissions.capabilities.includes("page");
        const page = declares && pages[w.id];
        const showPage = page && pageAllowed(w, page);
        // Approving an address includes the "page" capability, so ask only once.
        const others = page ? pending.capabilities.filter((x) => x !== "page") : pending.capabilities;
        const needsAllow = pending.hosts.length + pending.secrets.length + others.length > 0;
        const fk = frameKey(w);
        const missing = (w.grants?.secrets || []).filter((n) => !secretNames.includes(n));
        return html`
          <div key=${w.id} class=${"widget framed" + (isDrag ? " dragging" : "")} style=${css(style)} data-wid=${w.id}>
            <div class="widget-head" onPointerDown=${compact ? undefined : (e) => start(e, w, "move")}>
              <span class="title">${w.title}</span>
              <span class="tools" onPointerDown=${(e) => e.stopPropagation()}>
                <a class="ghost icon-btn" title="Edit with AI" href=${"/edit/" + w.id}>✎</a>
                ${def && html`<button class="ghost" title="Settings" onClick=${() => setEditing(editing === w.id ? null : w.id)}>⚙</button>`}
                <button class="ghost" title="Remove" onClick=${() => remove(w.id)}>✕</button>
              </span>
            </div>
            ${needsAllow && html`
              <div class="allow-bar">
                <span title=${permissionSummary(pending)}>Needs permission: ${permissionSummary(pending)}</span>
                <button onClick=${() => allow(w.id)}>Allow</button>
              </div>`}
            ${!needsAllow && page && !showPage && html`
              <div class="allow-bar page">
                <span>Show this web page here? <b>${page}</b><br/>It works like a normal website in this box. Only allow sites you trust.</span>
                <button onClick=${() => allowPage(w.id, page)}>Allow</button>
              </div>`}
            ${frameErrors[w.id] && html`
              <div class="frame-error" title=${frameErrors[w.id]}>
                <span>${frameErrors[w.id]}</span>
                <button class="ghost" onClick=${() => reload(w.id)}>Reload</button>
              </div>`}
            ${editing === w.id && def
              ? html`<${Settings} w=${w} def=${def} missing=${missing} secretNames=${secretNames}
                        onCancel=${() => setEditing(null)}
                        onSave=${async (next) => { await saveWidget(next); setEditing(null); }} />`
              : null}
            <iframe key=${fk} class=${"widget-frame" + (editing === w.id || showPage ? " hidden" : "")}
                    src=${"/frame/" + w.id} sandbox="allow-scripts" referrerpolicy="no-referrer"
                    title=${w.title}
                    ref=${(el) => { if (el) frames.current[w.id] = el; }}
                    onLoad=${(e) => onFrameLoad(w.id, fk, e.currentTarget)}></iframe>
            ${showPage && html`<iframe key=${"page:" + page} class=${"widget-frame web-page" + (editing === w.id ? " hidden" : "")}
                    src=${page} sandbox=${PAGE_SANDBOX} allow=${PAGE_ALLOW} referrerpolicy="no-referrer" title=${w.title + ": " + page}></iframe>`}
            ${!compact && html`<div class="resize" title="Drag to resize. Double-click to fit the content."
                 onPointerDown=${(e) => start(e, w, "resize")} onDblClick=${() => fit(w)}></div>`}
          </div>`;
      })}
    </div>
    </main>
    ${chatOpen && html`<${Chat} onChanged=${refresh} onClose=${() => setChatOpen(false)}
        frameErrors=${() => Object.fromEntries(Object.entries(frameErrors).filter(([, v]) => v))} />`}
    </div>
    ${modal === "picker" && html`<${Picker} defs=${Object.values(defs)} secretNames=${secretNames}
        onClose=${() => setModal(null)} onAdd=${(d) => { add(d); setModal(null); }} onPlugins=${() => setModal("plugins")} />`}
    ${modal === "plugins" && html`<${Plugins} defs=${defs} themes=${themes} secretNames=${secretNames} onChanged=${refresh} onClose=${() => setModal(null)}
        onAdd=${(d) => { add(d); setModal(null); }} onTasks=${() => setModal("tasks")}
        onTheme=${async (id) => setTheme(await api("/theme", "PUT", { id }))} />`}
    ${modal === "secrets" && html`<${Secrets} names=${secretNames} defs=${Object.values(defs)}
        onChange=${setSecretNames} onClose=${() => setModal(null)} />`}
    ${modal === "history" && html`<${History} beforeUndo=${() => saves.current} onUndone=${refresh} onClose=${() => setModal(null)} />`}
    ${modal === "tasks" && html`<${Modal} title="Tasks" onClose=${() => setModal(null)}><${Tasks} onCount=${setTasksOff} /><//>`}
    ${modal === "account" && html`<${Modal} title="Account" onClose=${() => setModal(null)}>
        <${Account} managed=${auth.managed} /><//>`}`;
}

const ago = (seconds) => {
  const m = Math.round((Date.now() / 1000 - seconds) / 60);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  if (m < 1440) return `${Math.round(m / 60)} h ago`;
  return new Date(seconds * 1000).toLocaleDateString();
};

function History({ beforeUndo, onUndone, onClose }) {
  const [list, setList] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);
  const run = async (fn) => {
    setBusy(true); setErr(null);
    try { await fn(); setList(await api("/history")); } catch (x) { setErr(x.message); } finally { setBusy(false); }
  };
  useEffect(() => { run(async () => {}); }, []);
  const undo = (e, i) => {
    if (i > 0 && !confirm(`This undoes the last ${i + 1} changes, up to and including “${e.label}”. You can undo it again afterwards.`)) return;
    run(async () => { await beforeUndo(); await api(`/history/${e.id}/undo`, "POST"); await onUndone(); });
  };
  const clear = () => {
    if (confirm("Delete the whole history? Your dashboard stays as it is, but earlier changes can't be undone anymore."))
      run(() => api("/history", "DELETE"));
  };
  return html`<${Modal} title="History" onClose=${onClose}>
    <p class="muted small">Changes to widgets, layout, themes and tasks, newest first. Secrets and what you typed into widgets are not part of it, and what a cleanup deleted can't be brought back.</p>
    ${err && html`<div class="error small">${err}</div>`}
    ${list?.length === 0 && html`<p class="muted">No changes yet.</p>`}
    <ul class="history-list">
      ${(list || []).map((e, i) => html`<li key=${e.id}>
        <div class="def-main">
          <div class="history-label" title=${e.label}>${e.actor === "assistant" && html`<span class="tag">✦ Assistant</span> `}${e.label}</div>
          <div class="muted small">${ago(e.time)}</div>
        </div>
        <button class=${i ? "ghost small" : "small"} disabled=${busy} onClick=${() => undo(e, i)}>${i ? "Undo to here" : "Undo"}</button>
      </li>`)}
    </ul>
    ${list?.length > 0 && html`<button class="ghost small" disabled=${busy} onClick=${clear}>Clear history</button>`}
  <//>`;
}

function Picker({ defs, secretNames, onClose, onAdd, onPlugins }) {
  return html`<${Modal} title="Add widget" onClose=${onClose}>
    <p class="muted small">Adding a widget grants it the permissions listed. It runs in a sandbox and can only reach these hosts through the server.
      ${" "}<button class="ghost small" onClick=${onPlugins}>Get more from GitHub</button></p>
    <div class="def-list">
      ${defs.map((d) => html`
        <div class="def" data-def=${d.id}>
          <div class="def-main">
            <b>${d.name}</b> <${DefMeta} d=${d} />
            <div class="muted small">${d.description}</div>
            <${Permissions} perms=${d.permissions} secretNames=${secretNames} />
          </div>
          <button onClick=${() => onAdd(d)}>Add</button>
        </div>`)}
    </div>
  <//>`;
}

function Settings({ w, def, missing, secretNames, onSave, onCancel }) {
  const [title, setTitle] = useState(w.title);
  const [props, setProps] = useState(propsFor(w, def));
  const [err, setErr] = useState(null);
  const set = (k, v) => setProps({ ...props, [k]: v });
  const submit = async (e) => {
    e.preventDefault();
    try { await onSave({ ...w, title: title || def.name, config: { ...w.config, props } }); }
    catch (x) { setErr(x.message); }
  };
  return html`<form class="settings" onSubmit=${submit}>
    <label>Title<input value=${title} onInput=${(e) => setTitle(e.currentTarget.value)} /></label>
    ${Object.entries(def.props || {}).map(([k, p]) => {
      const label = p.label || k;
      if (p.type === "boolean")
        return html`<label class="check"><input type="checkbox" checked=${!!props[k]}
          onChange=${(e) => set(k, e.currentTarget.checked)} /> ${label}</label>`;
      if (p.type === "text")
        return html`<label>${label}<textarea rows="8" class="prop-text" value=${props[k] ?? ""}
          onInput=${(e) => set(k, e.currentTarget.value)}></textarea></label>`;
      if (p.type === "select")
        return html`<label>${label}<select value=${props[k]} onChange=${(e) => set(k, e.currentTarget.value)}>
          ${(p.options || []).map((o) => html`<option value=${o}>${o}</option>`)}</select></label>`;
      return html`<label>${label}<input type=${p.type === "number" ? "number" : "text"} value=${props[k] ?? ""}
        onInput=${(e) => set(k, p.type === "number" ? Number(e.currentTarget.value) : e.currentTarget.value)} /></label>`;
    })}
    <${Permissions} perms=${w.grants} secretNames=${secretNames} />
    ${missing.length > 0 && html`<div class="muted small">Missing secrets: ${missing.join(", ")} (set them under Secrets)</div>`}
    ${err && html`<div class="error small">${err}</div>`}
    <div class="row"><button type="submit">Save</button><button type="button" class="ghost" onClick=${onCancel}>Cancel</button></div>
  </form>`;
}

function Secrets({ names, defs, onChange, onClose }) {
  const wanted = [...new Set(defs.flatMap((d) => d.permissions.secrets))].filter((n) => !names.includes(n));
  const [name, setName] = useState(wanted[0] || "");
  const [value, setValue] = useState("");
  const [err, setErr] = useState(null);
  const save = async (e) => {
    e.preventDefault();
    try {
      await api("/secrets/" + encodeURIComponent(name), "PUT", { value });
      setValue(""); setErr(null);
      onChange(await api("/secrets"));
    } catch (x) { setErr(x.message); }
  };
  const del = async (n) => { await api("/secrets/" + encodeURIComponent(n), "DELETE"); onChange(await api("/secrets")); };
  return html`<${Modal} title="Secrets" onClose=${onClose}>
    <p class="muted small">Secret values are stored on the server and never sent to the browser or to widgets. Widgets reference them as <code>{{secret.NAME}}</code> and the proxy fills them in for granted hosts only.</p>
    <ul class="secret-list">
      ${names.length === 0 && html`<li class="muted">No secrets yet</li>`}
      ${names.map((n) => html`<li><code>${n}</code> <span class="muted">••••••</span>
        <button class="ghost" onClick=${() => del(n)}>Delete</button></li>`)}
    </ul>
    <form class="secret-form" onSubmit=${save}>
      <input placeholder="NAME" value=${name} list="wanted-secrets" required pattern="[A-Z][A-Z0-9_]{0,63}"
             onInput=${(e) => setName(e.currentTarget.value.toUpperCase())} />
      <datalist id="wanted-secrets">${wanted.map((n) => html`<option value=${n} />`)}</datalist>
      <input type="password" placeholder="value" value=${value} required autocomplete="off"
             onInput=${(e) => setValue(e.currentTarget.value)} />
      <button type="submit">Save</button>
    </form>
    ${err && html`<div class="error small">${err}</div>`}
  <//>`;
}

const editMatch = location.pathname.match(/^\/edit\/([\w-]+)$/);
render(html`<${Gate} page=${(auth) => (editMatch ? html`<${Editor} wid=${editMatch[1]} />` : html`<${App} auth=${auth} />`)} />`,
  document.getElementById("app"));

// Installable as an app (PWA). Browsers only allow this on https:// or localhost.
if ("serviceWorker" in navigator && isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});
