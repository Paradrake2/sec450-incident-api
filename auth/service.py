"""Transactional account management for an explicitly selected product engine."""

import re
from contextlib import contextmanager

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from auth.models import Role, RoleName, User, UserRole, UserSession, utc_now
from auth.passwords import hash_password, verify_password


class AccountError(ValueError):
    """An account operation could not be performed."""


class DuplicateAccountError(AccountError):
    """The normalized username or email is already registered."""


class BootstrapUnavailableError(AccountError):
    """An active administrator already exists."""


class LastAdministratorError(AccountError):
    """The operation would leave the product without an active administrator."""


_USERNAME = re.compile(r"[a-z0-9_.-]{1,64}")
_EMAIL_LOCAL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}")
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def normalize_username(username):
    normalized = _required_text(username, "Username", 64).lower()
    if not username.isascii() or not _USERNAME.fullmatch(normalized):
        raise AccountError("Username allows ASCII letters, digits, dots, underscores, and hyphens")
    return normalized


def normalize_email(email):
    normalized = _required_text(email, "Email", 254).lower()
    local, at, domain = normalized.partition("@")
    if (
        not email.isascii() or not at or not _EMAIL_LOCAL.fullmatch(local)
        or local.startswith(".") or local.endswith(".") or ".." in local
        or not all(_DOMAIN_LABEL.fullmatch(label) for label in domain.split("."))
    ):
        raise AccountError("Email must be a valid ASCII address")
    return normalized


