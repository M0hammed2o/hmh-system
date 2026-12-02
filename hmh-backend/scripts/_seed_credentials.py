"""
Where a seed script gets a password from, and where it may not run.

Why this module exists
----------------------
Three seed scripts carried an administrator password as a string literal, and
each printed it to standard output when it ran. Two consequences, both real:

  * The literal is in this repository's history, so it is readable by anybody
    who can read the repository, for as long as the history exists.
  * `main.py` runs `seed_owner.py` on startup when `RUN_STARTUP_SEED=true`, and
    that script *reset* an existing account's password. So enabling that flag
    against a live database replaces the real administrator password with the
    published one and writes it into the deployment log.

The fix is not a different literal. It is that a password must come from the
environment of the person running the script, that a generated one is never
printed, and that a script which can reset an administrator's credentials
refuses to run against anything that looks like production unless it is told
the password explicitly.

How a caller uses it
--------------------
    from _seed_credentials import resolve_password, refuse_in_production

    refuse_in_production("seed_owner.py")
    password, generated = resolve_password("HMH_SEED_OWNER_PASSWORD")
    ...
    report_credentials("owner", email, password, generated)

`resolve_password` returns the environment's value when one is set. When none
is set it generates one -- which is safe only because `refuse_in_production`
has already established this is not production, and because the caller is
expected to set `must_reset_password` on an account whose password was
generated.

Nothing here prints a password. `report_credentials` writes it to a file whose
path it prints, so the value lands somewhere the operator chooses rather than
in a terminal that scrolls into a CI log.
"""

import os
import secrets
import stat
import sys
from urllib.parse import urlparse

# Hosts that cannot be production. Anything else is treated as production
# unless the caller is given an explicit password, because being wrong in that
# direction costs an administrator's credentials.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal", ""}

CREDENTIAL_FILE_ENV = "HMH_SEED_CREDENTIAL_FILE"
_DEFAULT_CREDENTIAL_FILE = ".seed-credentials"


def _database_host() -> str:
    url = os.getenv("DATABASE_URL") or os.getenv("TEST_DATABASE_URL") or ""
    if not url:
        return ""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        # An unparseable URL is not evidence that the target is local.
        return "unparseable"


def looks_like_production() -> tuple[bool, str]:
    """
    Return (verdict, why). Two independent signals, either of which is enough.

    `APP_ENV` is the declared answer and `DATABASE_URL`'s host is the
    observable one. They disagree more often than you would think -- a
    developer with a copy of the production URL in their shell has APP_ENV
    unset -- so neither alone is trusted.
    """
    app_env = (os.getenv("APP_ENV") or "").strip().lower()
    if app_env in {"production", "prod", "live"}:
        return True, f"APP_ENV={app_env}"
    host = _database_host()
    if host not in _LOCAL_HOSTS:
        return True, f"DATABASE_URL points at {host!r}, which is not local"
    return False, "APP_ENV is not production and the database is local"


def refuse_in_production(script_name: str, *, allow_with_explicit_password: bool = True) -> None:
    """
    Stop a seeder that is pointed at production.

    The escape hatch is deliberately narrow: supplying the password through the
    environment is accepted as a statement of intent, because somebody who has
    typed the password already knows it and is not being handed a published
    default. Generating one, or falling back to a literal, is never allowed
    here.
    """
    is_prod, why = looks_like_production()
    if not is_prod:
        return
    has_explicit = any(
        os.getenv(k) for k in os.environ if k.startswith("HMH_SEED_") and k.endswith("_PASSWORD")
    )
    if allow_with_explicit_password and has_explicit:
        print(f"{script_name}: running against a non-local target ({why}).")
        print("  Proceeding because a password was supplied explicitly.")
        return
    sys.exit(
        f"{script_name}: refusing to run.\n"
        f"  Reason: {why}.\n"
        "  This script can create or alter an administrator account. Against a\n"
        "  live database that is a credential change, which is not something a\n"
        "  seed script should do by default.\n"
        "  If you mean it, supply the password yourself, e.g.\n"
        "    HMH_SEED_OWNER_PASSWORD=... python scripts/seed_owner.py\n"
        "  and read the rotation procedure in RUNBOOK.md first."
    )


def resolve_password(env_var: str) -> tuple[str, bool]:
    """
    (password, was_generated). Never prints, never falls back to a literal.

    A generated password is 24 bytes of `secrets.token_urlsafe`, which is long
    enough that nothing is gained by also making it memorable -- the caller
    sets `must_reset_password` on the account instead.
    """
    supplied = os.getenv(env_var)
    if supplied:
        if len(supplied) < 8:
            sys.exit(
                f"{env_var} is set but is shorter than 8 characters. Refusing to\n"
                "  create an account with it: a seeded administrator is the one\n"
                "  account nobody notices is weak."
            )
        return supplied, False
    return secrets.token_urlsafe(24), True


def report_credentials(label: str, email: str, password: str, generated: bool) -> None:
    """
    Put the credential where the operator can read it, and say where that is.

    Printing it was how it reached deployment logs. A file can at least be
    given restrictive permissions and deleted; on POSIX this sets 0600, and on
    Windows, which has no mode bits, the path is reported so the operator knows
    what to remove.
    """
    if not generated:
        print(f"{label}: {email} -- password taken from the environment, not shown.")
        return

    path = os.getenv(CREDENTIAL_FILE_ENV) or _DEFAULT_CREDENTIAL_FILE
    path = os.path.abspath(path)
    # Open with the restrictive mode in place from the start: creating the file
    # and then chmod-ing it leaves a window where it is world-readable.
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(path, flags, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(f"{label}\t{email}\t{password}\n")
    print(f"{label}: {email} -- a password was generated and written to")
    print(f"  {path}")
    print("  The account must change it at first sign-in. Delete that file once")
    print("  you have read it.")
