"""Committed inputs and signed personal-build identity. Also used with macOS system Python."""

import ast
import contextlib
import fcntl
import hashlib
import io
import json
import os
import plistlib
import re
import stat
import subprocess
from pathlib import Path

APPS = {
    "KBioSuite": "org.kbiosuite.launcher",
    "Kblast": "org.kbiosuite.kblast",
    "Kannotate": "org.kbiosuite.kannotate",
    "Kstack": "org.kbiosuite.kstack",
    "Kmatch": "org.kbiosuite.kmatch",
}
MANIFEST = ".kbiosuite-install.json"
VERSION_FILE = "src/kbiosuite/version.py"
# The published 0.6.x and 0.7.0 builders predate the independent receipt and integer build.
PRE_SUPERVISOR = {"0.6.0", "0.6.1", "0.6.2"}
LEGACY_VERSIONS = PRE_SUPERVISOR | {"0.7.0"}
LEGACY_INPUTS = (
    "src",
    "apps",
    "packaging",
    "resources",
    "scripts/build_apps.py",
    "scripts/check_source_state.py",
    "scripts/notice_inventory.py",
    "scripts/kblast/build-supervisor.py",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "licenses",
    "LICENSE",
    "docs/kstack/LICENSE.biopython.rst",
    "docs/kstack/LICENSE.mmseqs.md",
    "docs/kmatch/af3.md",
)
BUILD_INPUTS = (
    *LEGACY_INPUTS,
    "scripts/create-icons.swift",
    "scripts/kstack/setup-mmseqs.sh",
    "scripts/install_provenance.py",
    "scripts/install_local.py",
    "scripts/install_acceptance.py",
    "scripts/install-local.sh",
    "scripts/build-install.sh",
    "README.md",
)
MMSEQS = "Contents/Resources/runtime/mmseqs"
# arm64 slice of the archive checked by setup-mmseqs.sh, as produced by lipo -thin arm64.
MMSEQS_PIN = {
    "name": "MMseqs2",
    "version": "18-8cc5c",
    "architecture": "arm64",
    "binary": "bin/mmseqs",
    "reported_version": "8cc5ce367b5638c4306c2d7cfc652dd099a4643f",
    "archive_sha256": "158102d4c3e3ce721424f455106fac348cd01d424ed5e66cb03eac3de5064eb6",
    "binary_sha256": "01cc4a894fe6137d6bc90f82583b5ae4379ced37bef6ed3ffaa58a4ed80f6687",
    "url": "https://github.com/soedinglab/MMseqs2/releases/download/18-8cc5c/"
    "mmseqs-osx-universal.tar.gz",
}
COMMIT = r"[0-9a-f]{40}"
SHA256 = r"[0-9a-f]{64}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git_command(root, *args):
    return ["/usr/bin/git", "--no-replace-objects", "-C", root, *args]


def git(root, *args, data=None):
    return subprocess.check_output(git_command(root, *args), input=data, env=git_env())


def git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return dict(
        env,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="file",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
    )


def worktrees(root):
    records = git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    for record in filter(None, records):
        fields = record.split(b"\0")
        require(fields[0].startswith(b"worktree "), "Cannot determine linked checkout locations")
        if b"bare" not in fields:
            yield Path(os.fsdecode(fields[0][9:]))


def integrated(root):
    head = git(root, "rev-parse", "HEAD").decode().strip()
    require(
        git(root, "symbolic-ref", "--short", "HEAD").strip() == b"main"
        and git(root, "rev-parse", "refs/heads/main").decode().strip() == head,
        "Installation requires clean, integrated local main",
    )
    for tree in worktrees(root):
        require(tree.is_dir(), f"Unavailable linked checkout: {tree}")
        require(
            not git(
                tree,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ),
            f"Uncommitted work in {tree}",
        )
    return head


