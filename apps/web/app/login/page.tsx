"use client";

import { useRouter } from "next/navigation";
import { type FormEvent, useState } from "react";

import { ApiError, api, getSession, setCsrf, type Session } from "@/lib/client";

export default function LoginPage() {
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError(null);
    try {
      const session = await api<Session>("/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: form.get("username"),
          password: form.get("password"),
          totp_code: form.get("totp_code"),
        }),
      });
      setCsrf(session.csrf_token);
      router.push("/knowledge");
    } catch (e) {
      setError(e instanceof ApiError && e.status === 401 ? "Sign-in failed." : "Sign-in unavailable.");
    } finally {
      setBusy(false);
    }
  }

  async function logout() {
    try {
      if (await getSession()) await api("/auth/logout", { method: "POST" });
    } finally {
      setCsrf(null);
      router.refresh();
    }
  }

  return (
    <main>
      <h1>Sign in</h1>
      <form onSubmit={submit} style={{ display: "grid", gap: "0.5rem", maxWidth: 320 }}>
        <label>
          Username <input name="username" autoComplete="username" required />
        </label>
        <label>
          Password <input name="password" type="password" autoComplete="current-password" required />
        </label>
        <label>
          Authenticator code{" "}
          <input name="totp_code" inputMode="numeric" pattern="\d{6}" maxLength={6} autoComplete="one-time-code" required />
        </label>
        <button type="submit" disabled={busy}>
          Sign in
        </button>
        {error && <p role="alert">{error}</p>}
      </form>
      <p>
        <button type="button" onClick={logout}>
          Sign out
        </button>
      </p>
    </main>
  );
}
