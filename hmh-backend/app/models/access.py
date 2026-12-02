"""User access control models — project-level and site-level."""

import uuid

from sqlalchemy import Boolean, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.base import TimestampMixin


class UserProjectAccess(Base):
    __tablename__ = "user_project_access"
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", name="uq_upa_user_project"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    can_view: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_approve: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Timestamps (created_at only — no updated_at for access records)
    from datetime import datetime
    from sqlalchemy import DateTime, func
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="project_access")  # type: ignore[name-defined]
    project: Mapped["Project"] = relationship("Project", back_populates="user_access")  # type: ignore[name-defined]

    def __repr__(self) -> str:
        return f"<UserProjectAccess user={self.user_id} project={self.project_id}>"


class UserSiteAccess(Base):
    __tablename__ = "user_site_access"
    __table_args__ = (
        UniqueConstraint("user_id", "site_id", name="uq_usa_user_site"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    site_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sites.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    can_receive_delivery: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_record_usage: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_request_stock: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    can_update_stage: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    from datetime import datetime
    from sqlalchemy import DateTime, func
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="site_access")  # type: ignore[name-defined]
    site: Mapped["Site"] = relationship("Site", back_populates="user_access")  # type: ignore[name-defined]

    def __repr__(self) -> str:
        return f"<UserSiteAccess user={self.user_id} site={self.site_id}>"


# ── Company-level access ──────────────────────────────────────────────────────

# How widely a user may reach across companies.
#
# ALL_COMPANIES     group management and system administrators: every company,
#                   including projects that have no company recorded yet.
# LISTED_COMPANIES  only the companies granted in user_company_access.
#
# Stored as VARCHAR + CHECK rather than a PostgreSQL enum, matching the house
# precedent (ck_fuel_adjustment_type): a third scope can then be added in an
# ordinary migration instead of an ALTER TYPE that cannot run in a transaction.
SCOPE_ALL_COMPANIES = "ALL_COMPANIES"
SCOPE_LISTED_COMPANIES = "LISTED_COMPANIES"
COMPANY_SCOPES = (SCOPE_ALL_COMPANIES, SCOPE_LISTED_COMPANIES)


class UserCompanyAccess(Base):
    """
    One company a user is explicitly authorised to work in.

    This is the missing half of the access model. `users` carried no company
    reference at all, so `check_project_access` let every office-level role
    through unchecked and its docstring's "company-wide access" was in fact
    system-wide. A user with several rows here belongs to several companies,
    which is what group staff working across subsidiaries actually need; the
    alternative — a single `users.company_id` — cannot express that without
    duplicating the person's login.

    Rows here only matter when the user's `company_scope` is LISTED_COMPANIES.
    They are kept, not deleted, when the scope is widened, so narrowing it again
    restores the previous grants rather than silently granting nothing.
    """

    __tablename__ = "user_company_access"
    __table_args__ = (
        UniqueConstraint("user_id", "company_id", name="uq_uca_user_company"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Whether this grant also lets the user change things, as opposed to only
    # seeing them. Role permissions still apply on top: this never widens what a
    # role may do, it only narrows where the role may do it.
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    from datetime import datetime as _dt
    from sqlalchemy import DateTime as _DateTime, func as _func
    created_at: Mapped[_dt] = mapped_column(
        _DateTime(timezone=True), server_default=_func.now(), nullable=False
    )
    granted_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    user: Mapped["User"] = relationship(  # type: ignore[name-defined]
        "User", foreign_keys=[user_id], back_populates="company_access"
    )
    company: Mapped["Company"] = relationship(  # type: ignore[name-defined]
        "Company", foreign_keys=[company_id], viewonly=True
    )

    def __repr__(self) -> str:
        return f"<UserCompanyAccess user={self.user_id} company={self.company_id}>"
