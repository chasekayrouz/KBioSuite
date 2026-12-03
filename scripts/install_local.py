"""Build and verify the everyday KBioSuite installation from clean, integrated local main."""

import argparse
import contextlib
import ctypes
import json
import os
import plistlib
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# The shell entry point uses Apple's isolated Python (-I), which omits the script directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_provenance as provenance  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
STAGE_PREFIX = ".KBioSuite-install-"
SIGNALS = {signal.SIGHUP, signal.SIGTERM, signal.SIGINT}
require = provenance.require


class RetainStage(RuntimeError):
    """A transaction or acceptance run needs inspection before its files can be removed."""


def canonical():
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / "Applications/KBioSuite"


def common_directory(root):
    return Path(
        os.fsdecode(
            provenance.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(
                b"\n"
            )
        )
    )


def ordinary(path):
    require(path.is_absolute() and ".." not in path.parts, f"Choose an absolute path: {path}")
    for part in (*reversed(path.parents), path):
        require(not part.is_symlink(), f"Symlink in installation path: {part}")


def overlaps(first, second):
    # Also catch aliases on case-insensitive or Unicode-normalizing volumes.
    if first.is_relative_to(second):
        return True
    return second.exists() and any(
        p.exists() and p.samefile(second) for p in (first, *first.parents)
    )


def destination_path(root, path):
    destination = canonical() if path is None else Path(path).expanduser()
    ordinary(destination)
    require(
        not destination.name.startswith(".")
        and destination.name.casefold() != "applications"
        and any(p in destination.parents for p in (canonical().parent, Path("/Applications"))),
        "Choose a suite folder under ~/Applications or /Applications",
    )
    require(
        all(
            p.suffix.casefold() != ".app"
            and p.name.casefold() not in {"library", "application support"}
            for p in (destination, *destination.parents)
        ),
        "Install outside application bundles and library folders",
    )
    if path is not None:
        default = canonical()
        for parent in (destination, *destination.parents):
            if parent.name.casefold() == default.name.casefold() and (
                parent.parent == default.parent
                or (
                    parent.parent.exists()
                    and default.parent.exists()
                    and parent.parent.samefile(default.parent)
                )
            ):
                raise ValueError("Use the default command for the canonical installation")
        require(
            not any((p / provenance.MANIFEST).exists() for p in destination.parents),
            "Install outside other managed suites",
        )
        require(
            not overlaps(destination, default) and not overlaps(default, destination),
            "An alternate destination must be separate from the everyday installation",
        )
    for applications in (canonical().parent, Path("/Applications")):
        if applications in destination.parents:
            require(
                not any(
                    p.startswith(".") or p.casefold().endswith(".noindex")
                    for p in destination.relative_to(applications).parts
                ),
                "Choose a durable destination outside staging folders",
            )
    require(
        all(not (p / ".git").exists() for p in (destination, *destination.parents)),
        "Install outside Git checkouts",
    )
    for tree in provenance.worktrees(root):
        require(
            not overlaps(destination, tree) and not overlaps(tree, destination),
            f"Install outside the linked checkout: {tree}",
        )
    return destination


def sidecars(dest):
    return dest.parent / f".{dest.name}-install.json", dest.parent / f".{dest.name}-previous.zip"


def require_no_stage(parent):
    remaining = sorted(parent.glob(STAGE_PREFIX + "*.noindex"))
    legacy = parent / ".KBioSuite-previous.noindex"
    if os.path.lexists(legacy):
        remaining.append(legacy)
    require(not remaining, f"Inspect retained installation staging before retrying: {remaining}")


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def workspace(script):
    return json.loads(
        subprocess.check_output(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", "ObjC.import('AppKit'); " + script]
        )
    )


def executable_paths():
    # proc_pidpath reports the executable even when an application has changed its argv[0].
    pidpath = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath
    pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    pidpath.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    listing = subprocess.check_output(["/bin/ps", "-axww", "-o", "pid=,comm="])
    for line in listing.splitlines():
        pid, fallback = line.strip().split(maxsplit=1)
        value = buffer.value if pidpath(int(pid), buffer, len(buffer)) > 0 else fallback
        if value.startswith(b"/"):
            yield Path(os.fsdecode(value))


