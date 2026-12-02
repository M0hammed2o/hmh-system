"""User model."""

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.base import TimestampMixin
from app.models.enums import UserRole


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role_enum", create_type=False), nullable=False, index=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_reset_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    pin_hash: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # bcrypt-hashed 4-6 digit PIN
    last_login_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    failed_login_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    # How widely this user may reach across companies. See UserCompanyAccess.
    #
    # The default is ALL_COMPANIES because that is exactly what every account had
    # before company scoping existed: `users` had no company reference and every
    # office-level role bypassed the project check entirely. Defaulting to the
    # restrictive value would have locked out every existing account the moment
    # the migration ran, including the group management this system is for.
    # Migration 0086 narrows the accounts whose companies can be established from
    # their existing project assignments and reports the rest for an admin to set.
    company_scope: Mapped[str] = mapped_column(
        String(20), nullable=False, default="ALL_COMPANIES", server_default="ALL_COMPANIES",
    )

    # Relationships
    project_access: Mapped[list["UserProjectAccess"]] = relationship(  # type: ignore[name-defined]
        "UserProjectAccess", back_populates="user", cascade="all, delete-orphan"
    )
    site_access: Mapped[list["UserSiteAccess"]] = relationship(  # type: ignore[name-defined]
        "UserSiteAccess", back_populates="user", cascade="all, delete-orphan"
    )
    company_access: Mapped[list["UserCompanyAccess"]] = relationship(  # type: ignore[name-defined]
        "UserCompanyAccess",
        foreign_keys="[UserCompanyAccess.user_id]",
        back_populates="user",
        cascade="all, delete-orphan",
    )

    @property
    def project_access_count(self) -> int:
        return len(self.project_access)

    @property
    def reaches_all_companies(self) -> bool:
        """True when no company boundary applies to this account."""
        return self.company_scope == "ALL_COMPANIES"

    def __repr__(self) -> str:
        return f"<User {self.email} [{self.role}]>"
