from uuid import UUID
from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from auth.models import User, RoleName
from auth.service import AccountService, AccountError
from auth.passwords import PasswordPolicyError
from auth.permissions import admin_access
from auth.web import require_authenticated_user, require_csrf
from fastapi.responses import JSONResponse


class NewAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=64)
    email: str = Field(max_length=254)
    display_name: str = Field(max_length=200)
    password: str = Field(max_length=1024)


class RoleChange(BaseModel):
    role: RoleName
    reason: str = Field(default="", max_length=2000)


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


class PasswordReset(BaseModel):
    password: str = Field(max_length=1024)


def mount_admin(app, engine):
    service = AccountService(engine)

    def read_admin(actor=Depends(require_authenticated_user)):
        if RoleName.ADMINISTRATOR not in actor.roles:
            raise HTTPException(403, "Administrator required")
        return actor

    def perform(fn):
        try:
            return fn()
        except (AccountError, PasswordPolicyError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/account/password", include_in_schema=False)
    def change_password(data: PasswordChange, actor=Depends(require_csrf)):
        perform(lambda: service.change_password(actor.id, data.current_password, data.new_password))
        response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        response.delete_cookie(app.state.session_cookie, path="/", secure=app.state.auth_origin.startswith("https://"), httponly=True, samesite="lax")
        return response

    @app.get("/accounts", dependencies=[Depends(read_admin)], include_in_schema=False)
    def accounts():
        with Session(engine) as session:
            return [{"id": str(u.id), "username": u.username, "email": u.email,
                     "display_name": u.display_name, "active": u.is_active,
                     "roles": sorted(service.get_active_roles(u.id))}
                    for u in session.scalars(select(User).order_by(User.username))]

    @app.post("/accounts", dependencies=[Depends(admin_access)], status_code=201, include_in_schema=False)
    def create(data: NewAccount):
        user = perform(lambda: service.create_user(**data.model_dump()))
        return {"id": str(user.id)}

    @app.post("/accounts/{uid}/grant", include_in_schema=False)
    def grant(uid: UUID, data: RoleChange, actor=Depends(admin_access)):
        perform(lambda: service.assign_role(uid, data.role, reason=data.reason.strip() or "No reason supplied", granted_by=actor.id))
        return {"ok": True}

    @app.post("/accounts/{uid}/revoke", include_in_schema=False)
    def revoke(uid: UUID, data: RoleChange, actor=Depends(admin_access)):
        perform(lambda: service.revoke_role(uid, data.role, reason=data.reason.strip() or "No reason supplied", revoked_by=actor.id))
        return {"ok": True}

    @app.post("/accounts/{uid}/disable", dependencies=[Depends(admin_access)], include_in_schema=False)
    def disable(uid: UUID):
        perform(lambda: service.disable_user(uid))
        return {"ok": True}

    @app.post("/accounts/{uid}/enable", dependencies=[Depends(admin_access)], include_in_schema=False)
    def enable(uid: UUID):
        perform(lambda: service.enable_user(uid))
        return {"ok": True}

    @app.post("/accounts/{uid}/password", dependencies=[Depends(admin_access)], include_in_schema=False)
    def reset(uid: UUID, data: PasswordReset):
        perform(lambda: service.update_password(uid, data.password))
        return {"ok": True}
