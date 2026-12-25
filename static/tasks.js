// The Tasks dialog: scheduled tasks, what they did, and cleaning up by hand.
import { h } from "preact";
import { useState, useEffect } from "preact/hooks";
import htm from "htm";
import { api } from "/api.js";

const html = htm.bind(h);
const HELP = "https://github.com/shahnshahmalik/labcanvas#scheduled-tasks-and-cleanup";
const SCRIPT_HELP = "https://github.com/shahnshahmalik/labcanvas#scripts";
const ZONE = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

const TARGETS = {
  "build-cache": { label: "Docker build cache", days: 7 },
  images: { label: "Unused Docker images", days: 30 },
  logs: { label: "Old system logs", days: 30 },
};
const DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

const bytes = (n) => {
  for (const unit of ["B", "KB", "MB"]) { if (n < 1000) return `${Math.round(n)} ${unit}`; n /= 1000; }
  return `${n.toFixed(1)} GB`;
};
const time = (seconds, tz) => new Date(seconds * 1000).toLocaleString([], {
  weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: tz });
const than = (target) => (target === "build-cache" ? "not used for" : "older than");
const cleanupText = (days) => Object.entries(days)
  .map(([t, n]) => `${TARGETS[t].label} ${than(t)} ${n} ${n === 1 ? "day" : "days"}`).join(", ");

const whatText = (t) => t.kind === "cleanup" ? cleanupText(t.spec.days) : t.kind === "request" ? `${t.spec.method} ${t.spec.url}`
  : t.publishes.length ? `Script, publishes ${t.publishes.join(", ")}` : "Script";
const STATES = { running: "Running", waiting: "Ended, will start again", "no-runner": "Waiting for the script runner" };

