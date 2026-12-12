import assert from "node:assert/strict";
import { test } from "node:test";

import { checkPasswordChange, MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, passwordChangeFailure } from "./account.ts";

const good = {
  current: "old password here",
  next: "a brand new passphrase",
  confirm: "a brand new passphrase",
  totp: " 123 456 ",
};

test("a valid form becomes the API body, with the code normalised", () => {
  assert.deepEqual(checkPasswordChange(good), {
    ok: true,
    body: { current_password: good.current, new_password: good.next, totp_code: "123456" },
  });
});

test("each problem is caught before the API is called", () => {
  const short = "x".repeat(MIN_PASSWORD_LENGTH - 1);
  const long = "x".repeat(MAX_PASSWORD_LENGTH + 1);
  const cases: [Partial<typeof good>, RegExp][] = [
    [{ current: "" }, /current password/],
    [{ next: short, confirm: short }, /at least 12/],
    [{ next: long, confirm: long }, /at most 256/],
    [{ confirm: "something else entirely" }, /do not match/],
    [{ next: good.current, confirm: good.current }, /differ/],
    [{ totp: "12345" }, /6-digit/],
  ];
  for (const [change, pattern] of cases) {
    const result = checkPasswordChange({ ...good, ...change });
    assert.equal(result.ok, false, JSON.stringify(change));
    if (!result.ok) assert.match(result.error, pattern);
  }
});

test("a password at the length limits is accepted", () => {
  for (const pw of ["y".repeat(MIN_PASSWORD_LENGTH), "y".repeat(MAX_PASSWORD_LENGTH)]) {
    assert.equal(checkPasswordChange({ ...good, next: pw, confirm: pw }).ok, true);
  }
});

test("refusals are explained without guessing", () => {
  assert.match(passwordChangeFailure(403, "re-authentication failed"), /Nothing was changed/);
  assert.match(passwordChangeFailure(422, "password must be at least 12 characters"), /at least 12/);
  assert.equal(passwordChangeFailure(422, "invalid input"), "The form was incomplete.");
  assert.match(passwordChangeFailure(401, ""), /not signed in/);
  assert.match(passwordChangeFailure(503, ""), /Try again later/);
});
