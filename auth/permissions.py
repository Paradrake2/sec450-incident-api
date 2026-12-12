"""Authorization for incident routes, separate from isolated course stores."""
from fastapi import HTTPException, Request
from sqlalchemy.engine import Engine
from auth.models import RoleName
from auth.web import require_authenticated_user, require_csrf

READ = frozenset(RoleName)
SUBMIT = READ
REVIEW = frozenset({RoleName.REVIEWER, RoleName.ADMINISTRATOR})
ADMIN = frozenset({RoleName.ADMINISTRATOR})


def require_roles(roles, *, write=False):
    def authorize(request: Request):
        # Only a server-installed course context may bypass product auth.
        # Never infer isolation from a header or a URL supplied by a client.
        if hasattr(request.state, "system_test_engine"):
            if not isinstance(request.state.system_test_engine, Engine):
                raise HTTPException(500, {"error": "TEST_CONTEXT_ERROR",
                                          "message": "Invalid isolated request context"})
            return None
        if not hasattr(request.app.state, "auth_sessions"):
            raise HTTPException(401, {"error": "AUTHENTICATION_REQUIRED",
                                      "message": "Authentication is required"})
        user = require_authenticated_user(request)
        if not roles.intersection(user.roles):
            raise HTTPException(403, {"error": "FORBIDDEN",
                                      "message": "Insufficient permissions"})
        if write:
            user = require_csrf(request)
            if not roles.intersection(user.roles):
                raise HTTPException(403, {"error": "FORBIDDEN",
                                          "message": "Insufficient permissions"})
        return user
    return authorize


read_access = require_roles(READ)
submit_access = require_roles(SUBMIT, write=True)
review_access = require_roles(REVIEW, write=True)
admin_access = require_roles(ADMIN, write=True)
