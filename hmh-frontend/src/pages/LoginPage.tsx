import { useEffect, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { authApi } from "@/api/auth";
import { TOKEN_KEY, REFRESH_TOKEN_KEY, ROLE_KEY } from "@/lib/constants";
import { useAuthContext } from "@/context/AuthContext";
import { landingForRole, safeReturnTo } from "@/routes/authNavigation";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { HMHLogo } from "@/components/HMHLogo";

/**
 * What to tell someone whose sign-in attempt threw.
 *
 * This used to be the single string "Invalid email or password." for every
 * possible failure, which is wrong in a way that costs the user their morning.
 * Three different truths all arrived as "you mistyped your password":
 *
 *   * the request got no answer at all (dropped connection, server restarting);
 *   * a 429 from the login rate limiter -- 10 attempts per minute *per IP*,
 *     shared between /login and /refresh, and the sign-in flow calls both. An
 *     office behind one NATed address therefore runs out after about five
 *     people, and every one of them was told their password was wrong;
 *   * 423 ACCOUNT_LOCKED and the 401 carrying "Account is disabled.", both of
 *     which the backend states plainly and this screen threw away.
 *
 * Only the last of those is a credential problem, and being told to retype a
 * correct password is the one instruction guaranteed to make things worse:
 * `auth_service` locks an account for thirty minutes after five genuine
 * failures, and retrying into a 429 just extends the window.
 *
 * Observed, not theorised: 13 posts to /api/v1/auth/login returned
 *   1-10  401 {"success":false,"message":"Invalid credentials.","code":"UNAUTHORIZED"}
 *   11-13 429 {"detail":"Too many requests — please try again later."}
 * The two shapes differ because HMHException has a handler that writes
 * `message` and FastAPI's own HTTPException does not, so anything reading only
 * `message` silently loses every 429. Read both keys.
 *
 * Relaying the backend's 4xx text is not a new disclosure: the same string is
 * in the HTTP response either way, so hiding it only ever misled the person
 * typing, never an attacker reading the API.
 */
export function signInFailureMessage(err: unknown): string {
  const res = (err as {
    response?: { status?: number; data?: { message?: string; detail?: string } };
  })?.response;

  // No response at all: the request never got an answer, so nothing was
  // verified. Be explicit, or they will blame the password.
  if (!res) {
    return (
      "Could not reach the server, so your password was not checked. " +
      "Check your connection and try again — this was not a wrong password."
    );
  }

  const status = res.status ?? 0;
  // HMHException writes `message`; FastAPI's HTTPException writes `detail`.
  const message = res.data?.message ?? res.data?.detail;

  if (status >= 500) {
    return (
      "The server could not complete the sign-in. Your password was not " +
      "rejected — please try again in a moment."
    );
  }

  // Too many attempts from this address. Say so, and say whose fault it is
  // not: on a shared office connection this triggers on other people's
  // sign-ins, and retyping only burns more of the same budget.
  if (status === 429) {
    return (
      "Too many sign-in attempts from this connection, so your password was " +
      "not checked. Wait a minute and try again — this was not a wrong " +
      "password, and on a shared office connection it can be caused by " +
      "other people signing in."
    );
  }

  // 423 ACCOUNT_LOCKED, and the 401 carrying "Account is disabled."
  if (message) return message;

  return "Invalid email or password.";
}

export default function LoginPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const { user: currentUser, loading: sessionLoading, refresh } = useAuthContext();
  const requestedPath = safeReturnTo(location.search);
  const [email, setEmail]       = useState("");
  const [password, setPassword] = useState("");
  const [error, setError]       = useState("");
  const [loading, setLoading]   = useState(false);

  useEffect(() => {
    if (!sessionLoading && currentUser) {
      navigate(landingForRole(currentUser.role, requestedPath), { replace: true });
    }
  }, [currentUser, navigate, requestedPath, sessionLoading]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    // Signing in and loading the session are two calls, and they fail for
    // different reasons. They used to share one catch, so a hiccup on the
    // *second* one discarded a perfectly good token and told the user their
    // password was wrong -- after which they retype a correct password and,
    // five of those later, lock themselves out for thirty minutes.
    //
    // It is also what made the browser audit specs look flaky: the login
    // returns 200 in about 0.4s, the session call occasionally does not come
    // back, no navigation happens, and `waitForURL` sits there for its full
    // thirty seconds.
    let res;
    try {
      res = await authApi.login({ email, password });
    } catch (err) {
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem(REFRESH_TOKEN_KEY);
      localStorage.removeItem(ROLE_KEY);
      setError(signInFailureMessage(err));
      setLoading(false);
      return;
    }

    localStorage.setItem(TOKEN_KEY, res.access_token);
    localStorage.setItem(REFRESH_TOKEN_KEY, res.refresh_token);

    if (res.must_reset_password) {
      const query = requestedPath ? `?returnTo=${encodeURIComponent(requestedPath)}` : "";
      navigate(`/set-password${query}`, { replace: true });
      setLoading(false);
      return;
    }

    // The token is good from here on. The role is not in the login response,
    // so the session has to be loaded to know where to land -- but a failure
    // here is a failure to *read* the session, not to authenticate, and the
    // token stays put either way.
    try {
      let user = await refresh();
      if (!user) {
        // One retry. The usual cause is a single dropped request, and asking
        // again costs one round trip against making the user sign in twice.
        user = await refresh();
      }
      if (user) {
        navigate(landingForRole(user.role, requestedPath), { replace: true });
      } else {
        setError(
          "You are signed in, but your account details could not be loaded. " +
          "Reload the page to continue — you will not need to sign in again.",
        );
      }
    } catch {
      setError(
        "You are signed in, but your account details could not be loaded. " +
        "Reload the page to continue — you will not need to sign in again.",
      );
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen flex items-center justify-center bg-background p-4">
      <div className="w-full max-w-sm animate-fade-in">
        <div className="flex flex-col items-center mb-8">
          <HMHLogo size="lg" className="mb-4" />
          <p className="text-sm text-muted-foreground mt-1">Sign in to the management portal</p>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="email">Email address</Label>
            <Input
              id="email"
              type="email"
              placeholder="admin@hmhgroup.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              autoFocus
              disabled={loading}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="password">Password</Label>
            <Input
              id="password"
              type="password"
              placeholder="••••••••"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              disabled={loading}
            />
          </div>

          {error && (
            <div className="text-sm text-destructive bg-destructive/10 border border-destructive/20 rounded-lg px-3 py-2">
              {error}
            </div>
          )}

          <Button type="submit" className="w-full" disabled={loading}>
            {loading ? "Signing in…" : "Sign in"}
          </Button>
        </form>

        <div className="mt-6 text-center">
          <Link to="/site-login" className="text-sm text-muted-foreground hover:text-primary underline underline-offset-2">
            Go to Site Dashboard →
          </Link>
        </div>
      </div>
    </div>
  );
}