def require_stopped(dest):
    ids = json.dumps(list(provenance.APPS.values()))
    running = workspace(
        f"JSON.stringify({ids}.filter(id => "
        "$.NSRunningApplication.runningApplicationsWithBundleIdentifier(id)"
        ".count > 0))"
    )
    require(running == [], f"Quit running KBioSuite apps before installing: {running}")
    checked = set()
    for executable in executable_paths():
        require(not executable.is_relative_to(dest), f"Quit the process in {dest}: {executable}")
        for app in executable.parents:
            if app.suffix.lower() == ".app" and app not in checked:
                checked.add(app)
                plist = app / "Contents/Info.plist"
                if plist.is_file():
                    identifier = plistlib.loads(plist.read_bytes()).get("CFBundleIdentifier")
                    require(
                        identifier not in provenance.APPS.values(),
                        f"Quit the running copy of {identifier} at {app}",
                    )


def registrations():
    data = subprocess.check_output([LSREGISTER, "-dump", "Bundle"]).decode(errors="replace")
    paths = re.findall(r"^path:[ \t]+(/[^\n]*?)(?: \(0x[0-9a-fA-F]+\))?[ \t]*$", data, re.M)
    require(paths, "Cannot inspect LaunchServices registrations")
    return {Path(path).resolve() for path in paths}


def require_idle(stage):
    active = [p for p in executable_paths() if p.is_relative_to(stage)]
    known = sorted(p for p in registrations() if p.is_relative_to(stage))
    if known and not active:
        # LaunchServices can list a private test copy again shortly after its startup check
        # removed it. Nothing runs from the stage, so remove those entries and read once more.
        for path in known:
            subprocess.run([LSREGISTER, "-u", path], capture_output=True)
        known = sorted(p for p in registrations() if p.is_relative_to(stage))
    if active or known:
        raise RetainStage(f"Inspect staging at {stage}; processes {active}, registrations {known}")


def register(dest):
    for name in provenance.APPS:
        subprocess.run([LSREGISTER, "-f", dest / (name + ".app")], check=True)
    paths = registrations()
    require(
        all(dest / (name + ".app") in paths for name in provenance.APPS),
        f"LaunchServices did not register all five installed apps at {dest}",
    )
    ids = json.dumps(list(provenance.APPS.values()))
    resolved = workspace(
        f"JSON.stringify({ids}.map(id => {{ var u = $.NSWorkspace.sharedWorkspace"
        ".URLForApplicationWithBundleIdentifier(id); "
        "return [id, u.isNil() ? null : ObjC.unwrap(u.path)]; }))"
    )
    for identifier, path in resolved:
        print(f"LaunchServices resolves {identifier} to {path or '(no path)'}")


def remove_registrations(dest):
    registered = registrations()
    for name in provenance.APPS:
        path = dest / (name + ".app")
        if path in registered:
            subprocess.run([LSREGISTER, "-u", path], check=True)
    require(
        not any(path.is_relative_to(dest) for path in registrations()),
        f"LaunchServices still references {dest}",
    )


def current_install(root, dest, canonical_install):
    receipt, archive = sidecars(dest)
    for path in (dest, receipt, archive):
        ordinary(path)
    if not dest.exists():
        require(not receipt.exists() and not archive.exists(), "Orphaned installation sidecars")
        return None
    try:
        actual = provenance.verify_suite(root, dest)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            f"{dest} could not be verified as a source-built suite: {exc}. "
            "If you installed the download here, quit the apps and move that folder aside, "
            "or choose a separate folder with --destination."
        ) from exc
    if not receipt.exists():
        require(
            actual["build"] is None and not archive.exists(),
            "An installation receipt is required for this suite. Move the unverified folder "
            "aside or use a separate --destination.",
        )
        return actual  # Only a verified, complete legacy installation qualifies here.
    record = provenance.read_json(receipt)
    require(
        type(record.get("schema")) is int
        and record["schema"] == 1
        and record.get("verified") is True
        and record.get("canonical") is canonical_install
        and record.get("destination") == str(dest)
        and record.get("installed_at")
        and actual["build"] is not None
        and type(record.get("build")) is int
        and all(record.get(k) == v for k, v in actual.items())
        and "rollback" in record,
        f"Installed suite differs from its verification receipt: {receipt}",
    )
    backup = record["rollback"]
    if backup is not None or archive.exists():
        require(
            isinstance(backup, dict)
            and backup.get("file") == archive.name
            and archive.is_file()
            and backup.get("sha256") == provenance.digest(archive)
            and isinstance(backup.get("payload_sha256"), dict)
            and set(backup["payload_sha256"]) == set(actual["payload_sha256"])
            and all(
                isinstance(d, str) and re.fullmatch(provenance.SHA256, d)
                for d in backup["payload_sha256"].values()
            )
            and isinstance(backup.get("source_commit"), str)
            and re.fullmatch(provenance.COMMIT, backup["source_commit"]),
            f"Previous ZIP missing, unmanaged or changed: {archive}",
        )
    return record