/** `onCount` tells the page how many tasks are off, for the number on the Tasks button. */
export function Tasks({ onCount }) {
  const [data, setData] = useState(null);
  const [view, setView] = useState({ name: "list" }); // list | edit | review | cleanup
  const [err, setErr] = useState(null);
  const load = async () => {
    const d = await api("/tasks");
    setData(d); onCount(waiting(d)); setErr(null);
    return d;
  };
  const act = async (fn) => { try { await fn(); await load(); } catch (x) { setErr(x.message); } };
  useEffect(() => { act(async () => {}); }, []);
  const busy = data?.runs.some((r) => r.ok === null);
  const live = busy || data?.tasks.some((t) => t.status);
  useEffect(() => {
    if (!live) return;
    const timer = setInterval(() => document.hidden || load().catch((x) => setErr(x.message)), 2000);
    return () => clearInterval(timer);
  }, [live]);
  const list = () => { setView({ name: "list" }); act(async () => {}); };

  if (!data) return err ? html`<div class="error small">${err}</div>` : null;
  if (view.name === "edit") return html`<${TaskForm} task=${view.task} cleanup=${data.cleanup} runner=${data.runner} onCancel=${list}
    onSaved=${async (t) => {
      const now = (await load()).tasks.find((x) => x.id === t.id);
      setView(now.on ? { name: "list" } : { name: "review", task: now });
    }} />`;
  if (view.name === "review") return html`<${Review} task=${view.task} runner=${data.runner} onDone=${list} />`;
  if (view.name === "cleanup") return html`<${CleanupNow} state=${data.cleanup} onDone=${list} />`;

  const remove = (t) => confirm(`Delete the task “${t.title}”?`) && act(() => api("/tasks/" + t.id, "DELETE"));
  return html`<div class="tasks">
    <p class="muted small">Tasks run on the server, even when this page is closed. LabCanvas doesn't touch the server's own crons.</p>
    <div class="row">
      <button onClick=${() => setView({ name: "edit" })}>+ New task</button>
      <button class="ghost" onClick=${() => setView({ name: "cleanup" })}>Clean up now</button>
    </div>
    ${err && html`<div class="error small" role="alert">${err}</div>`}
    ${data.tasks.length === 0 && html`<p class="muted">No tasks yet. You can also ask the assistant for one.</p>`}
    <ul class="history-list">
      ${data.tasks.map((t) => html`<li key=${t.id}>
        <div class="def-main">
          <div class="history-label" title=${t.title}>${t.title} <span class=${"tag" + (t.on ? " on" : "")}>${t.on ? "On" : "Off"}</span></div>
          <div class="muted small">${t.when}${t.tz !== ZONE ? ` (${t.tz})` : ""}${t.next ? ` · next ${time(t.next)}` : ""}</div>
          <div class="muted small task-what">${whatText(t)}</div>
          ${t.status && html`<div class="small">${STATES[t.status.state]}${t.status.since ? ` since ${time(t.status.since)}` : ""}</div>
            <${Output} log=${t.status.log} />`}
          <div class="def-tools">
            ${t.on
              ? html`<button class="ghost small" onClick=${() => act(() => api(`/tasks/${t.id}/switch`, "POST", { on: false }))}>Turn off</button>`
              : html`<button class="small" onClick=${() => setView({ name: "review", task: t })}>Review and turn on</button>`}
            ${t.on && t.kind !== "cleanup" && t.schedule !== "always" && html`<button class="ghost small" disabled=${busy}
              onClick=${() => act(() => api(`/tasks/${t.id}/run`, "POST"))}>Run now</button>`}
            <button class="ghost small" onClick=${() => setView({ name: "edit", task: t })}>Edit</button>
            <button class="ghost small" onClick=${() => remove(t)}>Delete</button>
          </div>
        </div>
      </li>`)}
    </ul>
    ${data.runs.length > 0 && html`<h3>Recent runs</h3>`}
    <ul class="history-list runs">
      ${data.runs.map((r) => html`<li key=${r.id}><div class="def-main">
        <div>${r.ok === null ? "…" : r.ok ? "✓" : "✕"} ${r.title} <span class="muted small">${time(r.started)}</span></div>
        <div class=${"small " + (r.ok === false ? "error" : "muted")}>${r.ok === null ? "Running…" : r.summary}</div>
        ${r.detail.count > 0 && html`<details class="small"><summary>What was deleted (${r.detail.count})</summary>
          <${Items} items=${r.detail.done} />
          ${r.detail.count > r.detail.done.length && html`<div class="muted">and ${r.detail.count - r.detail.done.length} more</div>`}</details>`}
        <${Output} log=${r.detail.log} />
        ${r.detail.failed?.length > 0 && html`<details class="small"><summary>What failed</summary>
          <ul class="plain">${r.detail.failed.map((f) => html`<li>${TARGETS[f.target].label}: ${f.detail}</li>`)}</ul></details>`}
      </div></li>`)}
    </ul>
  </div>`;
}

/** New and changed tasks wait here for the owner's review. */
export const waiting = (d) => d.tasks.filter((t) => !t.on).length;

const Output = ({ log }) => log?.length > 0 && html`<details class="small"><summary>Output</summary>
  <pre class="output">${log.map((l) => `${new Date(l.time * 1000).toLocaleTimeString()}  ${l.text}`).join("\n")}</pre></details>`;

const Items = ({ items }) => html`<ul class="plain">
  ${items.map((i) => html`<li><span class="path">${i.label}</span> <span class="muted">${bytes(i.size)}</span></li>`)}</ul>`;

// ---------- cleanup ----------

function CleanupState({ state }) {
  if (state.state === "ready" && state.logs) return null;
  const text = state.state === "no-helper" ? "Cleanup needs the optional helper."
    : state.state === "off" ? "Cleanup is turned off in the helper." : "The helper can't see the log folder, so logs can't be cleaned up.";
  return html`<p class="muted small">${text} <a href=${HELP} target="_blank" rel="noreferrer">How to turn it on</a></p>`;
}