@contextlib.contextmanager
def locked(path, *, shared=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Another installer or export holds the lock on {path}") from None
        yield
    finally:
        os.close(fd)


def numbers(root, commit):
    require(isinstance(commit, str) and re.fullmatch(COMMIT, commit), "Invalid source revision")
    require(git(root, "cat-file", "-t", commit).strip() == b"commit", "Unknown source commit")
    values = {}
    for node in ast.parse(git(root, "cat-file", "blob", f"{commit}:{VERSION_FILE}")).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "__version__",
                    "BUILD_NUMBER",
                    "MINIMUM_MACOS",
                }:
                    values[target.id] = ast.literal_eval(node.value)
    version, floor = values.get("__version__"), values.get("MINIMUM_MACOS")
    require(
        isinstance(version, str)
        and re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", version),
        "Invalid committed version",
    )
    require(
        isinstance(floor, str) and re.fullmatch(r"\d+(?:\.\d+){1,2}", floor),
        "Invalid committed macOS floor",
    )
    if "BUILD_NUMBER" not in values:
        require(version in LEGACY_VERSIONS, f"No verified legacy install format for {version}")
        return version, None, floor
    build = values.get("BUILD_NUMBER")
    require(type(build) is int and build > 0, "Missing or invalid committed build number")
    return version, build, floor


def committed_inputs(root, commit, legacy_version=None):
    """Hash Git's modes/names/object IDs and check the builder's exact file SHA-256 table."""
    paths = LEGACY_INPUTS if legacy_version else BUILD_INPUTS
    if legacy_version in PRE_SUPERVISOR:
        paths = tuple(p for p in paths if p != "scripts/kblast/build-supervisor.py")
    tree = git(root, "ls-tree", "--full-tree", "-rz", commit, "--", *paths)
    rows = []
    for row in tree.split(b"\0")[:-1]:
        metadata, path = row.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        require(
            kind == b"blob" and mode in (b"100644", b"100755"),
            f"Unsupported committed build input: {os.fsdecode(path)}",
        )
        rows.append((os.fsdecode(path), oid))
    names = {name for name, _ in rows}
    for prefix in paths:
        require(
            prefix in names or any(n.startswith(prefix + "/") for n in names),
            f"Missing committed build input: {prefix}",
        )
    # The committed source and notice text are small. Use one local Git process for all blobs.
    stream = io.BytesIO(
        git(root, "cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid in rows))
    )
    hashes = {}
    for name, expected in rows:
        oid, kind, size = stream.readline().split()
        require(oid == expected and kind == b"blob", "Unexpected Git object")
        hashes[name] = hashlib.sha256(stream.read(int(size))).hexdigest()
        require(stream.read(1) == b"\n", "Incomplete Git object")
    return hashlib.sha256(tree).hexdigest(), hashes


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path):
    require(stat.S_ISREG(path.lstat().st_mode), f"Expected a regular file: {path}")
    value = json.loads(path.read_bytes())
    require(isinstance(value, dict), f"Invalid JSON record: {path}")
    return value


def fingerprint(app):
    """Hash relative names, types, mode bits, link destinations and bytes of the signed payload."""
    require(app.is_dir() and not app.is_symlink(), f"Missing application bundle: {app}")
    h = hashlib.sha256()

    def walk_error(exc):
        raise exc

    def entry(path):
        mode = path.lstat().st_mode
        h.update(os.fsencode(path.relative_to(app)) + b"\0" + str(mode).encode() + b"\0")
        if stat.S_ISREG(mode):
            h.update(bytes.fromhex(digest(path)))
        elif stat.S_ISLNK(mode):
            link = os.readlink(path)
            require(
                not os.path.isabs(link) and path.resolve(strict=True).is_relative_to(app),
                f"External bundle link: {path}",
            )
            h.update(os.fsencode(link) + b"\0")
        elif not stat.S_ISDIR(mode):
            raise ValueError(f"Unexpected bundle entry: {path}")

    entry(app)
    for directory, folders, files in os.walk(app, onerror=walk_error, followlinks=False):
        folders.sort()
        for name in sorted(folders + files):
            entry(Path(directory) / name)
    return h.hexdigest()


def verify_signature(app, identifier):
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], check=True)
    details = subprocess.check_output(
        ["/usr/bin/codesign", "-d", "--verbose=2", app], stderr=subprocess.STDOUT
    ).splitlines()
    require(
        b"Identifier=" + identifier.encode() in details and b"Signature=adhoc" in details,
        f"Unexpected personal build signature on {app}",
    )


