/**
 * What the sign-in screen tells someone when the attempt fails.
 *
 * Written against a defect found in the browser audit suite, which is the
 * only reason it was found at all. Two of thirty-six sign-ins in one run
 * reported "Invalid email or password." while the password in the box was
 * correct -- it is printed in the Playwright failure snapshot, and the
 * account's own `failed_login_attempts` was 0 with `locked_until` NULL, so it
 * was neither a wrong password nor a lockout. `authApi.login` had thrown
 * without a response at all, and every throw was reported as a bad password.
 *
 * Why that is worth a test rather than a shrug: `auth_service` locks an
 * account for thirty minutes after five failed attempts. Telling someone
 * their correct password is wrong is the one message guaranteed to make them
 * retype it, so the UI was converting a dropped request into a half-hour
 * lockout. The same reasoning was already written out for the session call in
 * LoginPage.tsx and had simply never been applied to the login call.
 *
 * The rule these pin down: never say "wrong password" unless the server
 * actually said so.
 */

import { describe, expect, it } from "vitest";
import { signInFailureMessage } from "./LoginPage";

/** An axios rejection with no response -- the request got no answer. */
const noResponse = Object.assign(new Error("Network Error"), { response: undefined });

const withStatus = (status: number, message?: string) => ({
  response: { status, data: message === undefined ? {} : { message } },
});

/**
 * The two body shapes the backend actually produces, copied from a live run
 * against /api/v1/auth/login rather than guessed:
 *
 *   401 {"success":false,"message":"Invalid credentials.","code":"UNAUTHORIZED"}
 *   429 {"detail":"Too many requests — please try again later."}
 *
 * HMHException has a handler that writes `message`; FastAPI's own
 * HTTPException writes `detail`. Reading only one of them loses the other
 * entirely, which is the defect this file exists for.
 */
const realUnauthorised = {
  response: {
    status: 401,
    data: { success: false, message: "Invalid credentials.", code: "UNAUTHORIZED" },
  },
};
const realRateLimited = {
  response: {
    status: 429,
    data: { detail: "Too many requests — please try again later." },
  },
};

describe("signInFailureMessage", () => {
  it("does not blame the password when the request never got an answer", () => {
    const msg = signInFailureMessage(noResponse);
    // The load-bearing part: it must deny that this was a password problem,
    // because that denial is what stops the user burning their five attempts.
    expect(msg).toMatch(/not checked/i);
    expect(msg).toMatch(/not a wrong password/i);
    expect(msg).not.toMatch(/^Invalid email or password\.$/);
  });

  it("does not blame the password on a server error either", () => {
    for (const status of [500, 502, 503]) {
      const msg = signInFailureMessage(withStatus(status));
      expect(msg, `status ${status}`).toMatch(/not rejected/i);
      expect(msg, `status ${status}`).not.toMatch(/Invalid email or password/);
    }
  });

  it("says the password was wrong when, and only when, the server did", () => {
    expect(signInFailureMessage(withStatus(401))).toBe("Invalid email or password.");
  });

  it("relays the lockout instead of hiding it behind a password error", () => {
    // 423 ACCOUNT_LOCKED. Showing "Invalid email or password." here is what
    // makes someone keep trying during the thirty minutes they must wait.
    const msg = signInFailureMessage(
      withStatus(423, "Account is locked until 2026-12-04 09:30 UTC."),
    );
    expect(msg).toContain("locked until");
    expect(msg).toContain("09:30");
  });

  it("relays a disabled account rather than calling it a typo", () => {
    expect(signInFailureMessage(withStatus(401, "Account is disabled."))).toBe(
      "Account is disabled.",
    );
  });

  it("falls back to the password message for a 401 carrying no message", () => {
    // The backend's own wrong-password case is a bare 401 with
    // "Invalid credentials."; a 401 with nothing readable still has to say
    // something, and the password is the right guess for a bare 401.
    expect(signInFailureMessage(withStatus(401))).toBe("Invalid email or password.");
  });

  it("does not blame the password when the rate limiter refused the attempt", () => {
    // The 429 body has no `message` key, so a helper reading only `message`
    // falls through to the password error -- which is exactly what the browser
    // audit suite caught: cases failing with "Invalid email or password."
    // on screen while the correct password sat in the box.
    const msg = signInFailureMessage(realRateLimited);
    expect(msg).toMatch(/too many sign-in attempts/i);
    expect(msg).toMatch(/not checked/i);
    expect(msg).toMatch(/not a wrong password/i);
    expect(msg).not.toMatch(/^Invalid email or password\.$/);
  });

  it("warns that a shared connection can cause the 429", () => {
    // 10/minute is per IP and shared with /refresh, and signing in uses both.
    // Behind one office address that runs out after about five people, so the
    // message has to account for a failure somebody else caused.
    expect(signInFailureMessage(realRateLimited)).toMatch(/shared office connection/i);
  });

  it("reads a `detail` body as well as a `message` body", () => {
    // Any 4xx that comes from FastAPI's HTTPException rather than
    // HMHException arrives as `detail`. Losing it means losing the reason.
    const msg = signInFailureMessage({
      response: { status: 403, data: { detail: "Sign-in is disabled for this account." } },
    });
    expect(msg).toBe("Sign-in is disabled for this account.");
  });

  it("relays the real 401 body the backend sends", () => {
    // Observed shape, not invented: the wrong-password case does carry a
    // message, so it is relayed rather than replaced.
    expect(signInFailureMessage(realUnauthorised)).toBe("Invalid credentials.");
  });

  it("survives a throw that is not an axios error at all", () => {
    // A TypeError from somewhere in the client must not crash the handler and
    // leave the form with no message.
    for (const thrown of [new TypeError("boom"), "a string", null, undefined, {}]) {
      expect(typeof signInFailureMessage(thrown)).toBe("string");
      expect(signInFailureMessage(thrown).length).toBeGreaterThan(0);
    }
  });
});