function DaysForm({ days, setDays, logs }) {
  return html`<div class="targets">
    ${Object.entries(TARGETS).filter(([t]) => t !== "logs" || logs || days.logs).map(([t, x]) => html`<div class="target">
      <label class="check"><input type="checkbox" checked=${t in days} onChange=${(e) => {
        const next = { ...days };
        if (e.currentTarget.checked) next[t] = x.days; else delete next[t];
        setDays(next);
      }} /> ${x.label}</label>
      ${t in days && html`<label class="check muted">${than(t)}
        <input type="number" min="1" max="3650" required aria-label=${x.label + ": days"} value=${days[t]}
          onInput=${(e) => setDays({ ...days, [t]: Math.trunc(Number(e.currentTarget.value)) })} /> days</label>`}
    </div>`)}
  </div>`;
}

function usePreview(days) {
  const [preview, setPreview] = useState(null);
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = async () => {
    setBusy(true); setErr(null); setPreview(null);
    try { setPreview(await api("/cleanup/preview", "POST", { days })); } catch (x) { setErr(x.message); } finally { setBusy(false); }
  };
  return { preview, setPreview, err, setErr, busy, load };
}

// `picked`: a Set of ids to choose from, or nothing for a list that is only to be read.
function PreviewList({ preview, picked, onPick }) {
  const toggle = (ids, on) => { const next = new Set(picked); for (const i of ids) on ? next.add(i) : next.delete(i); onPick(next); };
  return html`<div class="preview-list">
    ${Object.entries(TARGETS).map(([t, x]) => {
      const items = preview.items.filter((i) => i.target === t);
      if (!(t in preview.before)) return null;
      const ids = items.map((i) => i.id), chosen = picked && ids.filter((i) => picked.has(i)).length;
      return html`<details open=${items.length > 0 && items.length <= 12}>
        <summary>${picked && items.length > 0 && html`<input type="checkbox" aria-label=${x.label} checked=${chosen === ids.length}
            indeterminate=${chosen > 0 && chosen < ids.length} onClick=${(e) => e.stopPropagation()}
            onChange=${(e) => toggle(ids, e.currentTarget.checked)} /> `}
          ${x.label}: ${items.length ? bytes(items.reduce((n, i) => n + i.size, 0)) : "nothing to delete"}</summary>
        <ul class="plain">${items.map((i) => html`<li key=${i.id}>${picked
          ? html`<label class="check"><input type="checkbox" checked=${picked.has(i.id)} onChange=${(e) => toggle([i.id], e.currentTarget.checked)} />
              <span class="path">${i.label}</span> <span class="muted">${bytes(i.size)}</span></label>`
          : html`<span class="path">${i.label}</span> <span class="muted">${bytes(i.size)}</span>`}</li>`)}</ul>
      </details>`;
    })}
    ${preview.kept.length > 0 && html`<details><summary>Unused images that are kept: ${preview.kept.length}</summary>
      <ul class="plain">${preview.kept.map((i) => html`<li><span class="path">${i.label}</span> <span class="muted">${i.reason}</span></li>`)}</ul></details>`}
  </div>`;
}

const Safe = () => html`<p class="muted small">Volumes, containers and images that a container uses are never touched.</p>`;