def upgrade(root, prior, commit, reason):
    version, build, _ = provenance.numbers(root, commit)
    require(build is not None, "The personal installer requires a positive integer build number")
    if prior is None:
        return None

    def order(v, n):
        return tuple(map(int, v.split("."))), n or 0

    require(
        order(prior["version"], prior["build"]) <= order(version, build),
        "Refusing to downgrade the installed version or build",
    )
    result = subprocess.run(
        provenance.git_command(root, "merge-base", "--is-ancestor", prior["source_commit"], commit),
        env=provenance.git_env(),
    )
    if result.returncode == 1:
        require(
            reason and reason.strip(),
            "Verified installed history diverges. Review it and "
            "supply --reconcile-installed REASON",
        )
        return {"previous_commit": prior["source_commit"], "reason": reason.strip()}
    result.check_returncode()
    return None


def isolated_environment():
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            (
                "PYTHON",
                "DYLD_",
                "UV_",
                "GIT_",
                "PIP_",
                "VIRTUAL_ENV",
                "CONDA",
                "_PYI",
                "KBLAST_",
                "KBIO",
                "KMATCH_",
                "KSTACK_",
                "KANNOTATE_",
                "SWIFTPM_",
            )
        )
    }
    for key in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"):
        if os.environ.get(key):
            env[key] = str(Path(os.environ[key]).expanduser().resolve())
    env.update(
        UV_PYTHON_PREFERENCE="only-managed",
        PYTHONDONTWRITEBYTECODE="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    return env


@contextlib.contextmanager
def interruptions():
    def interrupted(signum, frame):
        raise KeyboardInterrupt(f"Interrupted by {signal.Signals(signum).name}")

    previous = {s: signal.signal(s, interrupted) for s in SIGNALS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@contextlib.contextmanager
def deferred():
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def run_worker(argv, cwd, env):
    child = None
    try:
        with deferred():
            child = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                start_new_session=True,
                preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS),
            )
        if child.wait():
            raise subprocess.CalledProcessError(child.returncode, argv)
    finally:
        if child is not None:
            with deferred():
                # Descendants may outlive the build or smoke driver on interruption.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=5)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)


def prepare_source(root, commit, stage, *, needs_tool):
    checkout = stage / "source"
    checkout.mkdir()
    env = isolated_environment()
    # Only this commit is needed. A separate Git directory prevents build tools from touching
    # the original index, refs, ignored outputs, environment or linked checkout registrations.
    for args in [
        ["init", "--quiet", "--template="],
        [
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            str(root),
            commit,
        ],
        ["-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "--detach", commit],
    ]:
        run_worker(provenance.git_command(checkout, *args), checkout, provenance.git_env())
    if needs_tool:
        source = root / ".tools/mmseqs"
        require((source / "provenance.json").is_file(), "Run scripts/kstack/setup-mmseqs.sh first")
        tool = checkout / ".tools/mmseqs"
        (tool / "bin").mkdir(parents=True)
        for name in ("bin/mmseqs", "LICENSE.md", "provenance.json"):
            path = source / name
            require(
                path.resolve(strict=True) == path and path.is_file(), f"Invalid MMseqs2: {path}"
            )
            shutil.copy2(path, tool / name)
        require(
            provenance.read_json(tool / "provenance.json") == provenance.MMSEQS_PIN
            and provenance.digest(tool / "bin/mmseqs") == provenance.MMSEQS_PIN["binary_sha256"]
            and provenance.digest(tool / "LICENSE.md")
            == provenance.digest(checkout / "licenses/mmseqs2/LICENSE.md"),
            "MMseqs2 differs from the pinned release; run scripts/kstack/setup-mmseqs.sh",
        )
    env["UV_PROJECT_ENVIRONMENT"] = str(checkout / ".venv")
    env["UV_LINK_MODE"] = "copy"
    run_worker(["uv", "sync", "--locked"], checkout, env)
    return checkout, env


def worker(checkout, env, action, *args):
    # The private .venv supplies every import (including PyInstaller, with no checkout .venv).
    python = checkout / ".venv/bin/python"
    prefix = "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd()/'scripts')); "
    run_worker([python, "-IB", "-c", prefix + action, *args], checkout, env)


def candidate(root, commit, stage, install_only):
    checkout, env = prepare_source(root, commit, stage, needs_tool=install_only is None)
    if install_only is None:
        worker(checkout, env, "from build_apps import build; build()")
        products = checkout / "build.noindex/latest"
    else:
        products = Path(install_only).expanduser().resolve(strict=True)
        # Verify before copying any supplied tree. In particular, refuse devices/external links.
        provenance.verify_suite(root, products, expected_commit=commit)
    suite = stage / "candidate"
    subprocess.run(
        ["/usr/bin/ditto", "--rsrc", "--extattr", "--acl", products.resolve(), suite], check=True
    )
    initial = provenance.verify_suite(root, suite, expected_commit=commit)
    worker(checkout, env, "from build_apps import validate; validate(Path(sys.argv[1]))", suite)
    try:
        worker(
            checkout,
            env,
            "from install_acceptance import smoke; smoke(Path(sys.argv[1]), Path(sys.argv[2]))",
            suite,
            stage,
        )
    except BaseException as exc:
        raise RetainStage(f"Private acceptance failed. Inspect retained stage {stage}") from exc
    require(
        provenance.verify_suite(root, suite, expected_commit=commit) == initial,
        "Acceptance changed the signed candidate",
    )
    return suite, initial


def exchange(source, destination, existing):
    fn = ctypes.CDLL(None, use_errno=True).renamex_np
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    # RENAME_SWAP keeps a live directory at the destination; RENAME_EXCL protects first install.
    if fn(os.fsencode(source), os.fsencode(destination), 2 if existing else 4) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(destination))


