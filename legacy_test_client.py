"""Exercise legacy business rules independently of product authentication.

Only imported by tests. Real product and course integration tests use the
unmodified FastAPI client and exercise authorization and session isolation.
"""
from contextlib import ExitStack
from fastapi.testclient import TestClient as RawTestClient
from auth.permissions import read_access, submit_access, review_access, admin_access


class TestClient(RawTestClient):
    def __enter__(self):
        self._legacy_stack = ExitStack()
        overrides = self.app.dependency_overrides
        missing = object()
        for dependency in (read_access, submit_access, review_access, admin_access):
            previous = overrides.get(dependency, missing)
            def restore(dep=dependency, old=previous):
                if old is missing:
                    overrides.pop(dep, None)
                else:
                    overrides[dep] = old
            self._legacy_stack.callback(restore)
            overrides[dependency] = lambda: None
        try:
            return super().__enter__()
        except BaseException:
            self._legacy_stack.close()
            raise

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self._legacy_stack.close()
