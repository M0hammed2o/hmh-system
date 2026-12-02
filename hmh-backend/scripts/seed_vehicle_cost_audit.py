"""
Seed the two vehicles the vehicle-cost browser specs assert against.

Why this script exists
----------------------
`tests/audit/vehicle-cost-delete.spec.mjs` and
`tests/audit/cost-editing.spec.mjs` -- seven cases between them -- were
written against data that lives in no committed seeder. The registration they
look for, 4CXJCB, appears exactly once in the whole repository: in the spec
itself. So the seven cases could never run anywhere but on the machine of
whoever wrote them, and were being reported as "not run for want of seed
data" without anybody saying which seed data.

This provides it, with fictional registrations, part numbers and amounts.

What the specs need, and why each bit matters
---------------------------------------------
`vehicle-cost-delete` reproduces a reported case: a vehicle carrying **the
same cost line twice on the same date**, which doubles that vehicle's spend
until one is removed. So the fixture is two identical rows -- the duplicate
is the whole point, and a seeder that de-duplicated would quietly destroy the
thing under test. It also asserts that the confirmation dialog names the
amount and the description, because on a list of near-identical rows "are you
sure?" does not tell anybody which one they are about to remove; hence the
distinctive description and the 138.00.

`cost-editing` needs a separate vehicle whose cost can be corrected to
1 234.56 without disturbing the delete fixture. Two vehicles rather than one,
so the two specs cannot interfere with each other whichever order they run
in.

Idempotent: re-running resets both vehicles to the state the specs expect,
which they need because both specs delete and edit rows. That is deliberate --
re-run this between runs rather than wondering why the second one fails.

Run from hmh-backend:
    python scripts/seed_vehicle_cost_audit.py
"""

import os
import sys
import uuid
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.session import db_session                              # noqa: E402
from app.models.enums import (                                     # noqa: E402
    VehicleCostType, VehicleStatus, VehicleType,
)
from app.models.user import User                                   # noqa: E402
from app.models.vehicle import Vehicle, VehicleCost                # noqa: E402

NOW = datetime.now(timezone.utc)

# The duplicated pair the delete spec exists for. Same description, same
# amount, same date -- which is what makes it a duplicate rather than two
# legitimate charges.
DELETE_REG = "4CXJCB"
DUPLICATE_DESCRIPTION = "GRILL LOCKS AND BRACKETS"
DUPLICATE_AMOUNT = 138.00
DUPLICATE_DATE = date(2026, 6, 23)

# A third, different row, so "confirming removes that row and leaves the other
# one" has something to leave behind that is visibly not the deleted one.
OTHER_DESCRIPTION = "WIPER BLADE SET"
OTHER_AMOUNT = 249.50

# The edit spec's vehicle, kept separate so the two specs cannot disturb each
# other whichever order they run in.
EDIT_REG = "ND 411 AUD"
EDIT_DESCRIPTION = "FRONT BRAKE PADS"
EDIT_AMOUNT = 980.00


def _owner(db) -> uuid.UUID:
    user = (
        db.query(User)
        .filter(User.email == "admin@hmhgroup.com")
        .first()
    ) or db.query(User).first()
    if user is None:
        raise SystemExit(
            "No users exist. Run scripts/seed_owner.py first."
        )
    return user.id


def _vehicle(db, *, registration: str, name: str, recorded_by: uuid.UUID) -> Vehicle:
    vehicle = (
        db.query(Vehicle).filter(Vehicle.registration == registration).first()
    )
    if vehicle is None:
        vehicle = Vehicle(
            id=uuid.uuid4(),
            registration=registration,
            name=name,
            vehicle_type=VehicleType.BAKKIE,
            status=VehicleStatus.ACTIVE,
            make="Fictional Motors",
            model="Audit Edition",
            year=2021,
            created_by=recorded_by,
            created_at=NOW,
            updated_at=NOW,
        )
        db.add(vehicle)
        db.flush()
        print(f"  created vehicle {registration}")
    else:
        print(f"  vehicle {registration} already present")
    return vehicle


def _reset_costs(db, vehicle: Vehicle) -> None:
    """
    Clear this vehicle's costs so a re-run restores the expected state.

    Both specs mutate rows -- one deletes, one edits -- so without this a
    second run asserts against whatever the first run left, which is the
    fixture-exhaustion problem that makes a spec look like a regression.
    """
    removed = (
        db.query(VehicleCost)
        .filter(VehicleCost.vehicle_id == vehicle.id)
        .delete(synchronize_session=False)
    )
    if removed:
        print(f"  cleared {removed} existing cost row(s)")


def _cost(db, vehicle: Vehicle, *, cost_type, amount, description, when, actor):
    db.add(VehicleCost(
        id=uuid.uuid4(),
        vehicle_id=vehicle.id,
        cost_type=cost_type,
        amount=amount,
        description=description,
        cost_date=when,
        recorded_by=actor,
        created_at=NOW,
    ))


def seed() -> None:
    with db_session() as db:
        actor = _owner(db)

        print(f"Vehicle cost audit fixture")
        delete_vehicle = _vehicle(
            db, registration=DELETE_REG, name="Audit Bakkie (duplicate costs)",
            recorded_by=actor,
        )
        _reset_costs(db, delete_vehicle)
        # Twice, identically. The duplicate is the fixture.
        for _ in range(2):
            _cost(
                db, delete_vehicle, cost_type=VehicleCostType.REPAIR,
                amount=DUPLICATE_AMOUNT, description=DUPLICATE_DESCRIPTION,
                when=DUPLICATE_DATE, actor=actor,
            )
        _cost(
            db, delete_vehicle, cost_type=VehicleCostType.OTHER,
            amount=OTHER_AMOUNT, description=OTHER_DESCRIPTION,
            when=DUPLICATE_DATE, actor=actor,
        )

        edit_vehicle = _vehicle(
            db, registration=EDIT_REG, name="Audit Bakkie (editable cost)",
            recorded_by=actor,
        )
        _reset_costs(db, edit_vehicle)
        _cost(
            db, edit_vehicle, cost_type=VehicleCostType.REPAIR,
            amount=EDIT_AMOUNT, description=EDIT_DESCRIPTION,
            when=DUPLICATE_DATE, actor=actor,
        )

        db.commit()

        print()
        print(f"  {DELETE_REG}: two rows of {DUPLICATE_AMOUNT:.2f} "
              f"'{DUPLICATE_DESCRIPTION}' on {DUPLICATE_DATE}, plus one "
              f"{OTHER_AMOUNT:.2f} '{OTHER_DESCRIPTION}'")
        print(f"  {EDIT_REG}: one row of {EDIT_AMOUNT:.2f} '{EDIT_DESCRIPTION}'")
        print()
        print("Re-run this between browser runs: both specs mutate these rows.")


if __name__ == "__main__":
    seed()
