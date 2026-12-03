"""Personal installer transaction tests use only disposable source, suites and receipts."""

import hashlib
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import install_local as installer
import install_provenance as provenance
import pytest


def git(root, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                root,
                *args,
            ],
            env=provenance.git_env(),
        )
        .decode()
        .strip()
    )


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def record(path, data):
    write(path, json.dumps(data, indent=2).encode() + b"\n")


def revision(repo, number, version):
    text = f'__version__ = "{version}"\nMINIMUM_MACOS = "26.0"\n'
    if number is not None:
        text += f"BUILD_NUMBER = {number}\n"
    write(repo / provenance.VERSION_FILE, text.encode())
    git(repo, "add", ".")
    git(repo, "commit", "-qm", version)
    return git(repo, "rev-parse", "HEAD")


def make_suite(repo, dest, commit):
    version, build, floor = provenance.numbers(repo, commit)
    _, hashes = provenance.committed_inputs(repo, commit, version if build is None else None)
    for name, identifier in provenance.APPS.items():
        contents = dest / f"{name}.app/Contents"
        info = dict(
            CFBundlePackageType="APPL",
            CFBundleIdentifier=identifier,
            CFBundleExecutable=name,
            CFBundleVersion=version if build is None else str(build),
            CFBundleShortVersionString=version,
            LSMinimumSystemVersion=floor,
            KBioSuiteSourceCommit=commit,
            KBioSuiteSourceDirty=False,
        )
        write(contents / "Info.plist", plistlib.dumps(info))
        write(contents / "MacOS" / name, b"offline fixture")
        (contents / "MacOS" / name).chmod(0o755)
        write(contents / "Resources/Notices/LICENSE", (repo / "LICENSE").read_bytes())
        (contents / "Resources/license-link").symlink_to("Notices/LICENSE")
    app = dest / "Kstack.app"
    runtime = app / provenance.MMSEQS
    binary = runtime / "bin/mmseqs"
    write(binary, b"signed mmseqs fixture")
    license_file = runtime / "LICENSE.md"
    write(license_file, (repo / "licenses/mmseqs2/LICENSE.md").read_bytes())
    setup = runtime / "provenance.json"
    record(setup, provenance.MMSEQS_PIN)

    def entry(file):
        return {
            "path": str(file.relative_to(app)),
            "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
        }

    pin = provenance.MMSEQS_PIN
    tool = dict(
        **entry(binary),
        version=pin["version"],
        architecture="arm64",
        archive_sha256=pin["archive_sha256"],
        thinned_sha256=pin["binary_sha256"],
        licenses=[entry(license_file)],
        provenance=entry(setup),
    )
    manifest = dict(
        source=dict(commit=commit, dirty=False, files_sha256=hashes),
        version=version,
        apps=provenance.APPS,
        built_utc="fixture",
        python={"implementation": "CPython"},
        bundled_tools={"Kstack": {"mmseqs": tool}},
    )
    if build is not None:
        manifest["build"] = build
    record(dest / provenance.MANIFEST, manifest)
    return dest


@pytest.fixture
def project(tmp_path, monkeypatch):
    scratch = tmp_path.resolve() / "fixture.noindex"
    root = scratch / "checkout"
    root.mkdir(parents=True)
    git(root, "init", "-qb", "main", "--template=")
    for path in provenance.BUILD_INPUTS:
        if path in {"src", "apps", "packaging", "resources", "licenses"}:
            path += "/file.txt"
        write(root / path, (path + "\n").encode())
    write(root / "licenses/mmseqs2/LICENSE.md", b"fixture license")
    old = revision(root, None, "0.7.0")
    new = revision(root, 1, "0.8.0")
    home = scratch / "owner"
    dest = home / "Applications/KBioSuite"
    dest.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(installer, "canonical", lambda: dest)
    monkeypatch.setattr(installer, "require_stopped", lambda dest: None)
    monkeypatch.setattr(installer, "require_idle", lambda path: None)
    registered = []
    monkeypatch.setattr(installer, "register", registered.append)
    monkeypatch.setattr(installer, "remove_registrations", lambda path: registered.remove(path))
    monkeypatch.setattr(provenance, "verify_signature", lambda app, bundle_id: None)
    return SimpleNamespace(
        root=root, old=old, new=new, scratch=scratch, dest=dest, registered=registered
    )


@pytest.fixture
def staged(project, monkeypatch):
    def build(root, commit, stage, install_only):
        suite = make_suite(root, stage / "candidate", commit)
        return suite, provenance.verify_suite(root, suite, expected_commit=commit)

    monkeypatch.setattr(installer, "candidate", build)
    return project


