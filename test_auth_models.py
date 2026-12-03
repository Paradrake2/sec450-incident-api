"""Account schema, review history, and product/course isolation."""

import os
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from auth.models import Role, RoleName, User, UserRole, UserSession, utc_now
from auth.service import AccountService
from course_system import create_course_app
from main import IncidentRow, ReviewRow, create_incident_app, initialize_course_database
from migration_tools import AUTH_TABLES, migration_config, upgrade_database
from system_sessions import SystemSessionRegistry, course_store_factory
from testing_database import disposable_engine

PASSWORD = "synthetic password for schema checks"


@pytest.fixture
def product(tmp_path):
    with disposable_engine(tmp_path) as engine:
        upgrade_database(engine)
        yield engine


def test_predefined_roles_are_initialized_idempotently(product):
    revision = ScriptDirectory.from_config(migration_config()).get_current_head()
    migration = ScriptDirectory.from_config(migration_config()).get_revision(revision).module
    with product.begin() as connection:
        roles = sa.select(Role.__table__).order_by(Role.id)
        before = connection.execute(roles).all()
        migration._seed_roles(connection, Role.__table__)
        assert connection.execute(roles).all() == before
    upgrade_database(product)
    assert AUTH_TABLES <= set(sa.inspect(product).get_table_names())
    with Session(product) as session:
        assert set(session.scalars(sa.select(Role.name))) == set(RoleName)
        assert session.scalar(sa.select(sa.func.count()).select_from(User)) == 0
        assert session.scalar(sa.select(sa.func.count()).select_from(UserRole)) == 0


def test_database_enforces_session_and_role_constraints(product):
    now = utc_now()
    with pytest.raises(sa.exc.IntegrityError), Session(product) as session, session.begin():
        session.add(UserSession(
            user_id=uuid4(), token_hash="b" * 64, created_at=now, expires_at=now + timedelta(hours=1),
        ))
    account = AccountService(product).bootstrap_administrator(
        username="owner", email="owner@example.test", display_name="Synthetic", password=PASSWORD,
    )
    assert isinstance(account.id, UUID)
    with pytest.raises(ValueError, match="cannot be changed"):
        account.id = uuid4()
    with pytest.raises(sa.exc.IntegrityError), Session(product) as session, session.begin():
        session.add(UserRole(
            user_id=account.id, role_id=987654, grant_reason="Synthetic unknown role",
        ))
    with pytest.raises(sa.exc.IntegrityError), Session(product) as session, session.begin():
        session.add(UserRole(
            user_id=account.id, role_id=session.scalar(sa.select(Role.id).where(Role.name == "REVIEWER")),
            granted_by=uuid4(), grant_reason="Synthetic unknown actor",
        ))
    with pytest.raises(sa.exc.IntegrityError), Session(product) as session, session.begin():
        session.add(User(
            username="OWNER", email="another@example.test", display_name="Synthetic",
            password_hash="unused synthetic password field",
        ))
    with Session(product) as session, session.begin():
        session.add(UserSession(
            user_id=account.id, token_hash="b" * 64, created_at=now, expires_at=now + timedelta(hours=1),
        ))
    with pytest.raises(sa.exc.IntegrityError), Session(product) as session, session.begin():
        session.add(UserSession(
            user_id=account.id, token_hash="b" * 64, created_at=now, expires_at=now + timedelta(hours=1),
        ))


def test_course_requests_cannot_read_product_accounts_or_reference_them(product, tmp_path):
    service = AccountService(product)
    admin = service.bootstrap_administrator(
        username="owner", email="owner@example.test", display_name="Synthetic", password=PASSWORD,
    )
    now = utc_now()
    with Session(product) as session, session.begin():
        session.add(UserSession(
            user_id=admin.id, token_hash="a" * 64, created_at=now, expires_at=now + timedelta(hours=1),
        ))

    registry = SystemSessionRegistry(
        course_store_factory(os.environ.get("TEST_DATABASE_URL"), temporary_root=tmp_path),
        initialize_course_database,
    )
    course = create_course_app(incident_app=create_incident_app(product), registry=registry)
    with TestClient(course) as client:
        setup = client.post("/test/setup", json={"session_id": "auth-isolation", "setup": {}})
        assert setup.status_code == 201
        incident = client.post("/api/v1/incidents", json={
            "title": "Synthetic case", "log": "ordinary access", "occurredAt": "2026-10-16T12:00:00Z",
        }).json()
        identifier = incident["id"]
        assert client.post(f"/api/v1/incidents/{identifier}/assessment").status_code == 200
        review = client.post(f"/api/v1/incidents/{identifier}/review", json={
            "decision": "NOT_MATERIAL", "reviewer": admin.username,
        })
        assert review.status_code == 200
        history = client.get(f"/api/v1/incidents/{identifier}/reviews").json()
        assert history[0]["reviewer"] == admin.username
        assert "reviewer_user_id" not in history[0] and "reviewerUserId" not in history[0]

        with registry.request_lease("auth-isolation") as engine:
            assert AUTH_TABLES & set(sa.inspect(engine).get_table_names()) == {"auth_users"}
            with Session(engine) as session:
                assert session.get(User, admin.id) is None
                assert session.scalar(sa.select(ReviewRow.reviewer_user_id)) is None
            with pytest.raises(sa.exc.IntegrityError), Session(engine) as session, session.begin():
                session.execute(sa.update(ReviewRow).values(reviewer_user_id=admin.id))

    assert service.get_active_roles(admin.id) == {RoleName.ADMINISTRATOR}
    with Session(product) as session:
        assert session.get(IncidentRow, identifier) is None
        assert session.scalar(sa.select(sa.func.count()).select_from(UserSession)) == 1
