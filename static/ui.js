// Small pieces that several dialogs use.
import { h } from "preact";
import htm from "htm";

const html = htm.bind(h);

export function Modal({ title, onClose, children }) {
  return html`
    <div class="modal-backdrop" onClick=${(e) => e.target === e.currentTarget && onClose()}>
      <div class="modal framed" role="dialog" aria-label=${title}>
        <div class="modal-head"><h2>${title}</h2><button class="ghost" onClick=${onClose}>✕</button></div>
        ${children}
      </div>
    </div>`;
}

// Mirror of store.CAPABILITIES (labels shown when asking the user for permission).
export const CAPABILITY_LABELS = {
  system: "Read system stats (CPU, memory, disks, temperature)",
  ping: "Check whether URLs are reachable",
  containers: "See your containers (names, images, status, ports)",
  logs: "Read the logs of every container, which can include passwords and other private data",
  data: "Read the values your scripts publish",
  page: "Show a web page, after you approve its address",
};
export const permissionSummary = (p) => [
  ...(p.hosts || []),
  ...(p.secrets || []).map((s) => "secret " + s),
  ...(p.capabilities || []).map((c) => (CAPABILITY_LABELS[c] || c).toLowerCase()),
].join(", ");

// The address of a web page a widget wants to show, or an error if it can't be shown.
export function pageUrl(value) {
  const url = new URL(value);
  if (!["http:", "https:"].includes(url.protocol)) throw new Error("only http(s) pages can be shown");
  if (url.username || url.password) throw new Error("the address can't contain a password");
  // With our own origin the page could take over the dashboard.
  if (url.host === location.host) throw new Error("LabCanvas can't show itself");
  if (location.protocol === "https:" && url.protocol === "http:") throw new Error("browsers don't show http pages inside an https dashboard");
  return url.href;
}

export function Permissions({ perms, secretNames }) {
  const { hosts = [], secrets = [], capabilities = [], devices = [] } = perms || {};
  if (!hosts.length && !secrets.length && !capabilities.length && !devices.length) return html`<div class="perm muted">No network access</div>`;
  return html`<div class="perm">
    ${capabilities.map((c) => html`<div>${CAPABILITY_LABELS[c] || c}</div>`)}
    ${hosts.length > 0 && html`<div>Can contact: ${hosts.map((x) => html`<code>${x}</code> `)}</div>`}
    ${devices.length > 0 && html`<div>Can control the hardware: ${devices.map((x) => html`<code>${x}</code> `)}</div>`}
    ${secrets.length > 0 && html`<div>Can use secrets: ${secrets.map((s) => html`
      <code class=${secretNames.includes(s) ? "" : "unset"} title=${secretNames.includes(s) ? "set" : "not set"}>${s}</code> `)}</div>`}
  </div>`;
}

export const shortSha = (sha) => (sha || "").slice(0, 7);
export const originLabel = (o) => (o ? `${o.owner}/${o.repo}${o.path ? "/" + o.path : ""}` : "");

export function DefMeta({ d }) {
  const bits = [d.version && `v${d.version}`, d.author && `by ${d.author}`].filter(Boolean);
  return html`${d.source === "ai" && html`<span class="tag">made by AI</span>`}
    ${d.source === "installed" && html`<span class="tag" title=${"Installed from " + originLabel(d.origin) + " @ " + shortSha(d.origin?.sha)}>
      ${originLabel(d.origin)} @ ${shortSha(d.origin?.sha)}</span>`}
    ${bits.length > 0 && html`<span class="muted small"> ${bits.join(" · ")}</span>`}`;
}