def verify_tools(suite, manifest, hashes):
    app = suite / "Kstack.app"
    runtime = app / MMSEQS
    provenance = runtime / "provenance.json"
    require(read_json(provenance) == MMSEQS_PIN, "Unrecognized MMseqs2 setup provenance")
    license_file = runtime / "LICENSE.md"
    require(
        digest(license_file) == hashes["licenses/mmseqs2/LICENSE.md"],
        "MMseqs2 license differs from committed source",
    )

    def identity(file):
        return {"path": file.relative_to(app).as_posix(), "sha256": digest(file)}

    expected = {
        **identity(runtime / "bin/mmseqs"),
        "version": MMSEQS_PIN["version"],
        "architecture": "arm64",
        "archive_sha256": MMSEQS_PIN["archive_sha256"],
        "thinned_sha256": MMSEQS_PIN["binary_sha256"],
        "provenance": identity(provenance),
        "licenses": [identity(license_file)],
    }
    require(
        manifest.get("bundled_tools") == {"Kstack": {"mmseqs": expected}},
        "Invalid bundled MMseqs2 identity",
    )


def verify_suite(root, suite, *, expected_commit=None):
    """Verify a suite at its actual path without executing it or its recorded source."""
    require(suite.is_dir() and not suite.is_symlink(), f"Unmanaged suite directory: {suite}")
    names = {entry.name for entry in suite.iterdir()}
    if ".DS_Store" in names:
        require(stat.S_ISREG((suite / ".DS_Store").lstat().st_mode), "Invalid Finder metadata")
        names.remove(".DS_Store")
    require(
        names == {MANIFEST, *(name + ".app" for name in APPS)},
        f"Unmanaged or missing contents in {suite}",
    )
    manifest = read_json(suite / MANIFEST)
    source = manifest.get("source")
    require(isinstance(source, dict) and source.get("dirty") is False, "Unverified build source")
    commit = source.get("commit")
    require(expected_commit is None or commit == expected_commit, "Build source revision differs")
    version, build, floor = numbers(root, commit)
    inputs, hashes = committed_inputs(root, commit, version if build is None else None)
    require(
        manifest.get("version") == version
        and manifest.get("apps") == APPS
        and source.get("files_sha256") == hashes,
        "Manifest differs from committed build inputs",
    )
    if build is None:
        require("build" not in manifest, "Invalid legacy build manifest")
    else:
        require(
            type(manifest.get("build")) is int and manifest["build"] == build,
            "Manifest differs from committed build number",
        )
    require(
        isinstance(manifest.get("built_utc"), str)
        and bool(manifest["built_utc"])
        and isinstance(manifest.get("python"), dict)
        and manifest["python"].get("implementation") == "CPython",
        "Missing build identity",
    )
    payload = {MANIFEST: digest(suite / MANIFEST)}
    for name, identifier in APPS.items():
        app = suite / (name + ".app")
        payload[app.name] = fingerprint(app)
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        expected = {
            "CFBundleIdentifier": identifier,
            "CFBundleExecutable": name,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version if build is None else str(build),
            "LSMinimumSystemVersion": floor,
            "KBioSuiteSourceCommit": commit,
        }
        require(
            all(info.get(k) == v for k, v in expected.items())
            and info.get("KBioSuiteSourceDirty") is False,
            f"Invalid sealed identity: {app}",
        )
        executable = app / "Contents/MacOS" / name
        require(
            executable.is_file() and not executable.is_symlink() and os.access(executable, os.X_OK),
            f"Missing app executable: {app}",
        )
        require(
            digest(app / "Contents/Resources/Notices/LICENSE") == hashes["LICENSE"],
            f"Incorrect suite license: {app}",
        )
        verify_signature(app, identifier)
    verify_tools(suite, manifest, hashes)
    return {
        "source_commit": commit,
        "version": version,
        "build": build,
        "build_inputs_sha256": inputs,
        "bundle_identifiers": APPS,
        "payload_sha256": payload,
    }
