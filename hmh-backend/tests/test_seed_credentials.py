"""
The seed scripts must not carry, print or reset credentials by accident.

What went wrong, and what these tests pin
-----------------------------------------
Three seed scripts held an administrator password as a string literal and
printed it when they ran, and `main.py` runs one of them on startup whenever
`RUN_STARTUP_SEED=true`. So enabling that flag against a live database replaced
the real administrator password with a published one and wrote it into the
deployment log.

The literals are gone, but a literal is easy to reintroduce -- the next person
who wants a quick local login will add one back, and nothing would notice. So
these tests read the scripts as text and fail on the shapes that caused the
problem, as well as exercising the helper that replaced them.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
SCRIPTS = BACKEND / "scripts"
sys.path.insert(0, str(SCRIPTS))

from _seed_credentials import (  # noqa: E402
    looks_like_production, report_credentials, resolve_password,
)

# Every script that can create or alter a login.
CREDENTIAL_SCRIPTS = [
    "seed_owner.py",
    "create_admin.py",
    "create_readonly_owner.py",
    "seed_hmh_connected_demo.py",
]


@pytest.fixture
def clean_env(monkeypatch):
    """A neutral environment: no APP_ENV, no database, no seed passwords."""
    for key in list(os.environ):
        if key.startswith("HMH_SEED_") or key in {"APP_ENV", "DATABASE_URL",
                                                  "TEST_DATABASE_URL"}:
            monkeypatch.delenv(key, raising=False)
    return monkeypatch


# ---- the helper --------------------------------------------------------------

def test_a_supplied_password_is_returned_unchanged(clean_env):
    clean_env.setenv("HMH_SEED_OWNER_PASSWORD", "a-password-the-operator-chose")
    password, generated = resolve_password("HMH_SEED_OWNER_PASSWORD")
    assert password == "a-password-the-operator-chose"
    assert generated is False, "a supplied password must not be reported as generated"


def test_an_absent_password_is_generated_and_long(clean_env):
    password, generated = resolve_password("HMH_SEED_OWNER_PASSWORD")
    assert generated is True
    # token_urlsafe(24) is 32 characters of base64url. The exact length is not
    # the property worth pinning; being long enough that nobody guesses it is.
    assert len(password) >= 24
    other, _ = resolve_password("HMH_SEED_OWNER_PASSWORD")
    assert other != password, "a generated password must differ between runs"


def test_a_short_supplied_password_is_refused(clean_env):
    clean_env.setenv("HMH_SEED_OWNER_PASSWORD", "short")
    with pytest.raises(SystemExit) as exc:
        resolve_password("HMH_SEED_OWNER_PASSWORD")
    assert "8 characters" in str(exc.value)


def test_a_generated_password_is_written_to_a_file_and_never_printed(
    clean_env, tmp_path, capsys
):
    target = tmp_path / "creds"
    clean_env.setenv("HMH_SEED_CREDENTIAL_FILE", str(target))
    report_credentials("owner", "admin@example.com", "the-generated-secret", True)
    out = capsys.readouterr().out
    assert "the-generated-secret" not in out, "the password reached stdout"
    assert str(target) in out, "the operator was not told where to find it"
    assert "the-generated-secret" in target.read_text(encoding="utf-8")


def test_a_supplied_password_is_not_written_anywhere(clean_env, tmp_path, capsys):
    target = tmp_path / "creds"
    clean_env.setenv("HMH_SEED_CREDENTIAL_FILE", str(target))
    report_credentials("owner", "admin@example.com", "operator-chosen-value", False)
    out = capsys.readouterr().out
    assert "operator-chosen-value" not in out
    assert not target.exists(), "a password the operator already knows is not stored"


# ---- where a seeder may run -------------------------------------------------

@pytest.mark.parametrize("app_env", ["production", "PROD", "Live"])
def test_a_production_app_env_is_production(clean_env, app_env):
    clean_env.setenv("APP_ENV", app_env)
    is_prod, why = looks_like_production()
    assert is_prod and "APP_ENV" in why


def test_a_remote_database_is_production_even_without_app_env(clean_env):
    """
    The case that actually happens: a developer with a copy of the production
    URL in their shell and APP_ENV unset.
    """
    clean_env.setenv("DATABASE_URL",
                     "postgresql+psycopg2://u:p@db.example.com:5432/hmh")
    is_prod, why = looks_like_production()
    assert is_prod and "not local" in why


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "host.docker.internal"])
def test_a_local_database_is_not_production(clean_env, host):
    clean_env.setenv("DATABASE_URL", f"postgresql+psycopg2://u:p@{host}:5432/hmh")
    is_prod, _ = looks_like_production()
    assert not is_prod


def test_an_unparseable_database_url_is_treated_as_production(clean_env):
    """Not knowing where it points is not evidence that it points somewhere safe."""
    clean_env.setenv("DATABASE_URL", "postgresql://[not-a-url")
    is_prod, _ = looks_like_production()
    assert is_prod


# ---- the scripts themselves -------------------------------------------------

@pytest.mark.parametrize("script", CREDENTIAL_SCRIPTS)
def test_no_seed_script_carries_a_password_literal(script):
    """
    The regression that matters. A password literal is an assignment to a
    password-shaped name whose value is a quoted string -- which is exactly
    how all three of these started.
    """
    text = (SCRIPTS / script).read_text(encoding="utf-8")
    literal = re.compile(
        r"(?im)^\s*_?(?:password|passwd|pwd)\w*\s*=\s*[\"'][^\"']{4,}[\"']"
    )
    found = [
        m.group(0).strip() for m in literal.finditer(text)
        # `_PASSWORD_ENV = "HMH_SEED_OWNER_PASSWORD"` names the variable the
        # password comes *from*. Naming it is the fix, not the defect.
        if "HMH_SEED_" not in m.group(0)
    ]
    assert not found, f"{script} assigns a password literal: {found}"


@pytest.mark.parametrize("script", CREDENTIAL_SCRIPTS)
def test_no_seed_script_prints_a_password_variable(script):
    text = (SCRIPTS / script).read_text(encoding="utf-8")
    # The defect was printing the *value*, so look for a password-shaped name
    # being interpolated or concatenated into the output -- not for the word
    # "password" appearing in a message, which is ordinary and useful.
    emitted = re.compile(
        r"print\s*\([^)]*?"
        r"(?:\{\s*_?(?:password|passwd|pwd)\w*\s*[}:!]"
        r"|[,+]\s*_?(?:PASSWORD|password|passwd|pwd)\w*\s*[,)]"
        r"|%\s*_?(?:PASSWORD|password|passwd|pwd)\w*)",
        re.IGNORECASE,
    )
    offenders = [
        line.strip() for line in text.splitlines()
        if emitted.search(line) and "HMH_SEED_" not in line
    ]
    assert not offenders, f"{script} prints a password: {offenders}"


@pytest.mark.parametrize("script", CREDENTIAL_SCRIPTS)
def test_every_seed_script_refuses_a_production_environment(script):
    """
    Run it for real, with APP_ENV=production and a remote-looking database.
    The refusal must come from the guard, before the application package is
    imported -- a broken production config must not be able to hide it.
    """
    env = {
        **{k: v for k, v in os.environ.items()
           if not k.startswith("HMH_SEED_") and k not in {"APP_ENV", "DATABASE_URL"}},
        "APP_ENV": "production",
        "DATABASE_URL": "postgresql+psycopg2://u:p@db.example.com:5432/hmh",
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / script)],
        capture_output=True, text=True, timeout=120, cwd=str(BACKEND), env=env,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, f"{script} did not refuse"
    assert "refusing to run" in combined, combined[:500]
    assert "Traceback" not in combined, (
        f"{script} refused only by crashing, which means the guard ran too late:\n"
        f"{combined[:500]}"
    )


# ── The production signing secret ───────────────────────────────────────────

class TestProductionSigningSecret:
    """
    Production must not sign tokens with a secret published in this repository.

    The 32-character minimum never caught this. The development default is
    **59 characters**, so a deploy that simply never set SECRET_KEY passed the
    length check and booted, signing every access and refresh token with a
    value anybody reading the repository could copy -- enough to mint a token
    for any user, including an owner. Nothing anywhere noticed.

    Development, test and staging stay exempt so local defaults remain
    convenient, and CI sets APP_ENV=test deliberately.
    """

    def _settings(self, **overrides):
        """Build Settings directly, bypassing the module-level cached instance."""
        from app.core.config import Settings

        values = {
            "APP_ENV": "production",
            "SECRET_KEY": "x7Qm2Lp9Zt4Rv8Ns1Yd6Bg3Wk5Hj0Fc2Ae8Uo4Ip7Tr",
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_KEY": "service-key-for-this-test-only",
            "FRONTEND_BASE_URL": "https://app.example.com",
        }
        values.update(overrides)
        return Settings(**values)

    def test_a_real_secret_is_accepted_in_production(self):
        """The guard must not block a legitimate deploy."""
        settings = self._settings()
        assert settings.is_production

    def test_the_committed_development_default_is_refused_in_production(self):
        import pytest

        from app.core.config import _DEV_SECRET_KEY_DEFAULT

        # The premise, executable rather than asserted in a comment: this value
        # passes the length check, which is why the length check was not enough.
        assert len(_DEV_SECRET_KEY_DEFAULT) >= 32

        with pytest.raises(Exception) as exc:
            self._settings(SECRET_KEY=_DEV_SECRET_KEY_DEFAULT)
        assert "development placeholder" in str(exc.value)

    def test_the_development_default_is_still_fine_in_development(self):
        from app.core.config import _DEV_SECRET_KEY_DEFAULT

        settings = self._settings(
            APP_ENV="development",
            SECRET_KEY=_DEV_SECRET_KEY_DEFAULT,
            SUPABASE_URL="",
            SUPABASE_SERVICE_KEY="",
            FRONTEND_BASE_URL="",
        )
        assert not settings.is_production

    def test_placeholder_shapes_are_refused_in_production(self):
        """
        The realistic mistake is editing the default rather than replacing it,
        so substrings are matched and not just the exact value.
        """
        import pytest

        for placeholder in (
            "changeme_changeme_changeme_changeme_changeme",
            "my-dev_secret-but-longer-than-thirty-two-chars",
            "PLACEHOLDER-secret-value-long-enough-to-pass-length",
            "your-secret-key-goes-right-here-and-is-long",
        ):
            with pytest.raises(Exception) as exc:
                self._settings(SECRET_KEY=placeholder)
            assert "development placeholder" in str(exc.value), placeholder

    def test_a_repeated_character_is_not_a_secret(self):
        """Passes any length check and carries no entropy."""
        import pytest

        with pytest.raises(Exception) as exc:
            self._settings(SECRET_KEY="a" * 64)
        assert "too little variety" in str(exc.value)

    def test_a_short_secret_is_still_refused(self):
        """The original rule must survive the new one."""
        import pytest

        with pytest.raises(Exception) as exc:
            self._settings(SECRET_KEY="short")
        assert "at least 32 characters" in str(exc.value)