mac = pytest.mark.skipif(sys.platform != "darwin", reason="Darwin directory exchange and ditto ZIP")


@mac
def test_migrate_historical_suite_and_keep_verified_previous_on_identical_install(
    staged, monkeypatch
):
    p = staged
    make_suite(p.root, p.dest, p.old)
    record(p.dest / ".DS_Store", {"fixture": True})
    old = provenance.verify_suite(p.root, p.dest)
    receipt = installer.install(p.root)
    assert receipt["canonical"] and receipt["verified"] and receipt["build"] == 1
    previous = receipt["rollback"]
    assert all(previous[k] == v for k, v in old.items())
    receipt_file, archive = installer.sidecars(p.dest)
    assert previous["sha256"] == provenance.digest(archive)
    assert archive.stat().st_size > 0
    archive_state = archive.stat()
    original_receipt = receipt_file.read_bytes()
    monkeypatch.setattr(installer, "candidate", lambda *_: pytest.fail("identical source rebuilt"))
    assert installer.install(p.root) == installer.verify_export_install(p.root, p.new) == receipt
    assert receipt_file.read_bytes() == original_receipt
    assert os.path.samestat(archive.stat(), archive_state)
    assert p.registered == [p.dest]
    assert not list(p.dest.parent.glob(installer.STAGE_PREFIX + "*"))
    archive.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="Previous ZIP"):
        installer.verify_export_install(p.root, p.new)


@mac
@pytest.mark.parametrize(
    "failure",
    [
        "prior-zip",
        "installed-check",
        "registration",
        "archive",
        "receipt",
        "receipt-sync",
        "final-idle",
    ],
)
def test_every_publication_failure_preserves_original_receipt_archive_and_suite(
    staged, monkeypatch, failure
):
    p = staged
    make_suite(p.root, p.dest, p.old)
    previous = installer.install(p.root)
    third = revision(p.root, 2, "0.9.0")
    receipt, archive = installer.sidecars(p.dest)
    before = (receipt.read_bytes(), archive.read_bytes(), p.dest.stat().st_ino)
    if failure == "prior-zip":

        def fail(*_args):
            raise ValueError("injected")

        monkeypatch.setattr(installer, "archive_previous", fail)
    elif failure == "installed-check":
        verify = provenance.verify_suite

        def fail(root, suite, **kwargs):
            result = verify(root, suite, **kwargs)
            if suite == p.dest and result["source_commit"] == third:
                raise ValueError("injected")
            return result

        monkeypatch.setattr(provenance, "verify_suite", fail)
    elif failure == "registration":

        def fail(path):
            if provenance.read_json(path / provenance.MANIFEST)["source"]["commit"] == third:
                raise ValueError("injected")

        monkeypatch.setattr(installer, "register", fail)
    elif failure == "final-idle":

        def fail(_stage):
            if provenance.read_json(receipt)["source_commit"] == third:
                raise ValueError("injected")

        monkeypatch.setattr(installer, "require_idle", fail)
    elif failure == "receipt-sync":
        original_sync = installer.sync

        def fail(path):
            if path == p.dest.parent and provenance.read_json(receipt)["source_commit"] == third:
                raise ValueError("injected")
            original_sync(path)

        monkeypatch.setattr(installer, "sync", fail)
    else:
        replace = os.replace

        def fail(source, dest):
            if Path(source).name == ("previous.zip" if failure == "archive" else "install.json"):
                raise ValueError("injected")
            return replace(source, dest)

        monkeypatch.setattr(installer.os, "replace", fail)
    with pytest.raises(ValueError, match="injected"):
        installer.install(p.root)
    assert before == (receipt.read_bytes(), archive.read_bytes(), p.dest.stat().st_ino)
    assert installer.verify_export_install(p.root, previous["source_commit"]) == previous
    assert not list(p.dest.parent.glob(installer.STAGE_PREFIX + "*"))


@mac
def test_failed_first_install_unwinds_partial_registration_and_leaves_empty_destination(
    staged, monkeypatch
):
    calls = []

    def fail(dest):
        calls.append(("register", dest))
        raise ValueError("third registration failed")

    monkeypatch.setattr(installer, "register", fail)
    monkeypatch.setattr(
        installer, "remove_registrations", lambda dest: calls.append(("undo", dest))
    )
    with pytest.raises(ValueError, match="registration failed"):
        installer.install(staged.root)
    assert calls == [("register", staged.dest), ("undo", staged.dest)]
    assert list(staged.dest.parent.iterdir()) == []


