"""Bootstrap CLI and transactional provisioning against disposable stores."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import create_admin
from auth.models import RoleName, User, UserRole
from auth.service import AccountService, BootstrapUnavailableError
from migration_tools import upgrade_database
from testing_database import disposable_engine

PASSWORD = "a synthetic bootstrapping password"


@pytest.fixture
def product(tmp_path, monkeypatch):
    with disposable_engine(tmp_path) as engine:
        upgrade_database(engine)
        monkeypatch.setenv("DATABASE_URL", engine.url.render_as_string(hide_password=False))
        # Use the disposable engine and its explicit PostgreSQL routing, when opted in.
        monkeypatch.setattr(create_admin, "create_engine", lambda url, **kwargs: engine)
        yield engine


def _input(monkeypatch, name="Root", email="root@example.test", password=PASSWORD, confirm=PASSWORD):
    text = iter([name, email, "Synthetic administrator"])
    hidden = iter([password, confirm])
    monkeypatch.setattr("builtins.input", lambda prompt: next(text))
    monkeypatch.setattr(create_admin, "getpass", lambda prompt: next(hidden))


def _counts(engine):
    with Session(engine) as session:
        return tuple(session.scalar(select(func.count()).select_from(table)) for table in (User, UserRole))


def test_cli_requires_explicit_configuration(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert create_admin.main([]) == 1
    assert "Set DATABASE_URL explicitly" in capsys.readouterr().err


def test_cli_requires_migrated_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + (tmp_path / "unmigrated.db").as_posix())
    assert create_admin.main([]) == 1
    assert "migration_tools upgrade" in capsys.readouterr().err


def test_cli_bootstraps_only_admin_once(product, monkeypatch, capsys):
    _input(monkeypatch)
    assert create_admin.main([]) == 0
    account_service = AccountService(product)
    admin = account_service.get_user_by_username("root")
    assert account_service.get_active_roles(admin.id) == {RoleName.ADMINISTRATOR}
    _input(monkeypatch, name="second", email="second@example.test")
    assert create_admin.main([]) == 1
    assert _counts(product) == (1, 1)
    output = capsys.readouterr()
    assert "Administrator account created" in output.out
    assert "already exists" in output.err
    assert PASSWORD not in output.out + output.err


@pytest.mark.parametrize("name,email,password,confirm", [
    ("invalid name", "root@example.test", PASSWORD, PASSWORD),
    ("root", "invalid-email", PASSWORD, PASSWORD),
    ("root", "root@example.test", "short", "short"),
    ("root", "root@example.test", PASSWORD, "different"),
])
def test_cli_invalid_input_leaves_database_empty(product, monkeypatch, name, email, password, confirm):
    _input(monkeypatch, name, email, password, confirm)
    assert create_admin.main([]) == 1
    assert _counts(product) == (0, 0)


@pytest.mark.parametrize("name,email", [("ROOT", "other@example.test"), ("other", "ROOT@example.test")])
def test_cli_rejects_existing_username_and_email(product, monkeypatch, name, email):
    AccountService(product).create_user(
        username="root", email="root@example.test", display_name="Existing", password=PASSWORD,
    )
    _input(monkeypatch, name, email)
    assert create_admin.main([]) == 1
    assert _counts(product) == (1, 0)


def test_failed_role_write_rolls_back_the_new_account(product, monkeypatch, capsys):
    _input(monkeypatch)

    def fail_assignment(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("INSERT INTO auth_user_roles"):
            raise IntegrityError(statement, parameters, RuntimeError("synthetic role write failure"))

    event.listen(product, "before_cursor_execute", fail_assignment)
    try:
        assert create_admin.main([]) == 1
    finally:
        event.remove(product, "before_cursor_execute", fail_assignment)
    assert _counts(product) == (0, 0)
    output = capsys.readouterr()
    assert "Provisioning failed" in output.err
    assert "synthetic role write failure" not in output.err


def test_concurrent_first_admin_provisioning_creates_one_account(product):
    service = AccountService(product)
    start = Barrier(2, timeout=10)

    def bootstrap(name):
        start.wait()
        try:
            return service.bootstrap_administrator(
                username=name, email=f"{name}@example.test",
                display_name="Synthetic administrator", password=PASSWORD,
            )
        except BootstrapUnavailableError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(bootstrap, ("first", "second")))
    assert sum(user is not None for user in outcomes) == 1
    assert _counts(product) == (1, 1)
