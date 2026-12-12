"""Argon2id password hashing and the password policy for new credentials."""

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 15
MAX_PASSWORD_LENGTH = 1024
_hasher = PasswordHasher(type=Type.ID)


class PasswordPolicyError(ValueError):
    """A proposed password fails the application's password policy."""


def _valid_input(password):
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def validate_password(password):
    if not _valid_input(password) or len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Password must be valid Unicode and contain {MIN_PASSWORD_LENGTH} "
            f"to {MAX_PASSWORD_LENGTH} characters"
        )


def hash_password(password):
    validate_password(password)
    return _hasher.hash(password)


def verify_password(password, stored_hash):
    if not _valid_input(password) or not isinstance(stored_hash, str):
        return False
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError, UnicodeError):
        return False


def needs_rehash(stored_hash):
    """Flag unusable hashes or parameters that differ from the current policy."""
    if not isinstance(stored_hash, str):
        return True
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except (InvalidHashError, TypeError, ValueError):
        return True
