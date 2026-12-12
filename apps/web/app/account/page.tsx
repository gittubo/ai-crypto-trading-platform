"use client";

import { type FormEvent, useEffect, useState } from "react";

import { checkPasswordChange, MIN_PASSWORD_LENGTH, passwordChangeFailure } from "@/lib/account";
import { ApiError, api, getSession, type Session } from "@/lib/client";

// The owner changes their password here. The fields are cleared on every submit, so no
// password stays in the page after it has been sent or refused.
export default function AccountPage() {
  const [session, setSession] = useState<Session | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ kind: "ok" | "error"; text: string } | null>(null);

  useEffect(() => {
    getSession()
      .then(setSession)
      .catch(() => setSession(null));
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const checked = checkPasswordChange({
      current: String(form.get("current") ?? ""),
      next: String(form.get("next") ?? ""),
      confirm: String(form.get("confirm") ?? ""),
      totp: String(form.get("totp") ?? ""),
    });
    element.reset();
    if (!checked.ok) {
      setMessage({ kind: "error", text: checked.error });
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      await api("/auth/password", { method: "POST", body: JSON.stringify(checked.body) });
      setMessage({ kind: "ok", text: "Password changed. Every other session has been signed out." });
    } catch (e) {
      setMessage({
        kind: "error",
        text: e instanceof ApiError ? passwordChangeFailure(e.status, e.message) : passwordChangeFailure(0, ""),
      });
    } finally {
      setBusy(false);
    }
  }

  if (session === undefined) return <main>Loading…</main>;
  if (session === null || session.kind !== "owner")
    return (
      <main>
        <h1>Account</h1>
        <p>Sign in as the owner to change the password.</p>
      </main>
    );

  return (
    <main>
      <h1>Account</h1>
      <p>Signed in as {session.principal}.</p>
      <h2>Change password</h2>
      <p>
        At least {MIN_PASSWORD_LENGTH} characters. You need your current password and a fresh code from your
        authenticator. Every other session is signed out; this one stays.
      </p>
      <form onSubmit={submit} style={{ display: "grid", gap: "0.5rem", maxWidth: 360 }}>
        <label>
          Current password <input name="current" type="password" autoComplete="current-password" required />
        </label>
        <label>
          New password{" "}
          <input name="next" type="password" autoComplete="new-password" minLength={MIN_PASSWORD_LENGTH} required />
        </label>
        <label>
          Repeat new password <input name="confirm" type="password" autoComplete="new-password" required />
        </label>
        <label>
          Authenticator code{" "}
          <input name="totp" inputMode="numeric" maxLength={7} autoComplete="one-time-code" required />
        </label>
        <button type="submit" disabled={busy}>
          Change password
        </button>
        {message && <p role={message.kind === "error" ? "alert" : "status"}>{message.text}</p>}
      </form>
    </main>
  );
}
