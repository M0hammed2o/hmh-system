"""
Seed script: make sure an OWNER account exists and can be signed in to.

What changed, and why
---------------------
This script used to carry the owner's password as a string literal and print it
when it ran. It also reset that password on every run. Three things followed
from that, and all three are fixed here:

  * The literal is in this repository's history and cannot be taken back out of
    the revisions already published.
  * `main.py` runs this script on startup when `RUN_STARTUP_SEED=true`. Against
    a live database that silently replaced the real owner's password with the
    published one -- and printed it into the deployment log.
  * A seed script that resets credentials has no safe default. Creating a
    missing account is recovery; overwriting the password of an account that
    already works is a credential change, and the operator has to ask for it.

So: the password comes from `HMH_SEED_OWNER_PASSWORD`, or is generated and
written to a file (never printed); an existing account keeps its password
unless `--reset-password` is passed; and the script refuses to run against a
non-local database unless a password was supplied explicitly.

Unlocking is still automatic. Clearing a lockout restores access to an account
whose owner already knows the password, which is the recovery case this script
exists for, and it reveals nothing.

Run:
    python scripts/seed_owner.py
    HMH_SEED_OWNER_PASSWORD=... python scripts/seed_owner.py
    HMH_SEED_OWNER_PASSWORD=... python scripts/seed_owner.py --reset-password
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _seed_credentials import (                                    # noqa: E402
    refuse_in_production, report_credentials, resolve_password,
)
# The refusal runs here, before the application package is imported, for two
# reasons: importing `app` builds Settings, which fails closed on a production
# environment that is missing storage configuration -- and that failure would
# hide the far more important message about what this script was about to do.
# Checking first means the operator reads the right refusal.
if __name__ == "__main__":
    refuse_in_production('seed_owner.py')

from app.core.security import hash_password                        # noqa: E402
from app.db.session import db_session                              # noqa: E402
from app.models.enums import UserRole                              # noqa: E402
from app.models.user import User                                   # noqa: E402

_EMAIL = os.getenv("HMH_SEED_OWNER_EMAIL", "admin@hmhgroup.com")
_FULL_NAME = os.getenv("HMH_SEED_OWNER_NAME", "HMH Owner")
_PASSWORD_ENV = "HMH_SEED_OWNER_PASSWORD"


def seed(reset_password: bool = False) -> None:

    with db_session() as db:
        user = db.query(User).filter(User.email == _EMAIL).first()

        if user:
            user.role = UserRole.OWNER
            user.is_active = True
            user.failed_login_attempts = 0
            user.locked_until = None
            if not user.full_name:
                user.full_name = _FULL_NAME

            if reset_password:
                password, generated = resolve_password(_PASSWORD_ENV)
                user.password_hash = hash_password(password)
                # A generated password is known only to whoever reads the
                # credential file, so the account must replace it. A supplied
                # one was chosen by the operator and is theirs to keep.
                user.must_reset_password = generated
                db.commit()
                print(f"Owner updated and password reset: {user.email}")
                report_credentials("owner", user.email, password, generated)
            else:
                db.commit()
                print(f"Owner unlocked and permissions restored: {user.email}")
                print("  Password left unchanged. Pass --reset-password to change it.")
            return

        password, generated = resolve_password(_PASSWORD_ENV)
        owner = User(
            full_name=_FULL_NAME,
            email=_EMAIL,
            password_hash=hash_password(password),
            role=UserRole.OWNER,
            is_active=True,
            must_reset_password=generated,
            failed_login_attempts=0,
            locked_until=None,
            created_by=None,
        )
        db.add(owner)
        db.commit()
        db.refresh(owner)
        print(f"Owner created: {owner.email}")
        report_credentials("owner", owner.email, password, generated)


if __name__ == "__main__":
    seed(reset_password="--reset-password" in sys.argv)
