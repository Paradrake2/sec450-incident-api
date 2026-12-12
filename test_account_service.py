"""Exercise account writes and concurrent invariants on disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth.models import Role, RoleName, UserRole, UserSession, utc_now
from auth.passwords import verify_password
from auth.service import AccountError, AccountService, DuplicateAccountError, LastAdministratorError
from migration_tools import upgrade_database
from testing_database import disposable_engine

PASSWORD = "a synthetic test passphrase"


@pytest.fixture
def product(tmp_path):
    with disposable_engine(tmp_path) as engine:
        upgrade_database(engine)
        yield AccountService(engine), engine


def create(service, name="person", email=None):
    return service.create_user(
        username=name, email=email or f"{name}@example.test",
        display_name="Synthetic user", password=PASSWORD,
    )


def _session(engine, user_id, label):
    now = utc_now()
    with Session(engine, expire_on_commit=False) as session, session.begin():
        row = UserSession(
            user_id=user_id, token_hash=sha256(label.encode()).hexdigest(),
            created_at=now, expires_at=now + timedelta(hours=1),
        )
        session.add(row)
    return row.id


def _race(*operations, error):
    start = Barrier(len(operations), timeout=10)

    def run(operation):
        start.wait()
        try:
            operation()
        except error:
            return False
        return True

    with ThreadPoolExecutor(max_workers=len(operations)) as executor:
        futures = [executor.submit(run, operation) for operation in operations]
        return sorted(future.result(timeout=20) for future in futures)


def test_account_lookup_normalization_and_duplicates(product):
    service, _ = product
    account = create(service, "  Person  ", " Person@EXAMPLE.test ")
    assert account.username == "person" and account.email == "person@example.test"
    assert account.is_active and not account.must_change_password
    assert account.created_at.utcoffset() == timedelta(0)
    assert service.get_user(account.id).id == account.id
    assert service.get_user_by_username(" PERSON ").id == account.id
    assert service.get_user_by_email("Person@Example.Test").id == account.id
    with pytest.raises(DuplicateAccountError):
        create(service, "PERSON", "different@example.test")
    with pytest.raises(DuplicateAccountError):
        create(service, "different", "PERSON@example.test")
    with pytest.raises(AccountError, match="valid ASCII address"):
        create(service, "different", "bad@@example.test")


def test_concurrent_case_variants_cannot_create_two_accounts(product):
    service, _ = product
    assert _race(
        lambda: create(service, "PERSON"), lambda: create(service, "person"),
        error=DuplicateAccountError,
    ) == [False, True]


@pytest.mark.parametrize("operation", ["password", "disable", "explicit"])
def test_account_changes_revoke_sessions_atomically(product, operation):
    service, engine = product
    account = create(service)
    other = create(service, "other")
    first = _session(engine, account.id, "first")
    second = _session(engine, account.id, "second")
    untouched = _session(engine, other.id, "unrelated")
    service.assign_role(account.id, "REVIEWER", reason="Synthetic review duty")
    before = service.get_user(account.id).updated_at

    if operation == "password":
        new_password = "another synthetic password"
        service.update_password(account.id, new_password, must_change_password=True)
        record = service.get_user(account.id)
        assert record.must_change_password and record.updated_at >= before
        assert verify_password(new_password, record.password_hash)
        assert not verify_password(PASSWORD, record.password_hash)
    elif operation == "disable":
        service.disable_user(account.id)
        assert service.get_user(account.id) is None
        assert service.get_user_by_username("person") is None
        assert service.get_user_by_email("person@example.test") is None
        assert service.get_active_roles(account.id) == set()
        assert not service.get_user(account.id, include_disabled=True).is_active
        with pytest.raises(AccountError, match="disabled"):
            service.assign_role(account.id, "CONTRIBUTOR", reason="Synthetic")
        service.enable_user(account.id)
        assert service.get_user(account.id).is_active
        assert service.get_active_roles(account.id) == {RoleName.REVIEWER}
    else:
        assert service.revoke_all_sessions(account.id) == 2

    with Session(engine) as session:
        assert session.get(UserSession, first).revoked_at is not None
        assert session.get(UserSession, second).revoked_at is not None
        assert session.get(UserSession, untouched).revoked_at is None
    assert service.revoke_all_sessions(account.id) == 0


def test_role_history_preserves_actors_and_allows_regrant(product):
    service, engine = product
    operator, person = create(service, "operator"), create(service)
    service.assign_role(operator.id, "ADMINISTRATOR", reason="Synthetic bootstrap")
    assert service.get_active_roles(operator.id) == {RoleName.ADMINISTRATOR}
    service.assign_role(person.id, "CONTRIBUTOR", reason="Initial role", granted_by=operator.id)
    with pytest.raises(AccountError, match="active administrator"):
        service.assign_role(person.id, "REVIEWER", reason="Invalid actor", granted_by=person.id)
    with pytest.raises(AccountError, match="Unknown role"):
        service.assign_role(person.id, "INVALID", reason="Invalid role")
    first = service.assign_role(person.id, "REVIEWER", reason="Review duty", granted_by=operator.id)
    assert service.get_active_roles(person.id) == {RoleName.CONTRIBUTOR, RoleName.REVIEWER}
    with pytest.raises(AccountError, match="already has this role"):
        service.assign_role(person.id, "REVIEWER", reason="Duplicate")
    revoked = service.revoke_role(person.id, "REVIEWER", reason="Rotated off duty", revoked_by=operator.id)
    assert revoked.id == first.id
    assert service.get_active_roles(person.id) == {RoleName.CONTRIBUTOR}
    latest = service.assign_role(person.id, "REVIEWER", reason="Returned to duty", granted_by=operator.id)
    assert latest.id != first.id
    with Session(engine) as session:
        previous = session.get(UserRole, first.id)
        assert previous.grant_reason == "Review duty"
        assert previous.granted_by == previous.revoked_by == operator.id
        assert previous.revocation_reason == "Rotated off duty"
        assert previous.revoked_at >= previous.granted_at
        assert session.get(UserRole, latest.id).revoked_at is None


def test_concurrent_duplicate_grants_and_unique_database_constraint(product):
    service, engine = product
    account = create(service)

    def grant():
        service.assign_role(account.id, "REVIEWER", reason="Synthetic concurrent request")

    assert _race(grant, grant, error=AccountError) == [False, True]
    with pytest.raises(IntegrityError), Session(engine) as session, session.begin():
        role_id = session.scalar(select(Role.id).where(Role.name == "REVIEWER"))
        session.add(UserRole(user_id=account.id, role_id=role_id, grant_reason="Duplicate"))
    assert service.get_active_roles(account.id) == {RoleName.REVIEWER}


def test_last_administrator_protection_survives_concurrent_removals(product):
    service, _ = product
    first, second = create(service, "first"), create(service, "second")
    service.assign_role(first.id, "ADMINISTRATOR", reason="Synthetic")
    with pytest.raises(LastAdministratorError, match="last active"):
        service.disable_user(first.id)
    with pytest.raises(LastAdministratorError, match="last active"):
        service.revoke_role(first.id, "ADMINISTRATOR", reason="Synthetic")
    service.assign_role(second.id, "ADMINISTRATOR", reason="Synthetic")

    assert _race(
        lambda: service.disable_user(first.id),
        lambda: service.revoke_role(second.id, "ADMINISTRATOR", reason="Synthetic"),
        error=LastAdministratorError,
    ) == [False, True]
    assert sum(
        RoleName.ADMINISTRATOR in service.get_active_roles(person.id)
        for person in (first, second)
    ) == 1
