"""Session-scoped source line measurement for the isolated course API.

coverage.py supplies executable statement inventories; Python's line tracer
records hits only while a selected isolated request owns its session lease.
No report contents, request data, source lines or file paths leave the service.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
import os
import sys
import threading

from coverage import Coverage

from testing_protocol import CoverageMeasure

ROOT = Path(__file__).resolve().parent
# Full executable statements in the course incident implementation, including
# unexecuted startup and product-only branches within these shared modules.
SOURCE_FILES = (
    "main.py", "incident_store.py", "evidence_store.py", "request_models.py",
    "request_preparation.py", "triage.py", "disclosure_templates.py",
    "contract_schemas.py", "auth/permissions.py", "course_system.py",
    "system_sessions.py", "course_fixtures.py",
)
_active = ContextVar("course_line_hits", default=None)


@lru_cache(maxsize=2048)
def _filename(name):
    return os.path.normcase(os.path.abspath(name))


class CourseLineCoverage:
    def __init__(self):
        analyzer = Coverage(config_file=False, data_file=None)
        self.statements = {
            _filename(str(ROOT / name)): frozenset(analyzer.analysis2(str(ROOT / name))[1])
            for name in SOURCE_FILES
        }
        self.total = sum(map(len, self.statements.values()))
        self.enabled = False

    def trace(self, frame, event, arg):
        if event != "call":
            return None
        filename = _filename(frame.f_code.co_filename)
        if filename not in self.statements:
            return None
        statements = self.statements[filename]

        def line_trace(frame, event, arg):
            if event == "line":
                selected = _active.get()
                if selected is not None and selected[0] is self and frame.f_lineno in statements:
                    selected[1].add((filename, frame.f_lineno))
            return line_trace

        return line_trace

    @contextmanager
    def lifespan(self):
        # Do not replace a debugger or pytest-cov tracer. In that environment
        # return unknown instead of claiming a partial trace is authoritative.
        if sys.gettrace() is not None or threading.gettrace() is not None:
            yield
            return
        self.enabled = True
        previous_thread = threading.gettrace()
        previous_current = sys.gettrace()
        threading.settrace(self.trace)
        sys.settrace(self.trace)
        try:
            yield
        finally:
            self.enabled = False
            sys.settrace(previous_current)
            threading.settrace(previous_thread)

    @contextmanager
    def request(self, hits):
        token = _active.set((self, hits) if self.enabled else None)
        try:
            yield
        finally:
            _active.reset(token)

    def measure(self, hits):
        if not self.enabled:
            return CoverageMeasure(covered=None, total=None, basis="Course line tracing is inactive or another tracer is installed")
        return CoverageMeasure(
            covered=len(hits), total=self.total,
            basis="Unique executed Python statements during this isolated session's requests; full statement inventory of the 12 course implementation modules listed in docs/measured-coverage.md; startup, setup and other sessions are not credited. Worker threads created before instrumentation may be undercounted.",
        )
