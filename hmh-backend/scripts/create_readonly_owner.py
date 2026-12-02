"""
Create or reset the read-only owner account.

This account can view everything but cannot create, edit, delete, approve,
submit, capture or upload anything. The backend enforces that at the API level:
every write endpoint returns 403 for a READ_ONLY user.

What changed, and why
---------------------
The password was a string literal, printed twice, and the usage notes invited
running this against the production database. A view-only account is a smaller
prize than an owner account, but it still reads every invoice, every supplier
balance and every payroll figure in the system, so a published password on it
is a disclosure of the whole dataset.

The password now comes from `HMH_SEED_READONLY_PASSWORD`, or is generated and
written to a file whose path is printed instead of its contents. An existing
account keeps its password unless `--reset-password` is passed, and the script
refuses to run against a non-local database unless the password was supplied
explicitly.

Usage:
    python scripts/create_readonly_owner.py
    HMH_SEED_READONLY_PASSWORD=... python scripts/create_readonly_owner.py --reset-password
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
    refuse_in_production('create_readonly_owner.py')

from app.core.security import hash_password                        # noqa: E402
from app.db.session import db_session                              # noqa: E402
from app.models.enums import UserRole                              # noqa: E402
from app.models.user import User                                   # noqa: E402

_EMAIL = os.getenv("HMH_SEED_READONLY_EMAIL", "view@hmhgroup.co.za")
_FULL_NAME = "HMH Owner (View Only)"
_PASSWORD_ENV = "HMH_SEED_READONLY_PASSWORD"
_ROLE = UserRole.READ_ONLY


def seed(reset_password: bool = False) -> None:
    print(f"HMH -- read-only owner: {_EMAIL}  role={_ROLE.value}")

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

        report_credentials("read-only owner", _EMAIL, password, generated)
        print("  This account is view-only. Any write attempt returns 403.")


if __name__ == "__main__":
    seed(reset_password="--reset-password" in sys.argv)