def archive_previous(root, dest, prior, stage):
    archive = stage / "previous.zip"
    subprocess.run(
        ["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", dest, archive], check=True
    )
    sync(archive)
    restored = stage / "roundtrip"
    restored.mkdir()
    subprocess.run(["/usr/bin/ditto", "-x", "-k", archive, restored], check=True)
    identity = provenance.verify_suite(root, restored / dest.name)
    require(all(prior.get(k) == v for k, v in identity.items()), "Previous ZIP round-trip differs")
    shutil.rmtree(restored)
    return {**identity, "file": sidecars(dest)[1].name, "sha256": provenance.digest(archive)}


def publish(root, dest, stage, suite, record, prior):
    receipt, archive = sidecars(dest)
    pending = stage / "install.json"
    changed = prior and prior["payload_sha256"] != record["payload_sha256"]
    record["rollback"] = (
        archive_previous(root, dest, prior, stage) if changed else prior and prior.get("rollback")
    )
    # Recheck the exact previous suite and sidecars after the archive round trip.
    require(
        current_install(root, dest, record["canonical"]) == prior,
        "The installation or its rollback changed during preparation",
    )
    for file, backup in ((receipt, "old.json"), (archive, "old.zip")):
        if file.exists():
            os.link(file, stage / backup)
    pending.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    pending.chmod(0o600)
    sync(pending)
    sync(stage)
    sync(dest.parent)
    candidate_stat = suite.stat()
    registration_attempted = False
    commit = record["source_commit"]
    require_idle(stage)
    require(provenance.integrated(root) == commit, "Local main changed during preparation")
    require_stopped(dest)
    try:
        exchange(suite, dest, prior is not None)
        if prior is not None:
            old = provenance.verify_suite(root, suite)
            require(
                all(prior.get(k) == v for k, v in old.items()),
                "Previous suite changed at promotion",
            )
        actual = provenance.verify_suite(root, dest, expected_commit=commit)
        require(all(record[k] == v for k, v in actual.items()), "Installed payload differs")
        if record["canonical"]:
            registration_attempted = True
            register(dest)
        if changed:
            os.replace(stage / "previous.zip", archive)
        sync(dest.parent)
        os.replace(pending, receipt)
        sync(dest.parent)
        sync(stage)
        require(provenance.read_json(receipt) == record, "Published install receipt differs")
        require_stopped(dest)
        require_idle(stage)
    except BaseException:
        try:
            with deferred():
                # Infer completed operations from filesystem identities, including an interruption
                # immediately after a successful rename but before Python resumes.
                if dest.exists() and os.path.samestat(candidate_stat, dest.stat()):
                    require_stopped(dest)
                    unregister_error = None
                    if prior is None:
                        if registration_attempted:
                            try:
                                remove_registrations(dest)
                            except Exception as error:
                                unregister_error = error
                        exchange(dest, suite, False)
                    else:
                        exchange(suite, dest, True)
                    if changed and not (stage / "previous.zip").exists():
                        if (stage / "old.zip").exists():
                            os.replace(stage / "old.zip", archive)
                        else:
                            os.replace(archive, stage / "previous.zip")
                    if not pending.exists():
                        if (stage / "old.json").exists():
                            os.replace(stage / "old.json", receipt)
                        else:
                            os.replace(receipt, pending)
                    sync(dest.parent)
                    sync(stage)
                    if prior and registration_attempted:
                        register(dest)
                    require(
                        current_install(root, dest, record["canonical"]) == prior,
                        "Restored installation verification failed",
                    )
                    if unregister_error:
                        raise unregister_error
        except BaseException as recovery:
            raise RetainStage(
                f"Recovery incomplete. Inspect {dest}, {receipt}, {archive} and {stage}: {recovery}"
            ) from recovery
        raise


