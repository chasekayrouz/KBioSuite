"""Shared fixtures of the Local BLAST tests.

Every test runs with ``KBLAST_LOCAL_HOME`` and ``KBIOSUITE_RESOURCES`` pointing below its own
temporary directory, so no test can read or write the developer's Library or shared
Resources. Real BLAST+ and the supervisor helper are opt-in fixtures.

This directory is a package (``local``): import its helpers relatively, for example
``from . import synthetic``. Without the package, this ``conftest`` would replace the module
named ``conftest`` that the NCBI tests in the parent directory import from.
"""

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INTEGRATION_ENV = "KBLAST_LOCAL_INTEGRATION"
BLAST_DIR_ENV = "KBLAST_BLAST_DIR"
SUPERVISOR_ENV = "KBLAST_SUPERVISOR"
# Read-only shared arm64 BLAST+ generation used for real-engine tests on a development Mac.
SHARED_BLAST = (
    Path.home()
    / "Library/Application Support/KBioSuite/Resources/tools/blast"
    / "2.17.0+-b27ea28553cab89d/bin"
)
DEVELOPMENT_SUPERVISOR = ROOT / "build.noindex" / "dev" / "kblast-supervisor"
TOOLS = (
    "blastn", "blastp", "blastx", "tblastn", "tblastx", "makeblastdb", "blast_formatter",
    "blastdbcmd",
)


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    """Point both roots at this test's temporary directory. Neither is created: code under
    test creates the Local root itself, and a missing Resources root means "no shared
    record". The Local root's name holds a space and quotes because the real one always
    holds a space."""
    home = tmp_path / "Kblast \"Local\" user's home"
    resources = tmp_path / "no-shared-resources"
    monkeypatch.setenv("KBLAST_LOCAL_HOME", str(home))
    monkeypatch.setenv("KBIOSUITE_RESOURCES", str(resources))
    return home, resources


@pytest.fixture
def local_home(isolated_environment) -> Path:
    """The isolated Local root (not yet created)."""
    return isolated_environment[0]


@pytest.fixture
def resources_root(isolated_environment) -> Path:
    """The isolated shared-Resources root (not yet created)."""
    return isolated_environment[1]


@pytest.fixture(scope="session")
def blast_bin() -> Path:
    """Folder of the real BLAST+ tools, only when ``KBLAST_LOCAL_INTEGRATION=1``.

    ``KBLAST_BLAST_DIR`` overrides the shared generation. Without the flag the test is
    skipped; with the flag a missing or incomplete folder fails, so an integration run can
    never pass by silently skipping.
    """
    if os.environ.get(INTEGRATION_ENV) != "1":
        pytest.skip(f"set {INTEGRATION_ENV}=1 to run real BLAST+ tests")
    folder = Path(os.environ.get(BLAST_DIR_ENV) or SHARED_BLAST)
    missing = [name for name in TOOLS if not os.access(folder / name, os.X_OK)]
    if missing:
        pytest.fail(f"BLAST+ tools missing from {folder}: {', '.join(missing)}")
    return folder


@pytest.fixture(scope="session")
def supervisor() -> Path:
    """The development supervisor helper: ``KBLAST_SUPERVISOR`` or the checkout's
    ``build.noindex/dev/kblast-supervisor`` (built by ``scripts/kblast/build-supervisor.py``).
    Skipped when absent, except in an integration run, where it is required."""
    path = Path(os.environ.get(SUPERVISOR_ENV) or DEVELOPMENT_SUPERVISOR)
    if path.is_file() and os.access(path, os.X_OK):
        return path
    if os.environ.get(INTEGRATION_ENV) == "1":
        pytest.fail(f"supervisor helper missing: {path}")
    pytest.skip(f"supervisor helper not built: {path}")
