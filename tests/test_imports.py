"""Each module must import on its own. In one test run, modules imported earlier can hide a
circular import that breaks a program importing only that module (as the push agent will)."""
import pkgutil
import subprocess
import sys

import pytest

import memory_ingest

MODULES = sorted(
    m.name for m in pkgutil.walk_packages(memory_ingest.__path__, "memory_ingest.") if not m.name.endswith("__main__")
)


@pytest.mark.parametrize("module", MODULES)
def test_imports_on_its_own(module):
    if module.startswith("memory_ingest.web"):
        pytest.importorskip("fastapi")
    r = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
