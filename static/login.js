// Login screen, first-run password setup and the account dialog.
import { h } from "preact";
import { useState, useEffect } from "preact/hooks";
import htm from "htm";
import { api } from "/api.js";

const html = htm.bind(h);
const MIN = 10; // auth.MIN_PASSWORD

/** Shows the login until there is a session, then page(auth). */
export function Gate({ page }) {
  const [auth, setAuth] = useState(null);
  const [err, setErr] = useState(null);
  const check = () => api("/auth/status").then((a) => { setErr(null); setAuth(a); }).catch((e) => setErr(e.message));
  useEffect(() => {
    check();
    addEventListener("labcanvas:signed-out", check);
    return () => removeEventListener("labcanvas:signed-out", check);
  }, []);
  if (!auth) return err && html`<div class="login"><div class="login-card framed"><p class="error">${err}</p>
    <button onClick=${check}>Try again</button></div></div>`;
  return auth.logged_in ? page(auth) : html`<${Login} setup=${auth.setup_needed} onDone=${check} />`;
}

function Login({ setup, onDone }) {
  const [password, setPassword] = useState("");
  const [repeat, setRepeat] = useState("");
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    if (setup && password !== repeat) return setErr("The two passwords are different.");
    setBusy(true); setErr(null);
    try { await api(setup ? "/auth/setup" : "/auth/login", "POST", { password }); await onDone(); }
    catch (x) { setErr(x.message); setBusy(false); }
  };
  return html`<div class="login"><form class="login-card framed" onSubmit=${submit}>
    <h1>Lab<span>Canvas</span></h1>
    ${setup && html`<p class="muted small">Choose a password for this dashboard. At least ${MIN} characters; a few unrelated words work well.</p>`}
    <input type="text" name="username" autocomplete="username" value="labcanvas" hidden readonly />
    <label>${setup ? "New password" : "Password"}
      <input type="password" name="password" required autofocus minlength=${setup ? MIN : undefined}
        autocomplete=${setup ? "new-password" : "current-password"} value=${password}
        onInput=${(e) => setPassword(e.currentTarget.value)} /></label>
    ${setup && html`<label>Repeat password
      <input type="password" name="repeat" required autocomplete="new-password" value=${repeat}
        onInput=${(e) => setRepeat(e.currentTarget.value)} /></label>`}
    ${err && html`<div class="error small" role="alert">${err}</div>`}
    <button type="submit" disabled=${busy}>${setup ? "Set password" : "Sign in"}</button>
  </form></div>`;
}

export function Account({ managed }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [msg, setMsg] = useState(null); // {ok, text}
  const change = async (e) => {
    e.preventDefault();
    try {
      await api("/auth/password", "POST", { current, new: next });
      setCurrent(""); setNext("");
      setMsg({ ok: true, text: "Password changed. Every other device has been signed out." });
    } catch (x) { setMsg({ ok: false, text: x.message }); }
  };
  const signOut = async () => { await api("/auth/logout", "POST"); dispatchEvent(new Event("labcanvas:signed-out")); };
  return html`<div class="account">
    ${managed
      ? html`<p class="muted small">The password is set by <code>LABCANVAS_PASSWORD</code> on the server.</p>`
      : html`<form class="account" onSubmit=${change}>
          <label>Current password<input type="password" required autocomplete="current-password" value=${current}
            onInput=${(e) => setCurrent(e.currentTarget.value)} /></label>
          <label>New password<input type="password" required minlength=${MIN} autocomplete="new-password" value=${next}
            onInput=${(e) => setNext(e.currentTarget.value)} /></label>
          ${msg && html`<div class=${"small " + (msg.ok ? "muted" : "error")} role="status">${msg.text}</div>`}
          <button type="submit">Change password</button>
        </form>`}
    <button class="ghost" onClick=${signOut}>Sign out on this device</button>
  </div>`;
}
