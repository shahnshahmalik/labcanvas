// The Plugins dialog: installing widgets, themes and tasks from GitHub, updating, removing and sharing them.
import { h } from "preact";
import { useState, useEffect, useRef } from "preact/hooks";
import htm from "htm";
import { api } from "/api.js";
import { DefMeta, Modal, Permissions, originLabel, shortSha } from "/ui.js";

const html = htm.bind(h);
const HELP = "https://github.com/shahnshahmalik/labcanvas/blob/main/WIDGETS.md";
const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const isScript = (p) => p.task?.kind === "script";
const kindName = (p) => (isScript(p) ? "script" : p.kind);

/** What this kind of plugin can do to you, for the warning. */
const RISKS = {
  widget: "It runs in a sandbox in your browser. After you add it, it can send whatever you type into it, or it can read, to the hosts below.",
  theme: "It can't run code. It can change how everything looks, and a bad one can make text hard to read. It isn't used until you choose it.",
  script: "It is a program for your server. It runs sealed off and can only reach what is listed below. It stays off until you have seen its code and turned it on.",
  task: "It does something on its own, on a schedule. It stays off until you have reviewed it and turned it on.",
};

function Access({ p, secretNames }) {
  if (p.kind === "theme") return null;
  return html`<${Permissions} perms=${p.permissions} secretNames=${secretNames} />
    ${p.task && html`<div class="muted small">${p.task.when}${p.task.kind === "cleanup" ? " · deletes old files on this server" : ""}</div>`}`;
}

/** Shown before anything from GitHub is installed or updated. */
function Warning({ source, items, secretNames, onCancel, onAccept }) {
  const [busy, setBusy] = useState(false);
  const cancel = useRef();
  useEffect(() => cancel.current.focus(), []);
  const one = items.length === 1 ? items[0] : null;
  const update = one?.installed;
  return html`<${Modal} title=${`${update ? "Update" : "Install"} ${one ? one.name : `${items.length} plugins`}?`} onClose=${busy ? () => {} : onCancel}>
    <div class="warning" role="alert"><b>Only install plugins from people you trust.</b>
      <div>Anyone can publish on GitHub, and nobody has checked ${one ? "this plugin" : "these plugins"} for you. ${one ? "It comes" : "They come"} from <b>${source.owner}/${source.repo}</b>.</div></div>
    <div class="def-list">
      ${items.map((p) => html`<div class="def"><div class="def-main">
        <b>${p.name}</b> <span class="tag">${kindName(p)}</span>
        <div class="small">${RISKS[kindName(p)]}</div>
        <${Access} p=${p} secretNames=${secretNames} />
        <a class="small" href=${p.source_url} target="_blank" rel="noopener noreferrer">Read its code on GitHub</a>
      </div></div>`)}
    </div>
    <p class="muted small">You get exactly this version (<code>${shortSha(source.sha)}</code>). It never updates on its own.</p>
    <div class="row">
      <button class="ghost" ref=${cancel} disabled=${busy} onClick=${onCancel}>Cancel</button>
      <button class="danger" disabled=${busy} onClick=${async () => { setBusy(true); await onAccept(); }}>
        ${busy ? "Installing…" : `I trust ${source.owner}, ${update ? "update" : "install"}`}</button>
    </div>
  <//>`;
}