@mac
def test_alternate_is_neither_registered_nor_eligible_for_export(staged):
    alt = staged.dest.parent / "Alternate"
    result = installer.install(staged.root, alt)
    assert result["canonical"] is False and result["destination"] == str(alt)
    assert not staged.registered
    assert not installer.sidecars(staged.dest)[0].exists()
    with pytest.raises(ValueError, match="everyday destination"):
        installer.verify_export_install(staged.root, staged.new)
    with pytest.raises(ValueError, match="canonical"):
        installer.install(staged.root, staged.dest)


@pytest.mark.parametrize(
    "damage", ["extra", "external-link", "source", "dirty", "bundle", "build", "tools", "signature"]
)
def test_reconciliation_cannot_adopt_damaged_legacy_install(project, monkeypatch, damage):
    p = project
    make_suite(p.root, p.dest, p.old)
    manifest_file = p.dest / provenance.MANIFEST
    manifest = provenance.read_json(manifest_file)
    if damage == "extra":
        (p.dest / "owner-data").mkdir()
    elif damage == "external-link":
        (p.dest / "Kstack.app/link").symlink_to(p.scratch)
    elif damage == "source":
        manifest["source"]["files_sha256"]["uv.lock"] = "0" * 64
    elif damage == "dirty":
        manifest["source"]["dirty"] = True
    elif damage == "tools":
        del manifest["bundled_tools"]["Kstack"]["mmseqs"]
    elif damage == "signature":

        def fail(*_args):
            raise ValueError("invalid signature")

        monkeypatch.setattr(provenance, "verify_signature", fail)
    else:
        path = p.dest / "KBioSuite.app/Contents/Info.plist"
        info = plistlib.loads(path.read_bytes())
        info["CFBundleVersion" if damage == "build" else "CFBundleIdentifier"] = "1"
        path.write_bytes(plistlib.dumps(info))
    record(manifest_file, manifest)
    monkeypatch.setattr(installer, "candidate", lambda *_: pytest.fail("replaced unverified suite"))
    with pytest.raises(ValueError):
        installer.install(p.root, reconcile="reviewed divergent history")
    assert p.dest.is_dir() and not installer.sidecars(p.dest)[0].exists()


def test_new_build_requires_external_receipt_and_integer_sealed_build(project):
    p = project
    make_suite(p.root, p.dest, p.new)
    with pytest.raises(ValueError, match="receipt is required"):
        installer.current_install(p.root, p.dest, True)
    path = p.dest / "KBioSuite.app/Contents/Info.plist"
    info = plistlib.loads(path.read_bytes())
    info["CFBundleVersion"] = "0.8.0"
    path.write_bytes(plistlib.dumps(info))
    with pytest.raises(ValueError, match="sealed identity"):
        provenance.verify_suite(p.root, p.dest)


def test_locks_checkout_staging_and_paths_are_checked_before_build(project, monkeypatch):
    p = project
    monkeypatch.setattr(
        installer, "candidate", lambda *_: pytest.fail("installer escaped preflight")
    )
    for lock in [installer.common_directory(p.root), p.dest.parent]:
        with provenance.locked(lock):
            with pytest.raises(ValueError, match="lock"):
                installer.install(p.root)
            with pytest.raises(ValueError, match="lock"):
                installer.verify_export_install(p.root, p.new)
    with (
        provenance.locked(p.dest.parent, shared=True),
        provenance.locked(p.dest.parent, shared=True),
    ):
        pass
    stage = p.dest.parent / ".KBioSuite-install-old.noindex"
    stage.mkdir()
    with pytest.raises(ValueError, match="retained"):
        installer.install(p.root)
    stage.rmdir()
    linked = p.dest.parent / "link"
    linked.symlink_to(p.scratch)
    for dest in [
        linked / "Other",
        p.dest.parent / "Third.app/Tools",
        p.dest / "Child",
        p.scratch / "Applications/KBioSuite",
    ]:
        with pytest.raises(ValueError):
            installer.install(p.root, dest)
    nested = p.dest.parent / "Foreign checkout"
    (nested / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="checkout"):
        installer.install(p.root, nested / "Other")
    other = p.scratch / "linked-tree"
    git(p.root, "worktree", "add", "--detach", str(other), p.new)
    write(other / "unsaved.txt", b"owner work")
    with pytest.raises(ValueError, match="Uncommitted work"):
        installer.install(p.root, reconcile="reviewed")


