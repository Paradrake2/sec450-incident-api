"""Account, role history, and session storage in the incident database."""

from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer,
    String, Text, Uuid, false, text, true,
)
from sqlalchemy.orm import DeclarativeBase, validates
from sqlalchemy.types import TypeDecorator


class Base(DeclarativeBase):
    pass


class RoleName(StrEnum):
    CONTRIBUTOR = "CONTRIBUTOR"
    REVIEWER = "REVIEWER"
    ADMINISTRATOR = "ADMINISTRATOR"


class UTCDateTime(TypeDecorator):
    """Keep auth timestamps timezone-aware even after a SQLite round trip."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("An authentication timestamp must have a UTC offset")
        return value.astimezone(UTC)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_now():
    return datetime.now(UTC)


class User(Base):
    __tablename__ = "auth_users"
    __table_args__ = (
        CheckConstraint("username = lower(username) AND length(username) BETWEEN 1 AND 64",
                        name="ck_auth_users_username_normalized"),
        CheckConstraint("email = lower(email) AND length(email) BETWEEN 1 AND 254",
                        name="ck_auth_users_email_normalized"),
    )

    id = Column(Uuid, primary_key=True, default=uuid4)
    username = Column(String(64).with_variant(String(64, collation="C"), "postgresql"),
                      nullable=False, unique=True)
    email = Column(String(254).with_variant(String(254, collation="C"), "postgresql"),
                   nullable=False, unique=True)
    password_hash = Column(Text, nullable=False)
    display_name = Column(String(200), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default=true())
    must_change_password = Column(Boolean, nullable=False, default=False, server_default=false())
    created_at = Column(UTCDateTime, nullable=False, default=utc_now)
    updated_at = Column(UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now)

    @validates("id")
    def _immutable_id(self, key, value):
        if self.id is not None and value != self.id:
            raise ValueError("A user ID cannot be changed")
        return value


class Role(Base):
    __tablename__ = "auth_roles"

    id = Column(Integer, primary_key=True)
    name = Column(String(32), nullable=False, unique=True)
    description = Column(Text, nullable=False)


class UserRole(Base):
    __tablename__ = "auth_user_roles"
    __table_args__ = (
        Index("uq_auth_user_roles_active", "user_id", "role_id", unique=True,
              sqlite_where=text("revoked_at IS NULL"),
              postgresql_where=text("revoked_at IS NULL")),
        CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL) OR "
            "(revoked_at IS NOT NULL AND revoked_at >= granted_at AND revocation_reason IS NOT NULL)",
            name="ck_auth_user_roles_revocation",
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Uuid, ForeignKey("auth_users.id"), nullable=False, index=True)
    role_id = Column(Integer, ForeignKey("auth_roles.id"), nullable=False, index=True)
    granted_by = Column(Uuid, ForeignKey("auth_users.id"), nullable=True)
    granted_at = Column(UTCDateTime, nullable=False, default=utc_now)
    grant_reason = Column(Text, nullable=False)
    revoked_by = Column(Uuid, ForeignKey("auth_users.id"), nullable=True)
    revoked_at = Column(UTCDateTime, nullable=True)
    revocation_reason = Column(Text, nullable=True)


class UserSession(Base):
    __tablename__ = "auth_user_sessions"
    __table_args__ = (
        CheckConstraint("length(token_hash) = 64", name="ck_auth_user_sessions_hash_length"),
        CheckConstraint("expires_at > created_at", name="ck_auth_user_sessions_expiry"),
        CheckConstraint("revoked_at IS NULL OR revoked_at >= created_at",
                        name="ck_auth_user_sessions_revocation"),
    )

    id = Column(Uuid, primary_key=True, default=uuid4)
    user_id = Column(Uuid, ForeignKey("auth_users.id"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    created_at = Column(UTCDateTime, nullable=False, default=utc_now)
    expires_at = Column(UTCDateTime, nullable=False, index=True)
    revoked_at = Column(UTCDateTime, nullable=True)
