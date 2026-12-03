"""The login rate limiter, and the shape of what it returns.

Two defects are pinned here, both found while chasing browser-audit cases that
failed with "Invalid email or password." on screen while the correct password
sat in the box.

1. `settings.AUTH_RATE_LIMIT_PER_MINUTE` was declared in config and read by
   nothing -- the window was a hardcoded 10. Setting it in the Render
   dashboard did nothing while looking entirely applied, which is the worst
   kind of configuration to leave behind.

2. The 429 body is `{"detail": ...}`, not `{"message": ...}`, because it comes
   from FastAPI's own HTTPException rather than from HMHException's handler.
   The sign-in screen read only `message`, so every 429 fell through to its
   "Invalid email or password." fallback and told people with correct
   passwords that they had mistyped. The frontend now reads both keys, and
   that fix is only correct for as long as this shape holds -- hence a test
   on the shape itself, not just the status code.

Why this file exists at all: `login_rate_limit` disables itself whenever
`PYTEST_CURRENT_TEST` is set, which is every test in this suite. That is
deliberate and stays -- but it also meant nothing anywhere exercised the
limiter, so both defects were invisible to the whole test suite. These tests
re-enable it explicitly for the few cases that need it.
"""

import pytest
from fastapi import HTTPException

from app.core import rate_limit
from app.core.config import settings


class TestTheWindowItself:
    def test_the_window_refuses_the_call_after_its_budget(self):
        window = rate_limit._SlidingWindow(max_calls=3, window_seconds=60)
        for i in range(3):
            window.check("probe")  # must not raise
        with pytest.raises(HTTPException) as exc:
            window.check("probe")
        assert exc.value.status_code == 429

    def test_budgets_are_per_key_so_one_address_cannot_lock_out_another(self):
        window = rate_limit._SlidingWindow(max_calls=1, window_seconds=60)
        window.check("ip-a")
        window.check("ip-b")  # a different key has its own budget
        with pytest.raises(HTTPException):
            window.check("ip-a")

    def test_it_sends_retry_after_so_a_client_can_wait_the_right_amount(self):
        window = rate_limit._SlidingWindow(max_calls=1, window_seconds=60)
        window.check("probe")
        with pytest.raises(HTTPException) as exc:
            window.check("probe")
        assert exc.value.headers.get("Retry-After") == "60"


class TestTheSettingIsActuallyRead:
    def test_the_login_window_is_built_from_the_setting(self):
        # The regression guard for the dead setting: these two numbers were
        # unrelated, and nothing noticed.
        assert rate_limit._login_window._max == settings.AUTH_RATE_LIMIT_PER_MINUTE

    def test_the_default_is_the_value_that_was_hardcoded(self):
        # Wiring the setting up must not change any existing deployment, so
        # the default has to stay at the 10 that was compiled in before.
        assert settings.model_fields["AUTH_RATE_LIMIT_PER_MINUTE"].default == 10


class TestWhatTheEndpointReturns:
    """The contract the sign-in screen reads."""

    def _enable_limiter(self, monkeypatch):
        # The limiter is off under pytest by design. Turn it on just here.
        monkeypatch.setattr(rate_limit, "_in_test", lambda: False)

    @pytest.fixture(autouse=True)
    def _fresh_window(self, monkeypatch):
        # Never reuse the process-wide window: it would leak counted calls
        # into whatever test ran next.
        monkeypatch.setattr(
            rate_limit, "_login_window", rate_limit._SlidingWindow(2, 60)
        )

    def test_the_budget_is_spent_by_login_and_refresh_together(
        self, client, monkeypatch
    ):
        # Both endpoints share one window, and a sign-in calls both, so one
        # person costs two. This is why a NATed office exhausts it so fast,
        # and it is a deliberate property worth stating.
        self._enable_limiter(monkeypatch)
        body = {"email": "nobody@example.invalid", "password": "wrong"}
        first = client.post("/api/v1/auth/login", json=body)
        second = client.post("/api/v1/auth/refresh", json={"refresh_token": "x"})
        assert first.status_code != 429
        assert second.status_code != 429
        # Budget of 2 is now gone, from two *different* endpoints.
        third = client.post("/api/v1/auth/login", json=body)
        assert third.status_code == 429

    def test_the_429_body_carries_detail_and_not_message(
        self, client, monkeypatch
    ):
        self._enable_limiter(monkeypatch)
        body = {"email": "nobody@example.invalid", "password": "wrong"}
        for _ in range(2):
            client.post("/api/v1/auth/login", json=body)
        refused = client.post("/api/v1/auth/login", json=body)

        assert refused.status_code == 429
        payload = refused.json()
        # This is the exact assertion the frontend fix rests on. If a future
        # change routes this through HMHException, `detail` disappears and the
        # sign-in screen silently goes back to blaming the password -- so this
        # failing is a real signal, not a chore.
        assert "detail" in payload
        assert "message" not in payload
        assert "Too many requests" in payload["detail"]
        assert refused.headers.get("Retry-After") == "60"

    def test_a_genuine_rejection_still_carries_message(self, client, monkeypatch):
        # The other half of the contract: a real credential failure comes from
        # HMHException and does have `message`, so the screen can relay it.
        self._enable_limiter(monkeypatch)
        refused = client.post(
            "/api/v1/auth/login",
            json={"email": "nobody@example.invalid", "password": "wrong"},
        )
        assert refused.status_code == 401
        payload = refused.json()
        assert payload["message"] == "Invalid credentials."
        assert payload["code"] == "UNAUTHORIZED"

    def test_the_limiter_stays_off_for_the_rest_of_the_suite(self, client):
        # Without the monkeypatch the limiter must remain disabled, or every
        # test file that logs in repeatedly would start failing at its
        # eleventh login for reasons having nothing to do with its subject.
        body = {"email": "nobody@example.invalid", "password": "wrong"}
        for _ in range(12):
            r = client.post("/api/v1/auth/login", json=body)
            assert r.status_code == 401, r.text