function CleanupNow({ state, onDone }) {
  const [days, setDays] = useState(Object.fromEntries(Object.entries(TARGETS).filter(([t]) => t !== "logs" || state.logs).map(([t, x]) => [t, x.days])));
  const p = usePreview(days);
  const [choice, setPicked] = useState(null); // null: everything in the preview
  const picked = choice || new Set((p.preview?.items || []).map((i) => i.id));
  const size = p.preview ? p.preview.items.filter((i) => picked.has(i.id)).reduce((n, i) => n + i.size, 0) : 0;
  const run = async () => {
    if (!confirm(`Delete the ${picked.size} selected ${picked.size === 1 ? "item" : "items"} (about ${bytes(size)})? This can't be undone.`)) return;
    try { await api("/cleanup/run", "POST", { before: p.preview.before, ids: [...picked] }); onDone(); } catch (x) { p.setErr(x.message); }
  };
  return html`<form class="tasks" onSubmit=${(e) => { e.preventDefault(); setPicked(null); p.load(); }}>
    <${CleanupState} state=${state} />
    <${DaysForm} days=${days} logs=${state.logs} setDays=${(d) => { setDays(d); p.setPreview(null); }} />
    <${Safe} />
    ${p.preview && html`<${PreviewList} preview=${p.preview} picked=${picked} onPick=${setPicked} />`}
    ${p.err && html`<div class="error small" role="alert">${p.err}</div>`}
    <div class="row">
      ${p.preview?.items.length
        ? html`<button type="button" class="danger" disabled=${!picked.size} onClick=${run}>Delete selected (about ${bytes(size)})</button>`
        : html`<button type="submit" disabled=${p.busy || state.state !== "ready" || !Object.keys(days).length}>${p.busy ? "Looking…" : "Show what would be deleted"}</button>`}
      <button type="button" class="ghost" onClick=${onDone}>Back</button>
    </div>
  </form>`;
}

// ---------- one task ----------

function RunnerState({ runner, wanted = [] }) {
  const missing = wanted.filter((d) => !runner.devices.includes(d));
  const text = !runner.connected ? "Scripts need the optional script runner, which isn't running."
    : missing.length ? `The script runner has no ${missing.join(" or ")}.` : null;
  return text && html`<p class="muted small">${text} <a href=${SCRIPT_HELP} target="_blank" rel="noreferrer">How to set it up</a></p>`;
}

const Codes = ({ list }) => list.map((x) => html`<code>${x}</code> `);

/** The owner sees exactly what the task will do, then turns on this version of it. */
function Review({ task, runner, onDone }) {
  const cleanup = task.kind === "cleanup";
  const p = usePreview(task.spec.days);
  useEffect(() => { if (cleanup) p.load(); }, []);
  const turnOn = async () => {
    try { await api(`/tasks/${task.id}/switch`, "POST", { on: true, version: task.version }); onDone(); } catch (x) { p.setErr(x.message); }
  };
  const { spec, permissions } = task;
  return html`<div class="tasks">
    <h3>${task.title}</h3>
    <div>${task.when} <span class="muted small">(${task.tz})</span></div>
    ${task.origin && html`<div class="muted small">Installed from ${task.origin.owner}/${task.origin.repo} on GitHub</div>`}
    ${cleanup
      ? html`<div>Deletes on its own, every time it runs: ${cleanupText(spec.days)}.</div>
          <${Safe} />
          ${p.busy && html`<p class="muted">Looking for what it would delete today…</p>`}
          ${p.preview && html`<div class="muted small">If it ran now, it would delete:</div><${PreviewList} preview=${p.preview} />`}`
      : task.kind === "script" ? html`<${RunnerState} runner=${runner} wanted=${permissions.devices} />
          <div>Runs this code on your server, without you watching. Only turn it on if you trust it.</div>
          <div class="perm">
            <div>${permissions.hosts.length ? html`Can contact: <${Codes} list=${permissions.hosts} />` : "Can't contact anything"}</div>
            ${permissions.secrets.length > 0 && html`<div>Can use the secrets: <${Codes} list=${permissions.secrets} /></div>`}
            <div>${permissions.devices.length ? html`Can control the hardware: <${Codes} list=${permissions.devices} />` : "Can't use hardware"}</div>
          </div>
          <pre class="output code">${spec.code}</pre>`
      : html`<div class="perm">
          <div>Sends a ${spec.method} request to <code>${spec.url}</code></div>
          ${permissions.secrets.length > 0 && html`<div>Uses the secrets: ${permissions.secrets.map((s) => html`<code>${s}</code> `)}</div>`}
          ${Object.entries(spec.headers).map(([k, v]) => html`<div><code>${k}: ${v}</code></div>`)}
          ${spec.body && html`<pre>${spec.body}</pre>`}
        </div>`}
    ${p.err && html`<div class="error small" role="alert">${p.err}</div>`}
    <div class="row">
      <button disabled=${cleanup && !p.preview} onClick=${turnOn}>Turn on</button>
      <button class="ghost" onClick=${onDone}>Leave it off</button>
    </div>
  </div>`;
}

