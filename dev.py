#!/usr/bin/env python3
"""Project tasks, like `npm run`: works the same on Windows, macOS and Linux.

    python dev.py setup        create .venv and install memory-ingest with web and dev extras
    python dev.py dev          web interface with auto-reload while you edit code
    python dev.py serve        web interface as users run it
    python dev.py test         run the tests (extra arguments go to pytest)
    python dev.py lint         check style and common mistakes (ruff)
    python dev.py fix          fix what the linter can fix automatically
    python dev.py check        lint + test, as CI runs them
    python dev.py build        build the wheel and source package into dist/
    python dev.py docker       build the Docker image and run it on http://localhost:8765
    python dev.py clean        delete build output and caches (add --all to also delete .venv)
    python dev.py cli ARGS     run any memory-ingest command, e.g. `python dev.py cli list`

On Windows use `py dev.py ...` if `python` is not found. Every task except `setup` and
`clean` creates the virtual environment first if it is missing, so `python dev.py dev` is
enough on a fresh clone.

Settings: the web tasks pick exports from ./imports unless MEMORY_INGEST_IMPORT_DIR is set
or you pass --import-dir; anything after the task name is passed through, e.g.
`python dev.py dev --import-dir C:/Users/me/Downloads --port 9000`.

Only the standard library is used here, so this file runs before anything is installed.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
MIN_PYTHON = (3, 11)
BIN = VENV / ("Scripts" if os.name == "nt" else "bin")
PY = BIN / ("python.exe" if os.name == "nt" else "python")
STAMP = VENV / ".memory-ingest-installed"  # pyproject.toml contents at the last install


def say(msg: str) -> None:
    print(f"\033[1m» {msg}\033[0m" if sys.stdout.isatty() and os.name != "nt" else f">> {msg}", flush=True)


def run(*cmd: str | Path, env: dict | None = None) -> int:
    """Run a command in the project folder and return its exit code (Ctrl+C included)."""
    try:
        return subprocess.call([str(c) for c in cmd], cwd=ROOT, env={**os.environ, **(env or {})})
    except KeyboardInterrupt:
        return 130


def need(code: int) -> None:
    if code:
        sys.exit(code)


# --------------------------------------------------------------------------- environment

def setup(_: list[str] | None = None, *, quiet: bool = False) -> int:
    if sys.version_info < MIN_PYTHON:
        print(f"memory-ingest needs Python {'.'.join(map(str, MIN_PYTHON))} or newer; this is "
              f"{sys.version.split()[0]}. On Windows try `py -3.12 dev.py setup`.", file=sys.stderr)
        return 1
    if not PY.exists():
        say(f"creating virtual environment in {VENV.name}/ (Python {sys.version.split()[0]})")
        venv.EnvBuilder(with_pip=True, upgrade_deps=False).create(VENV)
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if STAMP.exists() and STAMP.read_text(encoding="utf-8") == pyproject:
        if not quiet:
            say("dependencies are up to date")
        return 0
    say("installing memory-ingest (editable) with the web and dev extras")
    need(run(PY, "-m", "pip", "install", "--quiet", "--upgrade", "pip"))
    code = run(PY, "-m", "pip", "install", "--quiet", "-e", ".[web,dev]")
    if code == 0:
        STAMP.write_text(pyproject, encoding="utf-8")
        say("ready: try `python dev.py dev` or `python dev.py test`")
    return code


def ensure() -> None:
    """Create or update the virtual environment when needed, quietly otherwise."""
    need(setup(quiet=True))


def tool(name: str) -> Path:
    exe = BIN / (f"{name}.exe" if os.name == "nt" else name)
    return exe if exe.exists() else Path(name)


def with_import_dir(args: list[str]) -> list[str]:
    if "--import-dir" in args or os.environ.get("MEMORY_INGEST_IMPORT_DIR"):
        return args
    imports = ROOT / "imports"
    imports.mkdir(exist_ok=True)
    return ["--import-dir", str(imports), *args]


# --------------------------------------------------------------------------- tasks

def dev(args: list[str]) -> int:
    ensure()
    return run(PY, "-m", "memory_ingest", "serve", "--reload", *with_import_dir(args))


def serve(args: list[str]) -> int:
    ensure()
    return run(PY, "-m", "memory_ingest", "serve", *with_import_dir(args))


def test(args: list[str]) -> int:
    ensure()
    return run(PY, "-m", "pytest", *(args or ["-q"]))


def lint(args: list[str]) -> int:
    ensure()
    return run(tool("ruff"), "check", ".", *args)


def fix(args: list[str]) -> int:
    ensure()
    return run(tool("ruff"), "check", "--fix", ".", *args)


def check(args: list[str]) -> int:
    ensure()
    say("lint")
    code = run(tool("ruff"), "check", ".")
    say("tests")
    return run(PY, "-m", "pytest", "-q", *args) or code


def build(args: list[str]) -> int:
    ensure()
    shutil.rmtree(ROOT / "dist", ignore_errors=True)
    code = run(PY, "-m", "build", *args)
    if code == 0:
        say("built: " + ", ".join(p.name for p in sorted((ROOT / "dist").iterdir())))
    return code


def docker(args: list[str]) -> int:
    if not shutil.which("docker"):
        print("Docker is not installed or not on PATH.", file=sys.stderr)
        return 1
    say("building image memory-ingest:dev")
    need(run("docker", "build", "-t", "memory-ingest:dev", "."))
    imports = Path(os.environ.get("MEMORY_INGEST_IMPORT_DIR") or ROOT / "imports").resolve()
    imports.mkdir(exist_ok=True)
    say(f"running on http://localhost:8765 with {imports} as the import folder (Ctrl+C to stop)")
    return run("docker", "run", "--rm", "-it", "-p", "127.0.0.1:8765:8765",
               "-v", "memory-ingest-dev:/data", "-v", f"{imports}:/imports:ro",
               "--add-host", "host.docker.internal:host-gateway", *args, "memory-ingest:dev")


def clean(args: list[str]) -> int:
    targets = [ROOT / "dist", ROOT / "build", ROOT / ".pytest_cache", ROOT / ".ruff_cache",
               *ROOT.glob("*.egg-info"), *ROOT.rglob("__pycache__")]
    if "--all" in args:
        targets.append(VENV)
    for t in targets:
        if t.exists() and VENV not in t.parents:
            shutil.rmtree(t, ignore_errors=True)
            print(f"removed {t.relative_to(ROOT)}")
    return 0


def cli(args: list[str]) -> int:
    ensure()
    return run(PY, "-m", "memory_ingest", *args)


TASKS = {"setup": setup, "dev": dev, "serve": serve, "test": test, "lint": lint, "fix": fix,
         "check": check, "build": build, "docker": docker, "clean": clean, "cli": cli}


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help") or sys.argv[1] not in TASKS:
        print(__doc__.strip())
        if len(sys.argv) >= 2 and sys.argv[1] not in ("-h", "--help", "help"):
            print(f"\nunknown task {sys.argv[1]!r}", file=sys.stderr)
            return 2
        return 0
    return TASKS[sys.argv[1]](sys.argv[2:]) or 0


if __name__ == "__main__":
    sys.exit(main())
