"""Provision the first administrator against the explicitly configured product database."""

import argparse
import os
import sys
import warnings
from getpass import GetPassWarning, getpass

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from argon2.exceptions import HashingError
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from auth.passwords import PasswordPolicyError
from auth.service import AccountError, AccountService
from migration_tools import configure_sqlite_foreign_keys, migration_config, normalize_database_url


def main(argv=None):
    parser = argparse.ArgumentParser(description="Provision the first SEC450 administrator")
    parser.parse_args(argv)
    raw_url = os.environ.get("DATABASE_URL")
    if not raw_url or not raw_url.strip():
        print("Set DATABASE_URL explicitly to the intended product database", file=sys.stderr)
        return 1

    engine = None
    try:
        url = make_url(normalize_database_url(raw_url))
        if url.get_backend_name() not in {"sqlite", "postgresql"} or not url.database:
            print("DATABASE_URL must select a persistent SQLite or PostgreSQL database", file=sys.stderr)
            return 1
        if url.get_backend_name() == "sqlite" and (
            ":memory:" in url.database or url.query.get("mode") == "memory"
        ):
            print("Select a persistent SQLite file", file=sys.stderr)
            return 1
        engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
        configure_sqlite_foreign_keys(engine)
        expected = set(ScriptDirectory.from_config(migration_config()).get_heads())
        with engine.connect() as connection:
            actual = set(MigrationContext.configure(connection).get_current_heads())
        if actual != expected:
            print("Run python -m migration_tools upgrade on this database first", file=sys.stderr)
            return 1
        username = input("Username: ")
        email = input("Email: ")
        display_name = input("Display name: ")
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("Password: ")
            confirmation = getpass("Confirm password: ")
        if password != confirmation:
            print("Passwords do not match", file=sys.stderr)
            return 1
        AccountService(engine).bootstrap_administrator(
            username=username, email=email, display_name=display_name, password=password,
        )
    except (EOFError, KeyboardInterrupt, GetPassWarning):
        print("Provisioning cancelled or secure password input unavailable", file=sys.stderr)
        return 1
    except (AccountError, PasswordPolicyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (SQLAlchemyError, HashingError, ValueError):
        print("Provisioning failed. Check the configured database and migration status", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()
    print("Administrator account created")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
