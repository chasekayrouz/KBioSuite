#!/usr/bin/env python3
"""Build the Kblast process supervisor for development and tests.

Compiles ``apps/kblast-supervisor/main.c`` into ``build.noindex/dev/kblast-supervisor`` (ignored
by Git) and prints that path. The helper is rebuilt only when it is missing or older than its
source, this script or the suite's version file, which supplies the deployment target. Release
bundles get their own copy from ``scripts/build_apps.py``.
"""

import argparse
import os
import runpy
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "apps" / "kblast-supervisor" / "main.c"
VERSION = ROOT / "src" / "kbiosuite" / "version.py"
OUTPUT = ROOT / "build.noindex" / "dev" / "kblast-supervisor"


def minimum_macos():
    """Load the suite's deployment target without requiring an installed package."""
    return runpy.run_path(str(VERSION))["MINIMUM_MACOS"]


def command(output):
    return [
        "clang", "-O2", "-Wall", "-Wextra", "-Werror",
        "-target", f"arm64-apple-macos{minimum_macos()}",
        str(SOURCE), "-o", str(output),
    ]


def stale(output):
    try:
        built = output.stat().st_mtime_ns
    except FileNotFoundError:
        return True
    return any(path.stat().st_mtime_ns > built for path in (SOURCE, VERSION, Path(__file__)))


def build(output=OUTPUT, force=False):
    if force or stale(output):
        output.parent.mkdir(parents=True, exist_ok=True)
        # Compile beside the target and rename, so a concurrent test run never executes a
        # half-written helper.
        temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
        try:
            subprocess.run(command(temporary), check=True)
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="rebuild even when up to date")
    parser.add_argument("--output", type=Path, default=OUTPUT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        print(build(args.output.resolve(), args.force))
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Could not build the Kblast supervisor: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