def _required_text(value, label, maximum):
    if not isinstance(value, str):
        raise AccountError(f"{label} is required")
    value = value.strip()
    if not value or len(value) > maximum or "\x00" in value:
        raise AccountError(f"{label} must contain 1 to {maximum} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise AccountError(f"{label} must be valid Unicode") from None
    return value


def _new_user(username, email, display_name, password, must_change_password):
    username = normalize_username(username)
    email = normalize_email(email)
    display_name = _required_text(display_name, "Display name", 200)
    now = utc_now()
    return User(
        username=username, email=email, display_name=display_name,
        password_hash=hash_password(password), must_change_password=must_change_password,
        created_at=now, updated_at=now,
    )


def _assignment(user_id, role_id):
    return select(UserRole).where(
        UserRole.user_id == user_id, UserRole.role_id == role_id,
        UserRole.revoked_at.is_(None),
    )


def _active_admin_exists(session, admin_role_id, *, excluding=None):
    users = select(User.id).join(UserRole, UserRole.user_id == User.id).where(
        User.is_active.is_(True), UserRole.role_id == admin_role_id,
        UserRole.revoked_at.is_(None),
    )
    if excluding is not None:
        users = users.where(User.id != excluding)
    return session.scalar(users.limit(1)) is not None


def _revoke_sessions(session, user_id, now):
    return session.execute(update(UserSession).where(
        UserSession.user_id == user_id, UserSession.revoked_at.is_(None),
    ).values(revoked_at=now)).rowcount


@contextmanager
def account_write(sessions):
    """Serialize account mutations and session issuance against each other."""
    with sessions.begin() as session:
        # First statement, before any invariant reads. PostgreSQL serializes
        # on the built-in administrator row. SQLite reserves its write lock.
        # An actual UPDATE also makes stale repeatable-read writers fail.
        locked = session.execute(update(Role).where(
            Role.name == RoleName.ADMINISTRATOR,
        ).values(description=Role.description))
        if locked.rowcount != 1:
            raise AccountError("The product database is missing the administrator role")
        yield session



class AccountService:
    """Write operations own their transaction. Bind this service to the product engine."""

    def __init__(self, engine):
        self._sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def _write(self):
        return account_write(self._sessions)

    @staticmethod
    def _require_user(session, user_id):
        user = session.get(User, user_id)
        if user is None:
            raise AccountError("User was not found")
        return user

    @staticmethod
    def _role_id(session, name):
        try:
            name = RoleName(name)
        except (TypeError, ValueError):
            raise AccountError("Unknown role") from None
        role_id = session.scalar(select(Role.id).where(Role.name == name))
        if role_id is None:
            raise AccountError("The requested role is missing from the database")
        return role_id

    @classmethod
    def _require_admin_actor(cls, session, user_id):
        if user_id is None:
            return  # Trusted internal operation without a user actor.
        user = cls._require_user(session, user_id)
        admin_role_id = cls._role_id(session, RoleName.ADMINISTRATOR)
        if not user.is_active or session.scalar(_assignment(user.id, admin_role_id)) is None:
            raise AccountError("Role changes require an active administrator")

    @staticmethod
    def _insert_user(session, user):
        # The write lock is already held. Reject expected conflicts before
        # sending a password hash in an INSERT that would fail.
        existing = select(User.id).where(or_(User.username == user.username, User.email == user.email))
        if session.scalar(existing.limit(1)) is not None:
            raise DuplicateAccountError("Username or email is already registered")
        session.add(user)
        try:
            session.flush()
        except IntegrityError:
            # Do not propagate SQL parameters, which could include a password hash.
            raise DuplicateAccountError("Username or email is already registered") from None

    def create_user(self, *, username, email, display_name, password, must_change_password=False):
        user = _new_user(username, email, display_name, password, must_change_password)
        with self._write() as session:
            self._insert_user(session, user)
        return user

    def bootstrap_administrator(self, *, username, email, display_name, password):
        user = _new_user(username, email, display_name, password, False)
        with self._write() as session:
            admin_role_id = self._role_id(session, RoleName.ADMINISTRATOR)
            if _active_admin_exists(session, admin_role_id):
                raise BootstrapUnavailableError("An active administrator already exists")
            self._insert_user(session, user)
            session.add(UserRole(
                user_id=user.id, role_id=admin_role_id,
                grant_reason="Initial administrator provisioning",
            ))
        return user

    def _lookup(self, condition, include_disabled):
        statement = select(User).where(condition)
        if not include_disabled:
            statement = statement.where(User.is_active.is_(True))
        with self._sessions() as session:
            return session.scalar(statement)

    def get_user(self, user_id, *, include_disabled=False):
        return self._lookup(User.id == user_id, include_disabled)

    def get_user_by_username(self, username, *, include_disabled=False):
        return self._lookup(User.username == normalize_username(username), include_disabled)

    def get_user_by_email(self, email, *, include_disabled=False):
        return self._lookup(User.email == normalize_email(email), include_disabled)

    def disable_user(self, user_id):
        with self._write() as session:
            user = self._require_user(session, user_id)
            if user.is_active:
                admin_role_id = self._role_id(session, RoleName.ADMINISTRATOR)
                if (session.scalar(_assignment(user.id, admin_role_id)) is not None
                    and not _active_admin_exists(session, admin_role_id, excluding=user.id)):
                    raise LastAdministratorError("Cannot disable the last active administrator")
                user.is_active = False
                user.updated_at = utc_now()
            _revoke_sessions(session, user.id, utc_now())
        return user

    def enable_user(self, user_id):
        with self._write() as session:
            user = self._require_user(session, user_id)
            if not user.is_active:
                user.is_active = True
                user.updated_at = utc_now()
        return user

    def assign_role(self, user_id, role, *, reason, granted_by=None):
        reason = _required_text(reason, "Grant reason", 2000)
        with self._write() as session:
            user = self._require_user(session, user_id)
            if not user.is_active:
                raise AccountError("Cannot grant a role to a disabled user")
            role_id = self._role_id(session, role)
            self._require_admin_actor(session, granted_by)
            if session.scalar(_assignment(user.id, role_id)) is not None:
                raise AccountError("User already has this role")
            assignment = UserRole(
                user_id=user.id, role_id=role_id, granted_by=granted_by, grant_reason=reason,
            )
            session.add(assignment)
        return assignment

    def revoke_role(self, user_id, role, *, reason, revoked_by=None):
        reason = _required_text(reason, "Revocation reason", 2000)
        with self._write() as session:
            user = self._require_user(session, user_id)
            role_id = self._role_id(session, role)
            self._require_admin_actor(session, revoked_by)
            assignment = session.scalar(_assignment(user.id, role_id))
            if assignment is None:
                raise AccountError("User does not have an active assignment for this role")
            if (role == RoleName.ADMINISTRATOR and user.is_active
                and not _active_admin_exists(session, role_id, excluding=user.id)):
                raise LastAdministratorError("Cannot revoke the last active administrator's role")
            assignment.revoked_at = utc_now()
            assignment.revoked_by = revoked_by
            assignment.revocation_reason = reason
        return assignment

    def get_active_roles(self, user_id):
        statement = (
            select(Role.name).join(UserRole, UserRole.role_id == Role.id)
            .join(User, User.id == UserRole.user_id)
            .where(User.id == user_id, User.is_active.is_(True), UserRole.revoked_at.is_(None))
        )
        with self._sessions() as session:
            return frozenset(RoleName(name) for name in session.scalars(statement))

    def update_password(self, user_id, password, *, must_change_password=False):
        password_hash = hash_password(password)
        with self._write() as session:
            user = self._require_user(session, user_id)
            now = utc_now()
            user.password_hash = password_hash
            user.must_change_password = must_change_password
            user.updated_at = now
            _revoke_sessions(session, user.id, now)
        return user

    def change_password(self, user_id, current_password, new_password):
        with self._write() as session:
            user = self._require_user(session, user_id)
            if not user.is_active or not verify_password(current_password, user.password_hash):
                raise AccountError("Current password is incorrect")
            user.password_hash = hash_password(new_password)
            user.must_change_password = False
            user.updated_at = utc_now()
            _revoke_sessions(session, user.id, user.updated_at)

    def revoke_all_sessions(self, user_id):
        with self._write() as session:
            user = self._require_user(session, user_id)
            return _revoke_sessions(session, user.id, utc_now())