const pad = (n) => String(n).padStart(2, "0");
// A simple form for the usual schedules. Anything else is shown as a cron expression.
const readSchedule = (expr) => {
  const s = { every: "week", at: "04:00", weekday: "0", day: "1", cron: expr || "0 4 * * 0" };
  if (!expr) return s;
  if (expr === "always") return { ...s, every: "always" };
  const [m, hour, day, month, weekday] = expr.split(" ");
  const fixed = /^\d+$/.test(m) && /^\d+$/.test(hour) && month === "*";
  if (fixed) s.at = `${pad(hour)}:${pad(m)}`;
  if (fixed && day === "*" && weekday === "*") return { ...s, every: "day" };
  if (fixed && day === "*" && /^[0-6]$/.test(weekday)) return { ...s, every: "week", weekday };
  if (fixed && /^\d+$/.test(day) && weekday === "*") return { ...s, every: "month", day };
  return { ...s, every: "cron" };
};
const writeSchedule = (s) => {
  const [hour, m] = s.at.split(":").map(Number);
  return { day: `${m} ${hour} * * *`, week: `${m} ${hour} * * ${s.weekday}`, month: `${m} ${hour} ${s.day} * *`, cron: s.cron, always: "always" }[s.every];
};

const LISTS = [["hosts", "Hosts it can contact", "api.example.com, 192.168.1.5:8123"], ["secrets", "Secrets it can use", "MY_TOKEN"],
  ["devices", "Hardware it can control", "/dev/gpiochip0"]];