def install(root, destination=None, *, install_only=None, reconcile=None):
    root = Path(root).resolve()
    require(reconcile is None or reconcile.strip(), "--reconcile-installed needs a reviewed reason")
    canonical_install = destination is None
    with provenance.locked(common_directory(root)):
        dest = destination_path(root, destination)
        commit = provenance.integrated(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with provenance.locked(dest.parent):
            require_no_stage(dest.parent)
            require_stopped(dest)
            prior = current_install(root, dest, canonical_install)
            reconciliation = upgrade(root, prior, commit, reconcile)
            if (
                prior
                and prior.get("verified")
                and prior["source_commit"] == commit
                and not install_only
            ):
                require(
                    provenance.integrated(root) == commit, "Local main changed during verification"
                )
                print(f"Already verified {prior['version']} build {prior['build']} at {dest}")
                return prior
            stage = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, suffix=".noindex", dir=dest.parent))
            retain = False
            published = False
            try:
                suite, identity = candidate(root, commit, stage, install_only)
                if (
                    prior
                    and prior.get("verified")
                    and prior["payload_sha256"] == identity["payload_sha256"]
                ):
                    require(provenance.integrated(root) == commit, "Local main changed")
                    require(
                        current_install(root, dest, canonical_install) == prior, "Install changed"
                    )
                    return prior
                record = dict(
                    identity,
                    schema=1,
                    verified=True,
                    canonical=canonical_install,
                    destination=str(dest),
                    installed_at=datetime.now(timezone.utc).isoformat(),  # noqa: UP017 (system Python)
                )
                if reconciliation:
                    record["reconciliation"] = reconciliation
                publish(root, dest, stage, suite, record, prior)
                published = True
            except RetainStage:
                retain = True
                raise
            finally:
                if not retain:
                    with deferred():
                        try:
                            # On success these checks just ran inside the rollback boundary.
                            if not published:
                                require_idle(stage)
                            shutil.rmtree(stage)
                        except (ValueError, OSError, subprocess.SubprocessError) as exc:
                            status = f"Installation verified at {dest}. " if published else ""
                            raise RetainStage(f"{status}Inspect staging at {stage}: {exc}") from exc
            print(f"Verified {record['version']} build {record['build']} at {dest}")
            print("Install receipt:", sidecars(dest)[0])
            if record["rollback"]:
                print("Previous verified suite ZIP:", sidecars(dest)[1])
            return record


def verify_export_install(root: Path, commit: str):
    root = root.resolve()
    with provenance.locked(common_directory(root), shared=True):
        dest = destination_path(root, None)
        with provenance.locked(dest.parent, shared=True):
            require_no_stage(dest.parent)
            record = current_install(root, dest, True)
            require(
                record and record.get("verified") is True and record["source_commit"] == commit,
                "Install and verify this exact commit at the everyday destination first",
            )
            return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--destination", type=Path, help="Separate personal install under Applications"
    )
    parser.add_argument(
        "--install-only", type=Path, help="Use verified build products from local main"
    )
    parser.add_argument(
        "--reconcile-installed", metavar="REASON", help="Reviewed history divergence"
    )
    parser.add_argument("--check-export-install", metavar="COMMIT", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        with interruptions():
            if args.check_export_install is not None:
                require(
                    all(
                        v is None
                        for v in (args.destination, args.install_only, args.reconcile_installed)
                    ),
                    "Export verification accepts only the source commit",
                )
                verify_export_install(ROOT, args.check_export_install)
            else:
                install(
                    ROOT,
                    args.destination,
                    install_only=args.install_only,
                    reconcile=args.reconcile_installed,
                )
    except (
        ValueError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as exc:
        parser.exit(1, f"Installation stopped: {exc}\n")


if __name__ == "__main__":
    main()
