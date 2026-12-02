"""
Which accounts still reach every company, and what is known about each.

Migration 0086 gave the system a company boundary and narrowed every account
whose companies followed from evidence already in the database. It deliberately
did **not** guess at the rest: inventing a company for an account is what makes
an access-control migration dangerous.

This is the list it could not resolve. Someone who knows the business has to
work through it, because nothing in the data settles it.

Read-only. It changes nothing and takes no arguments.

    cd hmh-backend
    DATABASE_URL=postgresql://... python scripts/company_access_review.py

The same report is available to an administrator in the application at
``GET /api/v1/company-access/review``; this exists for the person running the
migration, who has a shell and not necessarily a login.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set.", file=sys.stderr)
        return 2

    engine = create_engine(url, future=True)
    session = sessionmaker(bind=engine, future=True)()

    try:
        from app.models.access import UserProjectAccess
        from app.models.project import Project
        from app.models.user import User

        total = session.query(User).count()
        unresolved = (
            session.query(User)
            .filter(User.company_scope == "ALL_COMPANIES")
            .order_by(User.role, User.full_name)
            .all()
        )
        no_company = session.query(Project).filter(Project.company_id.is_(None)).all()

        print()
        print("Company access review")
        print("=" * 72)
        print(f"{total} account(s) in total; {total - len(unresolved)} scoped to "
              f"listed companies; {len(unresolved)} still reach every company.")
        print()

        if not unresolved:
            print("Nothing to resolve. Every account has an explicit company scope.")
        else:
            print("Accounts reaching every company")
            print("-" * 72)
            for user in unresolved:
                rows = (
                    session.query(Project.company_id, Project.name, Project.code)
                    .join(UserProjectAccess, UserProjectAccess.project_id == Project.id)
                    .filter(UserProjectAccess.user_id == user.id)
                    .all()
                )
                inferable = sorted({str(r[0]) for r in rows if r[0] is not None})
                missing = [f"{r[2]} ({r[1]})" for r in rows if r[0] is None]
                role = user.role.value if hasattr(user.role, "value") else str(user.role)

                print(f"  {user.full_name}  [{role}]"
                      f"{'' if user.is_active else '  (inactive)'}")
                if not rows:
                    print("      no project assignments, so no company can be inferred.")
                    print("      Office-level roles normally have none; their scope is a")
                    print("      business decision, not something the data can settle.")
                else:
                    if missing:
                        print(f"      {len(missing)} assigned project(s) have no company "
                              f"recorded:")
                        for name in missing[:5]:
                            print(f"          {name}")
                        if len(missing) > 5:
                            print(f"          … and {len(missing) - 5} more")
                    if inferable:
                        print(f"      companies implied by their other projects: "
                              f"{', '.join(inferable)}")
                print()

        if no_company:
            print("Projects with no company recorded")
            print("-" * 72)
            print("Setting a project's company resolves every account assigned to it at")
            print("once, so this is the cheapest place to start.")
            for project in no_company:
                print(f"  {project.code}  {project.name}")
            print()

        print("To scope an account, an administrator calls")
        print("  PUT /api/v1/users/{user_id}/company-access")
        print('  {\"company_scope\": \"LISTED_COMPANIES\", \"company_ids\": [\"…\"]}')
        print()
        return 0
    finally:
        session.close()
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