function TaskForm({ task, cleanup, runner, onSaved, onCancel }) {
  const [title, setTitle] = useState(task?.title || "");
  const [kind, setKind] = useState(task?.kind || "cleanup");
  const [days, setDays] = useState(task?.spec.days || { "build-cache": TARGETS["build-cache"].days });
  const [req, setReq] = useState(task?.kind === "request"
    ? { ...task.spec, body: task.spec.body || "", headers: Object.entries(task.spec.headers).map(([k, v]) => `${k}: ${v}`).join("\n") }
    : { method: "GET", url: "", headers: "", body: "" });
  const [script, setScript] = useState(task?.kind === "script"
    ? { code: task.spec.code, ...Object.fromEntries(LISTS.map(([k]) => [k, task.spec[k].join(", ")])) }
    : { code: "import canvas\nimport time\n\nwhile True:\n    canvas.publish(\"my-value\", 1)\n    time.sleep(60)\n", hosts: "", secrets: "", devices: "" });
  const [when, setWhen] = useState(readSchedule(task?.schedule));
  const [err, setErr] = useState(null);
  const pickKind = (k) => {
    setKind(k);
    if (k === "script" && !task) setWhen({ ...when, every: "always" });
    else if (k !== "script" && when.every === "always") setWhen({ ...when, every: "week" });
  };
  const field = (set, value, k) => (e) => set({ ...value, [k]: e.currentTarget.value });
  const submit = async (e) => {
    e.preventDefault();
    const headers = Object.fromEntries(req.headers.split("\n").filter((l) => l.includes(":")).map((l) => {
      const i = l.indexOf(":"); return [l.slice(0, i).trim(), l.slice(i + 1).trim()]; }));
    const body = { title, kind, schedule: writeSchedule(when), tz: task?.tz || ZONE,
      spec: kind === "cleanup" ? { days } : kind === "request" ? { ...req, headers }
        : { code: script.code, ...Object.fromEntries(LISTS.map(([k]) => [k, script[k].split(/[\s,]+/).filter(Boolean)])) } };
    try { await onSaved(await api("/tasks" + (task ? "/" + task.id : ""), task ? "PUT" : "POST", body)); } catch (x) { setErr(x.message); }
  };
  return html`<form class="tasks" onSubmit=${submit}>
    <label>Title<input required maxlength="80" value=${title} placeholder="e.g. Weekly cleanup" onInput=${(e) => setTitle(e.currentTarget.value)} /></label>
    <label>What it does<select value=${kind} onChange=${(e) => pickKind(e.currentTarget.value)}>
      <option value="cleanup">Clean up this server</option><option value="request">Call a URL</option><option value="script">Run a script</option></select></label>
    ${kind === "cleanup"
      ? html`<${CleanupState} state=${cleanup} /><${DaysForm} days=${days} setDays=${setDays} logs=${cleanup.logs} />`
      : kind === "script" ? html`<${RunnerState} runner=${runner} />
          <label>Python code<textarea class="code" rows="12" required spellcheck="false" value=${script.code} onInput=${field(setScript, script, "code")}></textarea></label>
          ${LISTS.map(([k, label, example]) => html`<label>${label}<input value=${script[k]} placeholder=${example} autocapitalize="off"
            list=${k === "devices" ? "script-devices" : undefined} onInput=${field(setScript, script, k)} /></label>`)}
          <datalist id="script-devices">${runner.devices.map((d) => html`<option value=${d} />`)}</datalist>`
      : html`<div class="row">
            <select aria-label="Method" value=${req.method} onChange=${field(setReq, req, "method")}>
              ${["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"].map((m) => html`<option value=${m}>${m}</option>`)}</select>
            <input class="grow" type="text" required aria-label="URL" placeholder="https://…" value=${req.url} onInput=${field(setReq, req, "url")} />
          </div>
          <details open=${!!(req.headers || req.body)}><summary class="small">Headers and body</summary>
            <label>Headers, one per line<textarea rows="2" placeholder="Authorization: Bearer {{secret.MY_TOKEN}}" value=${req.headers} onInput=${field(setReq, req, "headers")}></textarea></label>
            <label>Body<textarea rows="3" value=${req.body} onInput=${field(setReq, req, "body")}></textarea></label>
          </details>`}
    <div class="row wrap">
      <label>Runs<select value=${when.every} onChange=${field(setWhen, when, "every")}>
        ${kind === "script" && html`<option value="always">Always</option>`}<option value="day">Every day</option><option value="week">Every week</option>
        <option value="month">Every month</option><option value="cron">Cron expression</option></select></label>
      ${when.every === "week" && html`<label>On<select value=${when.weekday} onChange=${field(setWhen, when, "weekday")}>
        ${DAYS.map((d, i) => html`<option value=${String(i)}>${d}</option>`)}</select></label>`}
      ${when.every === "month" && html`<label>On day<input type="number" min="1" max="31" required value=${when.day} onInput=${field(setWhen, when, "day")} /></label>`}
      ${when.every === "always" ? null : when.every === "cron"
        ? html`<label class="grow">Minute hour day month weekday<input required value=${when.cron} onInput=${field(setWhen, when, "cron")} /></label>`
        : html`<label>At<input type="time" required value=${when.at} onInput=${field(setWhen, when, "at")} /></label>`}
    </div>
    <div class="muted small">Time zone: ${task?.tz || ZONE}</div>
    ${err && html`<div class="error small" role="alert">${err}</div>`}
    <div class="row"><button type="submit">${task ? "Save" : "Next: review"}</button><button type="button" class="ghost" onClick=${onCancel}>Cancel</button></div>
  </form>`;
}