def test_reconciliation_only_for_verified_divergent_history(project):
    p = project
    git(p.root, "checkout", "-qb", "divergent", p.old)
    revision(p.root, 1, "0.8.0")
    # Separate fixture commit even when the version file matched the original branch.
    write(p.root / "apps/other.txt", b"different")
    git(p.root, "add", "apps/other.txt")
    git(p.root, "commit", "-qm", "diverge")
    different = git(p.root, "rev-parse", "HEAD")
    git(p.root, "checkout", "-q", "main")
    prior = dict(source_commit=different, version="0.8.0", build=1)
    with pytest.raises(ValueError, match="diverges"):
        installer.upgrade(p.root, prior, p.new, None)
    assert installer.upgrade(p.root, prior, p.new, " reviewed ") == {
        "previous_commit": different,
        "reason": "reviewed",
    }
    for key, value in [("version", "0.9.0"), ("build", 2)]:
        with pytest.raises(ValueError, match="downgrade"):
            installer.upgrade(p.root, {**prior, key: value}, p.new, "approved")


@mac
def test_copied_candidate_smoke_failure_preserves_stage_without_touching_original(
    project, monkeypatch
):
    p = project
    make_suite(p.root, p.dest, p.old)
    supplied = make_suite(p.root, p.scratch / "products", p.new)
    actions = []

    def worker(checkout, env, action, *args):
        actions.append(action)
        if "import smoke" in action:
            raise ValueError("private app still registered")

    monkeypatch.setattr(installer, "prepare_source", lambda *a, **kw: (p.root, {}))
    monkeypatch.setattr(installer, "worker", worker)
    with pytest.raises(installer.RetainStage, match="Private acceptance failed"):
        installer.install(p.root, install_only=supplied)
    assert len(actions) == 2 and "import validate" in actions[0] and "import smoke" in actions[1]
    assert provenance.verify_suite(p.root, p.dest)["source_commit"] == p.old
    (stage,) = p.dest.parent.glob(installer.STAGE_PREFIX + "*.noindex")
    assert (stage / "candidate").is_dir()
    with pytest.raises(ValueError, match="retained installation"):
        installer.install(p.root)


def test_prepare_build_uses_only_committed_files_and_isolated_uv_environment(project, monkeypatch):
    p = project
    stage = p.scratch / "build.noindex"
    stage.mkdir()
    write(p.root / ".git/info/exclude", b"personal.txt\n.tools/\n.venv/\n")
    write(p.root / "personal.txt", b"private fixture")
    write(p.root / ".venv/bin/python", b"wrong interpreter")
    fake = {**provenance.MMSEQS_PIN, "binary_sha256": hashlib.sha256(b"fixture").hexdigest()}
    monkeypatch.setattr(provenance, "MMSEQS_PIN", fake)
    source = p.root / ".tools/mmseqs"
    write(source / "bin/mmseqs", b"fixture")
    write(source / "LICENSE.md", (p.root / "licenses/mmseqs2/LICENSE.md").read_bytes())
    record(source / "provenance.json", fake)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(p.root / ".venv"))
    monkeypatch.setenv("PYTHONPATH", "injected")
    worker = installer.run_worker
    uv = []

    def run(args, cwd, env):
        if args[0] == "uv":
            uv.append((args, cwd, env))
        else:
            worker(args, cwd, env)

    monkeypatch.setattr(installer, "run_worker", run)
    source_copy, env = installer.prepare_source(p.root, p.new, stage, needs_tool=True)
    assert git(source_copy, "rev-parse", "HEAD") == p.new
    assert not (source_copy / "personal.txt").exists() and not (source_copy / ".venv").exists()
    assert (source_copy / ".tools/mmseqs/bin/mmseqs").read_bytes() == b"fixture"
    assert uv == [(["uv", "sync", "--locked"], source_copy, env)]
    assert env["UV_PROJECT_ENVIRONMENT"] == str(source_copy / ".venv") and "PYTHONPATH" not in env
    (source / "bin/mmseqs").write_bytes(b"different")
    second = p.scratch / "another.noindex"
    second.mkdir()
    with pytest.raises(ValueError, match="pinned release"):
        installer.prepare_source(p.root, p.new, second, needs_tool=True)
    assert len(uv) == 1


@mac
def test_deep_signature_check_rejects_tampered_resources_and_different_identifier(tmp_path):
    app = tmp_path.resolve() / "signing.noindex/Example.app"
    contents = app / "Contents"
    write(
        contents / "Info.plist",
        plistlib.dumps(
            dict(
                CFBundleIdentifier="org.example.fixture",
                CFBundleExecutable="Example",
                CFBundlePackageType="APPL",
                CFBundleVersion="1",
            )
        ),
    )
    executable = contents / "MacOS/Example"
    executable.parent.mkdir()
    subprocess.run(
        ["/usr/bin/clang", "-x", "c", "-", "-o", executable],
        input=b"int main(void) { return 0; }\n",
        check=True,
    )
    resource = contents / "Resources/fixture.txt"
    write(resource, b"fixture")
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", "org.example.fixture", app],
        check=True,
    )
    provenance.verify_signature(app, "org.example.fixture")
    with pytest.raises(ValueError, match="signature"):
        provenance.verify_signature(app, "org.example.different")
    resource.write_bytes(b"changed")
    with pytest.raises(subprocess.CalledProcessError):
        provenance.verify_signature(app, "org.example.fixture")


