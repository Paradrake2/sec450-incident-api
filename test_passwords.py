"""Password policy and Argon2id behavior using synthetic credentials."""

import pytest
from argon2 import PasswordHasher

from auth.passwords import (
    MAX_PASSWORD_LENGTH, PasswordPolicyError, hash_password, needs_rehash,
    validate_password, verify_password,
)


def test_hashes_are_salted_and_verify_only_the_original_password():
    password = "a synthetic passphrase"
    first, second = hash_password(password), hash_password(password)
    assert first.startswith("$argon2id$") and first != password
    assert first != second
    assert verify_password(password, first)
    assert not verify_password(password + "!", first)
    assert not needs_rehash(first)


def test_password_validation_and_full_unicode_length():
    for value in ("a" * 14, "a" * (MAX_PASSWORD_LENGTH + 1), None, "a" * 15 + "\ud800"):
        with pytest.raises(PasswordPolicyError):
            validate_password(value)
    for value in ("a" * 15, " " * 15, "å" * 64, "🙂" * MAX_PASSWORD_LENGTH):
        validate_password(value)
    long_password = "å" * 1023 + "x"
    stored = hash_password(long_password)
    assert verify_password(long_password, stored)
    assert not verify_password(long_password[:-1] + "y", stored)
    assert not verify_password(long_password + "y", stored)


@pytest.mark.parametrize("invalid_hash", ["", "not a hash", "$argon2id$", None, "💾"])
def test_malformed_hashes_are_safe(invalid_hash):
    assert not verify_password("a synthetic passphrase", invalid_hash)
    assert needs_rehash(invalid_hash)


def test_rehash_detects_old_parameters():
    password = "a synthetic passphrase"
    old = PasswordHasher(memory_cost=1024, time_cost=2, parallelism=1).hash(password)
    assert verify_password(password, old)
    assert needs_rehash(old)
