"""
Create or reset the system administrator account.

What changed, and why
---------------------
This script carried the administrator password as a string literal, printed it
seven times, and its own usage notes invited the operator to run it against the
production database. Any one of those is a problem; together they mean the
highest-privilege account in the system had a password that anybody who can
read this repository can read too.

Now: the password comes from `HMH_SEED_ADMIN_PASSWORD`, or is generated and
written to a file whose path is printed instead of its contents; an existing
account's password is left alone unless `--reset-password` is passed; and the
script refuses to run against a non-local database unless the password was
supplied explicitly, because resetting a live administrator's credentials is
not a thing a seed script should do by default.

The highest available role is OWNER. There is no SUPER_ADMIN role.

Usage:
    python scripts/create_admin.py
    HMH_SEED_ADMIN_PASSWORD=... python scripts/create_admin.py --reset-password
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
    refuse_in_production('create_admin.py')

from app.core.security import hash_password                        # noqa: E402
from app.db.session import db_session                              # noqa: E402
from app.models.enums import UserRole                              # noqa: E402
from app.models.user import User                                   # noqa: E402

_EMAIL = os.getenv("HMH_SEED_ADMIN_EMAIL", "admin@hmhgroup.co.za")
_FULL_NAME = "System Administrator"
_PASSWORD_ENV = "HMH_SEED_ADMIN_PASSWORD"
_ROLE = UserRole.OWNER


def run(reset_password: bool = False) -> None:
    print(f"HMH -- administrator account: {_EMAIL}  role={_ROLE.value}")

    with db_session() as db:
        user = db.query(User).filter(User.email == _EMAIL).first()

        if user and not reset_password:
            user.full_name = _FULL_NAME
            user.role = _ROLE
            user.is_active = True
            user.failed_login_attempts = 0
            user.locked_until = None
            db.commit()
            print(f"  updated, unlocked, id={user.id}")
            print("  password left unchanged -- pass --reset-password to change it")
            return

        password, generated = resolve_password(_PASSWORD_ENV)

        if user:
            user.full_name = _FULL_NAME
            user.password_hash = hash_password(password)
            user.role = _ROLE
            user.is_active = True
            user.must_reset_password = generated
            user.failed_login_attempts = 0
            user.locked_until = None
            db.commit()
            db.refresh(user)
            print(f"  password reset, id={user.id}")
        else:
            user = User(
                full_name=_FULL_NAME,
                email=_EMAIL,
                password_hash=hash_password(password),
                role=_ROLE,
                is_active=True,
                must_reset_password=generated,
                failed_login_attempts=0,
                locked_until=None,
                created_by=None,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            print(f"  created, id={user.id}")

        report_credentials("administrator", _EMAIL, password, generated)

        # Re-read, so the report describes the row and not the intent. The
        # password hash is deliberately not shown, not even a prefix: a prefix
        # identifies the algorithm and the cost factor and nothing a reader of
        # this output needs.
        v = db.query(User).filter(User.email == _EMAIL).first()
        print(f"  verified: role={v.role.value} active={v.is_active} "
              f"must_reset_password={v.must_reset_password} "
              f"failed_attempts={v.failed_login_attempts} locked_until={v.locked_until}")


if __name__ == "__main__":
    run(reset_password="--reset-password" in sys.argv)
