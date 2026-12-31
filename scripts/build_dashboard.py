#!/usr/bin/env python3
"""Build the dashboard's browser libraries into assets/dashboard/dist/, unless they are.

The page's own scripts are served as written. The npm packages it uses are not: this
installs the versions package-lock.json pins into a temporary directory, so a
development checkout's node_modules is left alone, runs scripts/build.mjs there, and
moves the results into place. The dashboard does this when it starts, ``make deploy``
before it restarts anything, and tox before the browser tests.

Standard library only and no sibling imports: scripts/deploy.py runs it with ``python3 -I``.
"""

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = Path("assets/dashboard/dist")
INPUTS = ("package.json", "package-lock.json", "scripts/build.mjs")
STAMP = ".built-from"
COMMAND = (
    "npm ci --omit=dev --ignore-scripts --no-audit --no-fund --loglevel=error"
    " && npm run --silent build"
)
TIMEOUT = 300
ERROR_CHARS = 2000


class BuildError(Exception):
    """A build that failed; its message is what the person is told."""


def wanted(root=ROOT):
    """Names the build that the checkout's lockfile and build script give."""
    digest = hashlib.sha256()
    for name in INPUTS:
        content = (root / name).read_bytes()
        digest.update(f"{name} {len(content)}\n".encode() + content)
    return digest.hexdigest()


def current(root=ROOT):
    try:
        return (root / DIST / STAMP).read_text() == wanted(root)
    except OSError:
        return False


def shell():
    if shutil.which("npm"):
        return ["/bin/sh", "-c"]
    # Under launchd PATH is minimal; a login shell has the user's.
    return [os.environ.get("SHELL") or "/bin/sh", "-lc"]


def run(directory, timeout):
    try:
        process = subprocess.Popen(
            [*shell(), COMMAND],
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise BuildError(f"Cannot run npm: {exc}") from None
    try:
        output, _ = process.communicate(timeout=timeout)
    except BaseException as exc:
        # npm's own children too, which would keep writing into the directory.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise BuildError(f"npm did not finish within {timeout} seconds") from None
        raise
    if process.returncode:
        raise BuildError(output.strip()[-ERROR_CHARS:] or f"npm exited with {process.returncode}")


def build(root=ROOT, timeout=TIMEOUT):
    """Bring the build up to date; whether there was anything to do."""
    if current(root):
        return False
    stamp = wanted(root)
    with tempfile.TemporaryDirectory(prefix="babysit-build-") as temporary:
        work = Path(temporary)
        for name in INPUTS:
            (work / name).parent.mkdir(exist_ok=True)
            shutil.copyfile(root / name, work / name)
        run(work, timeout)
        built = sorted((work / DIST).glob("*.js"))
        if not built:
            raise BuildError("The build wrote no files")
        (work / DIST / STAMP).write_text(stamp)
        target = root / DIST
        target.mkdir(parents=True, exist_ok=True)
        # Each file is replaced whole, as a dashboard may be serving it; the stamp last.
        for path in [*built, work / DIST / STAMP]:
            fresh = target / f".{path.name}.{os.getpid()}.tmp"
            shutil.copyfile(path, fresh)
            fresh.replace(target / path.name)
    return True


def main():
    try:
        print(
            "Built the dashboard's libraries"
            if build()
            else "The dashboard's libraries are current"
        )
    except (BuildError, OSError) as exc:
        raise SystemExit(f"Cannot build the dashboard's libraries: {exc}") from None


if __name__ == "__main__":
    sys.exit(main())