def test_running_refusal_covers_ids_executable_paths_and_renamed_copies(tmp_path, monkeypatch):
    scratch = tmp_path.resolve() / "process.noindex"
    dest = scratch / "Applications/KBioSuite"
    identifier = provenance.APPS["Kmatch"]
    monkeypatch.setattr(installer, "workspace", lambda _: [identifier])
    with pytest.raises(ValueError, match="Quit running"):
        installer.require_stopped(dest)
    monkeypatch.setattr(installer, "workspace", lambda _: [])
    monkeypatch.setattr(
        installer, "executable_paths", lambda: [dest / "Kblast.app/Contents/MacOS/helper"]
    )
    with pytest.raises(ValueError, match="process in"):
        installer.require_stopped(dest)
    renamed = scratch / "Different.app/Contents"
    write(renamed / "Info.plist", plistlib.dumps({"CFBundleIdentifier": identifier}))
    monkeypatch.setattr(installer, "executable_paths", lambda: [renamed / "MacOS/renamed"])
    with pytest.raises(ValueError, match="running copy"):
        installer.require_stopped(dest)


def test_destination_override_cannot_create_canonical_through_case_alias(project):
    p = project
    p.dest.parent.rmdir()
    with pytest.raises(ValueError, match="canonical"):
        installer.destination_path(p.root, p.dest.with_name(p.dest.name.lower()))
    with pytest.raises(ValueError, match="durable"):
        installer.destination_path(p.root, p.dest.parent / ".staging.noindex/Alternate")


@pytest.mark.parametrize("legacy_version", ["0.6.0", "0.6.1", "0.6.2"])
def test_public_pre_supervisor_manifest_uses_historical_files_and_pins(project, legacy_version):
    p = project
    (p.root / "scripts/kblast/build-supervisor.py").unlink()
    write(p.root / "licenses/inventory.json", b"historical fixture inventory")
    legacy = revision(p.root, None, legacy_version)
    make_suite(p.root, p.dest, legacy)
    manifest = provenance.read_json(p.dest / provenance.MANIFEST)
    assert "scripts/kblast/build-supervisor.py" not in manifest["source"]["files_sha256"]
    assert "scripts/install-local.sh" not in manifest["source"]["files_sha256"]
    write(p.root / "licenses/inventory.json", b"later inventory")
    restored = installer.current_install(p.root, p.dest, True)
    assert restored["source_commit"] == legacy and restored["version"] == legacy_version
    assert restored["build"] is None
    manifest["source"]["files_sha256"]["licenses/inventory.json"] = "a" * 64
    record(p.dest / provenance.MANIFEST, manifest)
    with pytest.raises(ValueError, match="committed build inputs"):
        installer.current_install(p.root, p.dest, True)


def test_idle_check_clears_a_relisted_private_copy_but_never_a_running_one(tmp_path, monkeypatch):
    stage = tmp_path / ".KBioSuite-install-fixture.noindex"
    twin = stage / "startup/KBioSuite.app"
    elsewhere = tmp_path / "Applications/KBioSuite/KBioSuite.app"
    commands = []
    monkeypatch.setattr(installer.subprocess, "run", lambda args, **kw: commands.append(list(args)))

    # Listed again after its startup check: removed, read again, and the stage is idle.
    observations = iter([{twin, elsewhere}, {elsewhere}])
    monkeypatch.setattr(installer, "executable_paths", lambda: iter(()))
    monkeypatch.setattr(installer, "registrations", lambda: next(observations))
    installer.require_idle(stage)
    assert commands == [[installer.LSREGISTER, "-u", twin]]

    # An entry that survives removal still retains the stage for inspection.
    monkeypatch.setattr(installer, "registrations", lambda: {twin})
    with pytest.raises(installer.RetainStage, match="registrations"):
        installer.require_idle(stage)

    # While a process still runs from the stage, nothing is unregistered.
    commands.clear()
    monkeypatch.setattr(
        installer, "executable_paths", lambda: iter([twin / "Contents/MacOS/KBioSuite"])
    )
    with pytest.raises(installer.RetainStage, match="processes"):
        installer.require_idle(stage)
    assert not commands
