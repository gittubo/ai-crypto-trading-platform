// Owner account: the checks the password-change form runs before it calls the API.
// The API applies the same policy (services/api/app/auth/service.py); this only spares a
// round trip and gives clearer messages. Nothing here stores or logs a password.

import { parseTotp } from "./risk.ts";

// Kept in step with MIN_PASSWORD_LENGTH / MAX_PASSWORD_LENGTH in the API.
export const MIN_PASSWORD_LENGTH = 12;
export const MAX_PASSWORD_LENGTH = 256;

export type PasswordChangeFields = {
  current: string;
  next: string;
  confirm: string;
  totp: string;
};

export type PasswordChangeBody = {
  current_password: string;
  new_password: string;
  totp_code: string;
};

/** The request body, or the first problem with what was typed. */
export function checkPasswordChange(
  fields: PasswordChangeFields,
): { ok: true; body: PasswordChangeBody } | { ok: false; error: string } {
  if (!fields.current) return { ok: false, error: "Enter your current password." };
  if (fields.next.length < MIN_PASSWORD_LENGTH)
    return { ok: false, error: `The new password must be at least ${MIN_PASSWORD_LENGTH} characters.` };
  if (fields.next.length > MAX_PASSWORD_LENGTH)
    return { ok: false, error: `The new password must be at most ${MAX_PASSWORD_LENGTH} characters.` };
  if (fields.next !== fields.confirm) return { ok: false, error: "The new passwords do not match." };
  if (fields.next === fields.current)
    return { ok: false, error: "The new password must differ from the current one." };
  const code = parseTotp(fields.totp);
  if (code === null) return { ok: false, error: "Enter the 6-digit code from your authenticator." };
  return { ok: true, body: { current_password: fields.current, new_password: fields.next, totp_code: code } };
}

/** What to tell the owner when the API refuses. */
export function passwordChangeFailure(status: number, detail: string): string {
  if (status === 401) return "You are not signed in.";
  if (status === 403) return "Your current password or code was not accepted. Nothing was changed.";
  if (status === 422) return detail === "invalid input" ? "The form was incomplete." : `Not changed: ${detail}.`;
  return "The password could not be changed. Try again later.";
}
