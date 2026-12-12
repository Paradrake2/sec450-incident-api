"""Product authentication with opaque, revocable browser sessions."""

import re
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from hmac import digest
from secrets import token_urlsafe
from uuid import UUID

from sqlalchemy import and_, select, update
from sqlalchemy.orm import sessionmaker

from auth.models import Role, User, UserRole, UserSession, utc_now
from auth.passwords import hash_password, verify_password
from auth.service import AccountError, account_write, normalize_email, normalize_username

SESSION_LIFETIME = timedelta(hours=8)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class AuthenticatedUser:
    id: UUID
    username: str
    display_name: str
    roles: tuple[str, ...]
    csrf_token: str


@lru_cache(maxsize=1)
def _dummy_hash():
    return hash_password(token_urlsafe(32))


def _token_hash(token):
    if token is None or not _TOKEN.fullmatch(token):
        return None
    return sha256(token.encode("ascii")).hexdigest()


def _csrf_token(token):
    # The per-session secret stays in the HttpOnly cookie. The distinct
    # derived value is safe to return to same-origin application code.
    return digest(token.encode("ascii"), b"sec450:csrf:v1", "sha256").hex()


def _revoke(session, token_hash, now):
    session.execute(
        update(UserSession)
        .where(UserSession.token_hash == token_hash, UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )


class SessionService:
    def __init__(self, engine):
        self._sessions = sessionmaker(bind=engine)

    def login(self, identifier, password, previous_token=None):
        """Verify credentials and replace the presented session on success."""
        try:
            condition = (
                User.email == normalize_email(identifier)
                if "@" in identifier else User.username == normalize_username(identifier)
            )
        except AccountError:
            condition = None

        candidate = None
        if condition is not None:
            with self._sessions() as session:
                candidate = session.execute(select(
                    User.id, User.password_hash, User.is_active, User.must_change_password,
                ).where(condition)).one_or_none()

        eligible = candidate is not None and candidate.is_active and not candidate.must_change_password
        if not verify_password(password, candidate.password_hash if eligible else _dummy_hash()) or not eligible:
            return None

        token = token_urlsafe(32)
        with account_write(self._sessions) as session:
            # Verify outside the lock, then recheck the credential under the
            # same lock used for account disablement and password changes.
            user = session.get(User, candidate.id)
            if (user is None or not user.is_active or user.must_change_password
                    or user.password_hash != candidate.password_hash):
                return None
            now = utc_now()
            previous_hash = _token_hash(previous_token)
            if previous_hash is not None:
                _revoke(session, previous_hash, now)
            session.add(UserSession(
                user_id=user.id, token_hash=_token_hash(token),
                created_at=now, expires_at=now + SESSION_LIFETIME,
            ))
        return token

    def resolve(self, token):
        token_hash = _token_hash(token)
        if token_hash is None:
            return None
        statement = (
            select(User.id, User.username, User.display_name, Role.name)
            .join(UserSession, UserSession.user_id == User.id)
            .outerjoin(UserRole, and_(UserRole.user_id == User.id, UserRole.revoked_at.is_(None)))
            .outerjoin(Role, Role.id == UserRole.role_id)
            .where(
                UserSession.token_hash == token_hash, UserSession.revoked_at.is_(None),
                UserSession.expires_at > utc_now(), User.is_active.is_(True),
                User.must_change_password.is_(False),
            )
            .order_by(Role.name)
        )
        with self._sessions() as session:
            rows = session.execute(statement).all()
        if not rows:
            return None
        return AuthenticatedUser(
            *rows[0][:3], roles=tuple(row.name for row in rows if row.name is not None),
            csrf_token=_csrf_token(token),
        )

    def logout(self, token):
        token_hash = _token_hash(token)
        if token_hash is not None:
            with self._sessions.begin() as session:
                _revoke(session, token_hash, utc_now())