export function Plugins({ defs, themes, secretNames, onChanged, onClose, onAdd, onTasks, onTheme }) {
  const [url, setUrl] = useState("");
  const [preview, setPreview] = useState(null);
  const [asking, setAsking] = useState(null); // {source, items}
  const [done, setDone] = useState({}); // path -> {kind, id}
  const [have, setHave] = useState(null);
  const [own, setOwn] = useState([]);
  const [updates, setUpdates] = useState(null); // "kind/id" -> {latest} | {error}
  const [busy, setBusy] = useState(null);
  const [err, setErr] = useState(null);

  const act = async (name, fn) => {
    setBusy(name); setErr(null);
    try { await fn(); } catch (x) { setErr(x.message); } finally { setBusy(null); }
  };
  const load = async () => {
    const [list, { tasks }] = await Promise.all([api("/plugins"), api("/tasks")]);
    setHave(list);
    setOwn(tasks.filter((t) => !t.origin).map((t) => ({ kind: "task", id: t.id, name: t.title })));
  };
  useEffect(() => { act("load", load); }, []);

  const look = (e) => { e.preventDefault(); act("look", async () => { setPreview(null); setDone({}); setPreview(await api("/plugins/preview", "POST", { url, tz })); }); };
  const askUpdate = (p) => act(p.kind + p.id, async () => {
    const source = await api("/plugins/preview", "POST", { kind: p.kind, id: p.id });
    if (source.packages[0].error) throw new Error(source.packages[0].error);
    setAsking({ source, items: source.packages });
  });
  const install = () => act("install", async () => {
    const { source, items } = asking;
    try {
      for (const p of items) {
        const d = await api("/plugins/install", "POST", { url: source.url, sha: source.sha, path: p.path, tz });
        setDone((s) => ({ ...s, [p.path]: d }));
        setUpdates((u) => { const { [`${d.kind}/${d.id}`]: _, ...rest } = u || {}; return u && rest; });
      }
    } finally { setAsking(null); await onChanged(); await load(); }
  });
  const check = () => act("check", async () => setUpdates(Object.fromEntries((await api("/plugins/updates")).map((u) => [`${u.kind}/${u.id}`, u]))));
  const remove = (p) => confirm(`Remove “${p.name}”?${p.kind === "widget" ? " Widgets using it must be removed first." : ""}`)
    && act(p.kind + p.id, async () => {
      await api(p.own === "widget" ? `/widget-defs/${p.id}` : p.own ? `/themes/${p.id}` : `/plugins/${p.kind}/${p.id}`, "DELETE");
      await onChanged(); await load();
    });

  /** What to do with something that is installed. */
  const next = (p) => p.kind === "widget" ? defs[p.id] && html`<button class="small" onClick=${() => onAdd(defs[p.id])}>Add to dashboard</button>`
    : p.kind === "theme" ? html`<button class="small" onClick=${() => act("theme", () => onTheme(p.id))}>Use this theme</button>`
    : html`<button class="small" onClick=${onTasks}>${p.on ? "See it under Tasks" : "Review and turn on"}</button>`;

  const good = preview?.packages.filter((p) => !p.error && !done[p.path]) || [];
  const made = [...Object.values(defs).filter((d) => d.source === "ai").map((d) => ({ kind: "widget", own: "widget", id: d.id, name: d.name })),
    ...themes.filter((t) => t.source !== "builtin" && !t.origin).map((t) => ({ kind: "theme", own: "theme", id: t.id, name: t.name })), ...own];

  return html`<${Modal} title="Plugins" onClose=${onClose}>
    <div class="plugins">
    <p class="muted small">Paste a GitHub link to install widgets, themes, scripts and other tasks. <a href=${HELP} target="_blank" rel="noreferrer">How plugins work</a></p>
    <form class="row" onSubmit=${look}>
      <input class="grow" aria-label="GitHub link" placeholder="https://github.com/owner/repo" value=${url} onInput=${(e) => setUrl(e.currentTarget.value)} />
      <button type="submit" disabled=${!url.trim() || busy === "look"}>${busy === "look" ? "Looking…" : "Look"}</button>
    </form>
    ${err && html`<div class="error small" role="alert">${err}</div>`}
    ${preview && html`
      <div class="row wrap gh-src"><span class="muted small grow">${preview.owner}/${preview.repo} · ${preview.ref} @ <code>${shortSha(preview.sha)}</code></span>
        ${good.length > 1 && html`<button class="small" onClick=${() => setAsking({ source: preview, items: good })}>Install all ${good.length}</button>`}</div>
      <div class="def-list">
        ${preview.packages.map((p) => html`<div class="def" key=${p.path}>
          <div class="def-main">
            <b>${p.name || p.path || preview.repo}</b> ${p.kind && html`<span class="tag">${kindName(p)}</span>`} <${DefMeta} d=${p} />
            ${p.description && html`<div class="muted small">${p.description}</div>`}
            ${p.error ? html`<div class="error small">${p.error}</div>` : html`<${Access} p=${p} secretNames=${secretNames} />`}
            ${p.installed && !done[p.path] && html`<div class="muted small">Installed: <code>${shortSha(p.installed.sha)}</code></div>`}
          </div>
          ${done[p.path] ? next(done[p.path]) : !p.error && html`<button onClick=${() => setAsking({ source: preview, items: [p] })}>
            ${!p.installed ? "Install" : p.installed.sha === preview.sha ? "Reinstall" : "Update"}</button>`}
        </div>`)}
      </div>`}

    ${have?.length > 0 && html`<div class="row wrap"><h3 class="grow">Installed</h3>
      <button class="ghost small" disabled=${busy === "check"} onClick=${check}>${busy === "check" ? "Checking…" : "Check for updates"}</button></div>
      <div class="def-list">${have.map((p) => {
        const id = `${p.kind}/${p.id}`, up = updates?.[id];
        return html`<div class="def" key=${id} data-plugin=${id}><div class="def-main">
          <b>${p.name}</b> <span class="tag">${p.kind}</span> <span class="muted small">${originLabel(p.origin)} @ ${shortSha(p.origin.sha)}</span>
          <div class="def-tools">
            ${next(p)}
            ${up?.latest && html`<button class="small" disabled=${busy === p.kind + p.id} onClick=${() => askUpdate(p)}>Update to ${shortSha(up.latest)}</button>`}
            ${up?.error && html`<span class="error small">${up.error}</span>`}
            ${updates && !up && html`<span class="muted small">Up to date</span>`}
            <button class="ghost small" onClick=${() => remove(p)}>Remove</button>
          </div></div></div>`;
      })}</div>`}

    ${made.length > 0 && html`<details><summary>Share what you made (${made.length})</summary>
      <p class="muted small">Each download is a folder that is ready for GitHub. Look through it first: it contains everything you or the assistant wrote into it, passwords too.</p>
      <ul class="plain made">${made.map((p) => html`<li key=${p.kind + p.id}><span class="grow">${p.name} <span class="tag">${p.kind}</span></span>
        <a class="linkbtn" href=${`/api/plugins/${p.kind}/${p.id}/export`} download>Download .zip</a>
        ${p.own && html`<button class="ghost small" onClick=${() => remove(p)}>Remove</button>`}</li>`)}</ul></details>`}
    </div>
  <//>
  ${asking && html`<${Warning} ...${asking} secretNames=${secretNames} onCancel=${() => setAsking(null)} onAccept=${install} />`}`;
}
