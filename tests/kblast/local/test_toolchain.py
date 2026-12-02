"""Choosing and probing BLAST+: source precedence, the shared-Resources record, discovery,
version rules, capability parsing and the probe cache.

The offline tests use folders of tiny shell scripts that print version and help text, and a
shared-Resources library built in a temporary directory with the suite's own adoption and
registration code. The real shared BLAST+ generation is probed only when
``KBLAST_LOCAL_INTEGRATION=1``.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from kbiosuite import resources
from kblast.local import process, toolchain
from kblast.local.models import (
    SETTING_FLAGS,
    Cancellation,
    Cancelled,
    LocalError,
    Preferences,
    Program,
    SearchSettings,
    ToolchainSourceKind,
    ToolchainState,
)
from kblast.local.process import CommandRunner
from kblast.local.toolchain import TOOLS, Toolchain, ToolchainSource, resolve_source
from kblast.local.workspace import Workspace

PROGRAMS = tuple(program.value for program in Program)
EXAMPLES = json.loads(Path(__file__).with_name("wire_examples.json").read_text())
READY = EXAMPLES["status"]["ready"]["toolchain"]
# Shaped like BLAST+ help: an option starts a line after one space; its notes are indented.
HELP = """USAGE
  {name} [-h] [-help] [-task task_name] [-num_threads int_value] [-version]

 *** General search options
 -task <String, Permissible values: '{name}' '{name}-short' >
   Task to execute
   Default = `{task}'
 -evalue <Real>
   Expectation value (E) threshold for saving hits. Default = 10
 -word_size <Integer, >=2>
   Word size for wordfinder algorithm
 -gapopen <Integer>
   Cost to open a gap
 -gapextend <Integer>
   Cost to extend a gap
 -matrix <String>
   Scoring matrix name (normally BLOSUM62)
 -seg <String>
   Filter query sequence with SEG; other programs use -dust, or limit a (-strand)
 -soft_masking <Boolean>
   Apply filtering locations as soft masks
 -qcov_hsp_perc <Real, 0..100>
   Percent query coverage per hsp
 -parse_deflines
   Should the query and subject defline(s) be parsed?
 -num_threads <Integer, >=1>
   Number of threads (CPUs) to use in the BLAST search
 -remote
"""
SCRIPT = """#!/bin/sh
echo "$1" >> "$0.calls"
case "$1" in
  -version) {version_action};;
  -help) {help_action};;
  *) exit 2;;
esac
exit 0
: <<'HELP'
{help}HELP
"""
# Prints the help text kept after the script's last command.
PRINT_HELP = "/usr/bin/sed -e '1,/^: <<.HELP.$/d' -e '/^HELP$/d' \"$0\""


def write_tool(folder: Path, name: str, version: str = "2.17.0+", task: str | None = None,
               version_action: str | None = None, help_action: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    printed = f"echo '{name}: {version}'; echo ' Package: blast {version.rstrip('+')}, build X'"
    path.write_text(
        SCRIPT.format(
            version_action=version_action or printed,
            help_action=help_action or PRINT_HELP,
            help=HELP.format(name=name, task=task or name),
        )
    )
    path.chmod(0o755)
    return path


def tool_folder(folder: Path, version: str = "2.17.0+", names=TOOLS) -> Path:
    for name in names:
        write_tool(folder, name, version, task="megablast" if name == "blastn" else None)
    return folder


def calls(folder: Path, name: str) -> list[str]:
    log = folder / f"{name}.calls"
    return log.read_text().split() if log.exists() else []


def library(root: Path, source: Path, names=TOOLS, version: str = "2.17.0+", kind="tools",
            name="blast", entrypoints=None) -> str:
    """Adopt ``source/bin`` into a protocol v1 library at ``root``; returns the resource id."""
    return resources.adopt(
        {
            "kind": kind,
            "name": name,
            "version": version,
            "source": str(source),
            "files": {f"bin/{tool}": None for tool in names},
            "entrypoints": entrypoints or {"root": ".", "blastp": "bin/blastp"},
        },
        root,
    )


def register(root: Path, identity: str, entrypoint: str = "root", role: str = "blast") -> None:
    record = {"schema_version": 1, "bindings": {role: {"resource": identity, "entrypoint": entrypoint}}}
    (root / "consumers").mkdir(exist_ok=True)
    (root / "consumers" / "kblast.json").write_text(json.dumps(record))


@pytest.fixture(autouse=True)
def fresh_probes(monkeypatch):
    """No probe result or real install folder leaks from one test into the next."""
    toolchain.clear_probe_cache()
    monkeypatch.setattr(toolchain, "DISCOVERY_DIRECTORIES", ())
    yield
    toolchain.clear_probe_cache()


@pytest.fixture
def runner(supervisor) -> CommandRunner:
    return CommandRunner(supervisor)


@pytest.fixture
def workspace(local_home):
    with Workspace(local_home / "Jobs") as owned:
        yield owned


@pytest.fixture
def shared(tmp_path, resources_root):
    """A library with one adopted eight-tool generation and a ``kblast`` record bound to it."""
    source = tmp_path / "installed blast"
    tool_folder(source / "bin")
    identity = library(resources_root, source)
    resources.register(
        "kblast", {"bindings": {"blast": {"resource": identity, "entrypoint": "root"}}},
        resources_root,
    )
    return resources_root, identity


def detect(folder: Path, runner, workspace, token=None) -> Toolchain:
    source = resolve_source(Preferences(blast_folder=str(folder)))
    return Toolchain.detect(source, runner, workspace, token or Cancellation())


# ------------------------------------------------------------------ source precedence


def test_a_configured_folder_wins_and_never_falls_back(tmp_path, shared):
    root, _ = shared
    on_path = tool_folder(tmp_path / "on path")
    environ = {"PATH": str(on_path)}
    chosen = tmp_path / "chosen folder"
    chosen.mkdir()
    source = resolve_source(Preferences(blast_folder=str(chosen)), root, environ)
    # Even an empty chosen folder is the source; its missing tools are the probe's finding.
    assert source == ToolchainSource(
        ToolchainSourceKind.CONFIGURED, chosen, f"Folder: {chosen}", None, None
    )
    missing = tmp_path / "removed"
    source = resolve_source(Preferences(blast_folder=str(missing)), root, environ)
    assert source.kind is ToolchainSourceKind.CONFIGURED and source.folder == missing
    assert source.problem == (
        f"The chosen BLAST+ folder is not available: {missing}. Choose another folder in Settings."
    )
    regular = tmp_path / "a file"
    regular.write_text("x")
    assert resolve_source(Preferences(blast_folder=str(regular)), root, environ).problem


def test_the_registered_shared_record_binds_one_generation(tmp_path, shared):
    root, identity = shared
    on_path = tool_folder(tmp_path / "on path")
    source = resolve_source(Preferences(), root, {"PATH": str(on_path)})
    generation = root.resolve() / "tools" / "blast" / identity.replace("blast@", "").replace(":", "-")
    assert source == ToolchainSource(
        ToolchainSourceKind.SHARED,
        generation / "bin",
        f"Shared Resources: kblast → {identity}",
        None,
        identity,
    )
    assert identity.startswith("blast@2.17.0+:") and toolchain.shared_record_exists(root)
    for tool in TOOLS:
        assert os.access(source.folder / tool, os.X_OK)
    # The default root is the KBIOSUITE_RESOURCES override the fixtures point at this library.
    assert resolve_source(Preferences(), environ={"PATH": ""}) == source
    assert toolchain.shared_record_exists()


def test_opting_out_or_having_no_record_leads_to_discovery(tmp_path, shared, monkeypatch):
    root, _ = shared
    on_path = tool_folder(tmp_path / "on path")
    environ = {"PATH": str(on_path)}
    source = resolve_source(Preferences(use_shared_resources=False), root, environ)
    assert (source.kind, source.folder) == (ToolchainSourceKind.DISCOVERED, on_path.resolve())
    # A library without a kblast record, an empty library and a missing library all mean
    # "no shared BLAST+", not an error.
    (root / "consumers" / "kblast.json").unlink()
    for candidate in (root, tmp_path / "empty", tmp_path / "absent"):
        if candidate.name == "empty":
            candidate.mkdir()
        assert not toolchain.shared_record_exists(candidate)
        source = resolve_source(Preferences(), candidate, environ)
        assert source.kind is ToolchainSourceKind.DISCOVERED and source.problem is None
    monkeypatch.setenv("KBIOSUITE_RESOURCES", str(tmp_path / "absent"))
    assert not toolchain.shared_record_exists()
    assert resolve_source(Preferences(), environ={"PATH": ""}).kind is ToolchainSourceKind.NONE


def test_a_library_that_cannot_be_examined_is_reported_not_skipped(tmp_path, shared, monkeypatch):
    root, _ = shared
    on_path = tool_folder(tmp_path / "on path")
    (root / "consumers").chmod(0o000)
    try:
        assert toolchain.shared_record_exists(root)
        source = resolve_source(Preferences(), root, {"PATH": str(on_path)})
    finally:
        (root / "consumers").chmod(0o700)
    assert source.kind is ToolchainSourceKind.SHARED and source.folder is None
    assert "consumers/kblast.json" in source.problem and "unreadable" in source.problem
    broken = tmp_path / "library"
    monkeypatch.setenv("KBIOSUITE_RESOURCES", str(broken))
    broken.write_text("not a library")
    assert resolve_source(Preferences(), environ={"PATH": str(on_path)}).problem
    broken.unlink()
    broken.symlink_to(tmp_path / "unmounted", target_is_directory=True)
    assert resolve_source(Preferences(), environ={"PATH": str(on_path)}).problem


def break_record(root: Path, identity: str, tmp_path: Path, case: str) -> str:
    """Damage the library in one way; returns text the problem must contain."""
    record = root / "consumers" / "kblast.json"
    generation = root / "tools" / "blast" / identity.replace("blast@", "").replace(":", "-")
    if case == "malformed":
        record.write_text("{not json")
        return "unreadable"
    if case == "schema":
        record.write_text(json.dumps({"schema_version": 2, "bindings": {}}))
        return "Unsupported resource schema"
    if case == "not an object":
        record.write_text("[]")
        return "unreadable"
    if case == "no role":
        register(root, identity, role="rpsblast")
        return "no complete 'blast' binding"
    if case == "no entrypoint":
        record.write_text(json.dumps({"schema_version": 1, "bindings": {"blast": {"resource": identity}}}))
        return "no complete 'blast' binding"
    if case == "tool entrypoint":
        register(root, identity, entrypoint="blastp")
        return "must use the 'root' entrypoint"
    if case == "unknown generation":
        register(root, "blast@2.17.0+:0000000000000000")
        return "blast@2.17.0+:0000000000000000 is not a complete generation"
    if case == "other resource":
        source = tmp_path / "other"
        tool_folder(source / "bin")
        register(root, library(root, source, name="diamond"))
        return "must name a blast@… generation"
    if case == "seven tools":
        source = tmp_path / "seven"
        tool_folder(source / "bin")
        register(root, library(root, source, names=TOOLS[:-1], version="2.16.0+"))
        return "does not contain bin/blastdbcmd"
    if case == "not executable":
        source = tmp_path / "plain"
        tool_folder(source / "bin")
        (source / "bin" / "tblastx").chmod(0o644)
        register(root, library(root, source, version="2.16.0+"))
        return "bin/tblastx of blast@2.16.0+"
    if case == "no root entrypoint":
        source = tmp_path / "no root"
        tool_folder(source / "bin")
        register(root, library(root, source, version="2.16.0+", entrypoints={"blastp": "bin/blastp"}))
        return "is not a complete generation"
    if case == "wrong root":
        source = tmp_path / "wrong root"
        tool_folder(source / "bin")
        register(root, library(root, source, version="2.16.0+", entrypoints={"root": "bin"}))
        return "root entrypoint must refer to the generation directory"
    if case == "file removed":
        (generation / "bin" / "makeblastdb").unlink()
        return "Missing or changed resource file"
    if case == "file changed":
        with open(generation / "bin" / "blastn", "a") as handle:
            handle.write("# changed\n")
        return "Missing or changed resource file"
    if case == "fingerprint":
        catalog = json.loads((root / "catalog.json").read_text())
        catalog["resources"][identity]["fingerprint"] = "0" * 64
        (root / "catalog.json").write_text(json.dumps(catalog))
        return "Resource identity mismatch"
    if case == "no catalog":
        (root / "catalog.json").unlink()
        return "catalog.json"
    if case == "escaping path":
        catalog = json.loads((root / "catalog.json").read_text())
        catalog["resources"][identity]["path"] = "../outside"
        (root / "catalog.json").write_text(json.dumps(catalog))
        return "Unsafe resource path"
    raise AssertionError(case)


@pytest.mark.parametrize(
    "case",
    [
        "malformed", "schema", "not an object", "no role", "no entrypoint", "tool entrypoint",
        "unknown generation", "other resource", "seven tools", "not executable",
        "no root entrypoint", "file removed", "file changed", "fingerprint", "no catalog",
        "escaping path", "wrong root",
    ],
)
def test_a_broken_shared_record_is_an_error_and_never_a_fallback(tmp_path, shared, case):
    root, identity = shared
    on_path = tool_folder(tmp_path / "on path")
    expected = break_record(root, identity, tmp_path, case)
    source = resolve_source(Preferences(), root, {"PATH": str(on_path)})
    assert source.kind is ToolchainSourceKind.SHARED and source.folder is None
    assert expected in source.problem, source.problem
    # The message names the record, the registration command and both Settings alternatives.
    assert "consumers/kblast.json" in source.problem
    command = "uv run --locked --offline kbiosuite resources register kblast PINS.json"
    assert f"`{command}`" in source.problem
    assert "choose a BLAST+ folder or select “Search PATH and standard folders”" in source.problem
    assert source.detail.startswith("Shared Resources: kblast → ")
    # Opting out is the explicit way past a broken record.
    opted_out = resolve_source(Preferences(use_shared_resources=False), root, {"PATH": str(on_path)})
    assert opted_out.kind is ToolchainSourceKind.DISCOVERED


def test_discovery_takes_the_first_complete_folder(tmp_path, monkeypatch):
    seven = tool_folder(tmp_path / "seven", names=TOOLS[1:])
    plain = tool_folder(tmp_path / "plain")
    (plain / "blast_formatter").chmod(0o644)
    folders = tmp_path / "folders"
    tool_folder(folders, names=TOOLS[:-1])
    (folders / TOOLS[-1]).mkdir()  # a folder with a tool's name is not a tool
    first = tool_folder(tmp_path / "first complete")
    second = tool_folder(tmp_path / "second complete")
    link = tmp_path / "link to second"
    link.symlink_to(second, target_is_directory=True)
    path = ["", "relative/bin", str(tmp_path / "absent"), seven, plain, folders, link, first, second]
    source = resolve_source(Preferences(), environ={"PATH": ":".join(map(str, path))})
    # Links are resolved, so the linked folder is found under its real name.
    assert source == ToolchainSource(
        ToolchainSourceKind.DISCOVERED, second.resolve(), f"Found on PATH: {second.resolve()}"
    )
    # Conventional install folders are searched after PATH.
    conventional = tool_folder(tmp_path / "conventional")
    monkeypatch.setattr(toolchain, "DISCOVERY_DIRECTORIES", (str(seven), str(conventional)))
    source = resolve_source(Preferences(), environ={"PATH": f"{seven}:{first}"})
    assert source.folder == first.resolve() and source.detail.startswith("Found on PATH: ")
    source = resolve_source(Preferences(), environ={"PATH": f"{seven}:{plain}"})
    assert source.folder == conventional.resolve()
    assert source.detail == f"Found in {conventional.resolve()}"
    source = resolve_source(Preferences(), environ={})
    assert source.folder == conventional.resolve()
    monkeypatch.setattr(toolchain, "DISCOVERY_DIRECTORIES", (str(seven),))
    assert resolve_source(Preferences(), environ={"PATH": str(plain)}) == ToolchainSource(
        ToolchainSourceKind.NONE
    )
    # Tools that are links (as Homebrew installs them) count when their targets do.
    linked = tmp_path / "linked tools"
    linked.mkdir()
    for name in TOOLS:
        (linked / name).symlink_to(first / name)
    assert resolve_source(Preferences(), environ={"PATH": str(linked)}).folder == linked.resolve()


def test_the_conventional_folders_and_tool_list_are_the_documented_ones(monkeypatch):
    monkeypatch.undo()
    assert toolchain.DISCOVERY_DIRECTORIES == (
        "/opt/homebrew/bin", "/usr/local/bin", "/usr/local/ncbi/blast/bin",
    )
    assert TOOLS == (*PROGRAMS, "makeblastdb", "blast_formatter", "blastdbcmd")
    assert (toolchain.CONSUMER, toolchain.CONSUMER_ROLE, toolchain.CONSUMER_ENTRYPOINT) == (
        "kblast", "blast", "root",
    )


def test_resolving_runs_no_process_and_writes_nothing(tmp_path, shared, monkeypatch):
    root, _ = shared
    on_path = tool_folder(tmp_path / "on path")

    def snapshot():
        return sorted(
            (str(path), path.lstat().st_mtime_ns, path.lstat().st_size)
            for base in (root, on_path)
            for path in base.rglob("*")
        )

    before = snapshot()

    def refuse(*arguments, **options):
        raise AssertionError("resolving a source must not start a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "posix_spawn", refuse)
    environ = {"PATH": str(on_path)}
    kinds = [
        resolve_source(Preferences(), root, environ).kind,
        resolve_source(Preferences(use_shared_resources=False), root, environ).kind,
        resolve_source(Preferences(blast_folder=str(on_path)), root, environ).kind,
    ]
    assert kinds == [
        ToolchainSourceKind.SHARED, ToolchainSourceKind.DISCOVERED, ToolchainSourceKind.CONFIGURED
    ]
    assert snapshot() == before
    assert not any((on_path / f"{name}.calls").exists() for name in TOOLS)


# -------------------------------------------------------------------------- probing


def test_probe_of_a_complete_suite_reports_versions_flags_and_tasks(
    tmp_path, runner, workspace, shared
):
    root, identity = shared
    source = resolve_source(Preferences(), root, {"PATH": ""})
    tools = Toolchain.detect(source, runner, workspace, Cancellation())
    assert tools.state is ToolchainState.READY and tools.message is None and not tools.problems
    assert tuple(tools.paths) == TOOLS and tuple(tools.versions) == TOOLS
    assert tuple(tools.help) == PROGRAMS
    assert tools.version == "2.17.0+" and not tools.below_minimum
    assert tools.versions["makeblastdb"] == "makeblastdb: 2.17.0+"
    for name in TOOLS:
        assert tools.executable(name) == (source.folder / name).resolve()
        # -version for every tool, -help only for the five programs.
        assert calls(source.folder, name) == (
            ["-version", "-help"] if name in PROGRAMS else ["-version"]
        )
    # Shell scripts are not arm64 Mach-O files, so this suite is usable but not qualified.
    assert not tools.native and not tools.qualified
    expected = {"word_size", "gapopen", "gapextend", "matrix", "seg", "soft_masking",
                "qcov_hsp_perc", "num_threads"}
    for program in Program:
        assert tools.supported(program) == expected
        assert tools.supports("remote", program)  # an option that ends its line
        assert tools.supports("task", program) and tools.supports("parse_deflines", program)
        # Mentioned inside usage or a description, but not an option of this program.
        assert not tools.supports("dust", program) and not tools.supports("strand", program)
        assert not tools.supports("version", program) and not tools.supports("num", program)
    assert tools.resolved_task(Program.BLASTN) == "megablast"
    assert tools.resolved_task(Program.TBLASTX) == "tblastx"
    # The supported set is what the settings accept: unsupported filled fields are refused.
    arguments = SearchSettings(threads=4, matrix="BLOSUM80").arguments(
        Program.BLASTP, tools.supported(Program.BLASTP)
    )
    assert arguments == ["-evalue", "10", "-max_target_seqs", "500", "-num_threads", "4",
                         "-matrix", "BLOSUM80"]
    with pytest.raises(LocalError, match="does not support -strand"):
        SearchSettings().arguments(Program.BLASTN, tools.supported(Program.BLASTN))

    wire = tools.to_json(shared_available=True)
    assert list(wire) == list(READY)
    assert wire["state"] == "ready" and wire["source"] == "shared" and wire["resource"] == identity
    assert wire["detail"] == f"Shared Resources: kblast → {identity}"
    assert wire["folder"] == str(source.folder) and wire["version"] == "2.17.0+"
    assert wire["qualified"] is False and wire["message"] is None
    assert list(wire["tools"]) == list(TOOLS) and list(wire["supported"]) == list(PROGRAMS)
    assert wire["tools"]["blastx"] == {
        "path": str((source.folder / "blastx").resolve()), "version": "blastx: 2.17.0+",
        "problem": None,
    }
    assert wire["supported"]["blastp"] == [flag for flag in SETTING_FLAGS if flag in expected]
    assert wire["tasks"] == READY["tasks"]
    assert tools.to_json()["shared_available"] is True  # the fixtures' Resources root
    json.dumps(wire)


def test_the_qualified_label_needs_the_qualified_version_on_native_tools():
    source = ToolchainSource(ToolchainSourceKind.CONFIGURED, Path("/opt/blast/bin"))

    def suite(version: str, native: bool = True, names=TOOLS) -> Toolchain:
        return Toolchain(
            source,
            source.folder,
            paths={name: source.folder / name for name in names},
            versions={name: f"{name}: {version}" for name in names},
            native=native,
        )

    assert suite("2.17.0+").qualified and suite("2.17.0+").state is ToolchainState.READY
    for other in (suite("2.17.0+", native=False), suite("2.16.0+"), suite("2.18.0+"),
                  suite("2.17.0"), suite("2.17.0+", names=TOOLS[:-1])):
        assert not other.qualified
    # Versions at or above the floor run; they are only labelled differently.
    assert suite("2.15.0+").state is ToolchainState.READY and not suite("2.15.0+").below_minimum
    assert suite("2.14.1+").below_minimum and suite("2.14.1+").state is ToolchainState.PROBLEM
    assert not suite("unknown.build").below_minimum
    assert toolchain.version_number("2.17.0+") == (2, 17, 0)
    assert toolchain.version_number("2.9") == (2, 9, 0) and toolchain.version_number("x.y") is None
    assert (2, 9, 0) < toolchain.MINIMUM_VERSION <= (2, 15, 0) < (2, 17, 0)
    unprobed = Toolchain(source, source.folder).to_json(shared_available=False)
    assert unprobed["version"] is None and unprobed["tasks"] == READY["tasks"]
    assert all(flags == [] for flags in unprobed["supported"].values())
    # Before the first probe the session reports the resolved source as unchecked; apart
    # from the source lines that is the contract's unchecked example.
    unchecked = Toolchain(source, source.folder).to_json(False, ToolchainState.UNCHECKED)
    example = EXAMPLES["status"]["unchecked"]["toolchain"]
    assert (unchecked["source"], unchecked["folder"]) == ("configured", "/opt/blast/bin")
    assert unchecked["state"] == "unchecked" and unchecked["message"] is None
    assert {**unchecked, "source": "none", "folder": None} == example
    checking = Toolchain(ToolchainSource(ToolchainSourceKind.NONE)).to_json(
        False, ToolchainState.CHECKING
    )
    assert checking == EXAMPLES["status"]["checking"]["toolchain"]


def test_native_slices_are_read_from_the_file_header(tmp_path, supervisor):
    assert toolchain.has_arm64_slice(supervisor)
    arm64, intel = (0x0100000C).to_bytes(4, "little"), (0x01000007).to_bytes(4, "little")
    thin = tmp_path / "thin"
    thin.write_bytes(b"\xcf\xfa\xed\xfe" + arm64 + bytes(24))
    assert toolchain.has_arm64_slice(thin)
    thin.write_bytes(b"\xcf\xfa\xed\xfe" + intel + bytes(24))
    assert not toolchain.has_arm64_slice(thin)

    def universal(*cpus: int) -> bytes:
        table = b"".join(cpu.to_bytes(4, "big") + bytes(16) for cpu in cpus)
        return b"\xca\xfe\xba\xbe" + len(cpus).to_bytes(4, "big") + table

    thin.write_bytes(universal(0x01000007, 0x0100000C))
    assert toolchain.has_arm64_slice(thin)
    thin.write_bytes(universal(0x01000007))
    assert not toolchain.has_arm64_slice(thin)
    thin.write_bytes(b"\xca\xfe\xba\xbe" + (2**31).to_bytes(4, "big"))  # an absurd slice count
    assert not toolchain.has_arm64_slice(thin)
    thin.write_text("#!/bin/sh\n")
    assert not toolchain.has_arm64_slice(thin)
    assert not toolchain.has_arm64_slice(tmp_path / "absent")
    assert not toolchain.has_arm64_slice(tmp_path)


def test_missing_and_unusable_tools_are_reported_one_by_one(tmp_path, runner, workspace):
    folder = tool_folder(tmp_path / "blast bin", version="2.16.0+")
    (folder / "blastdbcmd").unlink()
    tools = detect(folder, runner, workspace)
    sentence = "blastdbcmd is missing or not executable in the selected BLAST+ folder."
    assert tools.problems == {"blastdbcmd": sentence}
    assert tools.state is ToolchainState.PROBLEM
    assert tools.message == f"7 of 8 BLAST+ tools are usable. {sentence}"
    assert tools.version == "2.16.0+" and not tools.qualified
    assert tools.executable("blastp") == (folder / "blastp").resolve()
    with pytest.raises(LocalError, match="blastdbcmd is missing or not executable"):
        tools.executable("blastdbcmd")
    with pytest.raises(LocalError, match="psiblast is unavailable. Select a working BLAST+"):
        tools.executable("psiblast")
    wire = tools.to_json(shared_available=False)
    problem = EXAMPLES["status"]["problem"]["toolchain"]
    assert (wire["state"], wire["message"], wire["version"], wire["qualified"]) == (
        problem["state"], problem["message"], problem["version"], problem["qualified"]
    )
    assert wire["tools"]["blastdbcmd"] == {"path": None, "version": None, "problem": sentence}

    toolchain.clear_probe_cache()
    write_tool(folder, "blastdbcmd", "2.16.0+")
    (folder / "blastdbcmd").chmod(0o644)  # present, not executable
    (folder / "blastx").unlink()
    (folder / "blastx").symlink_to(tmp_path / "dangling")  # a link to nothing
    write_tool(folder, "tblastn", version_action="echo 'tblastn unknown.build'")
    write_tool(folder, "tblastx", version_action="true")
    write_tool(folder, "makeblastdb", version_action="echo 'license expired' >&2; exit 1")
    write_tool(folder, "blastn", "2.16.0+", help_action="echo 'no help' >&2; exit 3")
    write_tool(folder, "blast_formatter", version_action="kill -KILL $$")
    tools = detect(folder, runner, workspace)
    assert list(tools.paths) == ["blastp"] and tools.state is ToolchainState.PROBLEM
    assert tools.problems == {
        "blastn": "blastn failed (exit 3). no help",
        "blastx": "blastx is missing or not executable in the selected BLAST+ folder.",
        "tblastn": "tblastn did not report a BLAST+ version.",
        "tblastx": "tblastx did not report a BLAST+ version.",
        "makeblastdb": "makeblastdb failed (exit 1). license expired",
        "blast_formatter": (
            "blast_formatter failed (exit 137). macOS may have prevented this executable from "
            "running. Choose a working BLAST+ installation."
        ),
        "blastdbcmd": "blastdbcmd is missing or not executable in the selected BLAST+ folder.",
    }
    assert tools.message == "1 of 8 BLAST+ tools are usable. blastn failed (exit 3). no help"
    # blastn answered -version before its help failed, so its version line is still shown.
    assert tools.to_json(False)["tools"]["blastn"] == {
        "path": None, "version": "blastn: 2.16.0+", "problem": "blastn failed (exit 3). no help",
    }


def test_a_probe_that_hangs_is_stopped_and_reported(tmp_path, runner, workspace, monkeypatch):
    folder = tool_folder(tmp_path / "bin")
    report = tmp_path / "pid"
    write_tool(folder, "tblastn", version_action=f'echo $$ > "{report}"; exec /bin/sleep 300')
    monkeypatch.setattr(toolchain, "PROBE_TIMEOUT", 0.5)
    tools = detect(folder, runner, workspace)
    assert tools.problems == {
        "tblastn": "tblastn did not respond within 0.5 seconds. Check this BLAST+ installation."
    }
    assert len(tools.paths) == 7 and tools.state is ToolchainState.PROBLEM
    stopped = subprocess.run(["/bin/ps", "-o", "stat=", "-p", report.read_text().strip()],
                             capture_output=True, text=True, check=False)
    assert stopped.stdout.strip() in ("", "Z")
    monkeypatch.undo()
    assert toolchain.PROBE_TIMEOUT == 6.0 and toolchain.HELP_LIMIT == 200_000


def test_mixed_versions_are_rejected_against_the_first_one_seen(tmp_path, runner, workspace):
    folder = tool_folder(tmp_path / "bin")
    write_tool(folder, "blastx", "2.16.0+")
    write_tool(folder, "blastdbcmd", "2.12.0+")
    tools = detect(folder, runner, workspace)
    assert tools.problems == {
        "blastx": (
            "blastx is version 2.16.0+, but this suite contains 2.17.0+. "
            "Choose one compatible BLAST+ installation."
        ),
        "blastdbcmd": (
            "blastdbcmd is version 2.12.0+, but this suite contains 2.17.0+. "
            "Choose one compatible BLAST+ installation."
        ),
    }
    assert tools.version == "2.17.0+" and len(tools.paths) == 6
    assert tools.state is ToolchainState.PROBLEM and not tools.qualified
    assert tools.message.startswith("6 of 8 BLAST+ tools are usable. blastx is version 2.16.0+")
    assert calls(folder, "blastx") == ["-version"]  # rejected before its help was read
    assert tools.to_json(False)["tools"]["blastx"]["version"] == "blastx: 2.16.0+"
    assert "blastx" not in tools.help and tools.supported(Program.BLASTX) == frozenset()


def test_a_suite_below_the_floor_is_not_usable(tmp_path, runner, workspace):
    folder = tool_folder(tmp_path / "old bin", version="2.14.1+")
    tools = detect(folder, runner, workspace)
    assert tools.version == "2.14.1+" and tools.below_minimum and not tools.qualified
    assert tools.state is ToolchainState.PROBLEM and tools.paths == {} and tools.help == {}
    assert tools.problems["blastn"] == (
        "blastn is version 2.14.1+, but Kblast needs BLAST+ 2.15.0 or later. "
        "Choose a newer BLAST+ installation."
    )
    assert set(tools.problems) == set(TOOLS)
    assert tools.message == (
        "BLAST+ 2.14.1+ is older than 2.15.0, the oldest version Kblast supports. "
        "Choose a newer BLAST+ installation."
    )
    with pytest.raises(LocalError, match="needs BLAST\\+ 2.15.0 or later"):
        tools.executable("makeblastdb")
    assert all(calls(folder, name) == ["-version"] for name in TOOLS)
    # The floor itself and a later version that is not the qualified one both run.
    for version in ("2.15.0+", "2.18.0+"):
        toolchain.clear_probe_cache()
        accepted = detect(tool_folder(tmp_path / version, version=version), runner, workspace)
        assert accepted.state is ToolchainState.READY and not accepted.qualified
        assert accepted.version == version


def test_an_unusable_source_gives_every_tool_the_same_sentence(tmp_path, runner, workspace):
    none = Toolchain.detect(
        ToolchainSource(ToolchainSourceKind.NONE), runner, workspace, Cancellation()
    )
    assert none.state is ToolchainState.MISSING and none.folder is None
    assert none.message == EXAMPLES["status"]["missing"]["toolchain"]["message"]
    assert none.problems == dict.fromkeys(TOOLS, none.message)
    wire = none.to_json(shared_available=False)
    assert wire["source"] == "none" and wire["folder"] is None and wire["version"] is None
    assert wire["tasks"] == READY["tasks"]

    removed = resolve_source(Preferences(blast_folder=str(tmp_path / "removed")))
    tools = Toolchain.detect(removed, runner, workspace, Cancellation())
    assert tools.state is ToolchainState.PROBLEM and tools.message == removed.problem
    assert tools.problems == dict.fromkeys(TOOLS, removed.problem)

    broken = ToolchainSource(ToolchainSourceKind.SHARED, problem="The record cannot be used.")
    tools = Toolchain.detect(broken, runner, workspace, Cancellation())
    assert tools.state is ToolchainState.PROBLEM and tools.message == "The record cannot be used."
    with pytest.raises(LocalError, match="The record cannot be used."):
        tools.executable("blastp")


def test_probes_are_cached_by_file_identity_and_failures_are_retried(tmp_path, runner, workspace):
    folder = tool_folder(tmp_path / "bin")
    write_tool(folder, "blastdbcmd", version_action="echo 'not ready' >&2; exit 1")
    first = detect(folder, runner, workspace)
    assert set(first.problems) == {"blastdbcmd"}
    second = detect(folder, runner, workspace)
    assert second.paths == first.paths and second.help == first.help
    assert second.versions == first.versions and second.problems == first.problems
    for name in TOOLS[:-1]:
        # Probed once; the second detection ran nothing for an unchanged file.
        assert calls(folder, name) == (["-version", "-help"] if name in PROGRAMS else ["-version"])
    assert calls(folder, "blastdbcmd") == ["-version", "-version"]  # a failure is never cached
    # A changed file is probed again; its neighbours are not.
    write_tool(folder, "blastdbcmd")
    write_tool(folder, "blastp", task="blastp-fast")
    third = detect(folder, runner, workspace)
    assert third.state is ToolchainState.READY
    assert third.resolved_task(Program.BLASTP) == "blastp-fast"
    assert calls(folder, "blastp") == ["-version", "-help"] * 2
    assert calls(folder, "blastn") == ["-version", "-help"]
    missing = detect(folder, CommandRunner(tmp_path / "absent-helper"), workspace)
    assert missing.problems == dict.fromkeys(TOOLS, process.SUPERVISOR_MISSING)
    toolchain.clear_probe_cache()
    detect(folder, runner, workspace)
    assert calls(folder, "blastn") == ["-version", "-help"] * 2
    # A cached suite still shows a version mismatch introduced by one changed tool.
    write_tool(folder, "makeblastdb", "2.16.0+")
    assert "makeblastdb is version 2.16.0+" in detect(folder, runner, workspace).problems["makeblastdb"]


def test_cancellation_and_a_missing_helper(tmp_path, runner, workspace):
    folder = tool_folder(tmp_path / "bin")
    token = Cancellation()
    token.cancel()
    with pytest.raises(Cancelled):
        detect(folder, runner, workspace, token)
    assert not any(calls(folder, name) for name in TOOLS)

    class AfterThree(Cancellation):
        checks = 0

        def check(self):
            self.checks += 1
            if self.checks > 6:  # the probe checks once per tool and the runner once per command
                self.cancel()
            super().check()

    with pytest.raises(Cancelled):
        detect(folder, runner, workspace, AfterThree())
    assert calls(folder, "blastn") and not calls(folder, "blastdbcmd")
    # Without the helper no tool is run, and every tool says why.
    toolchain.clear_probe_cache()
    for name in TOOLS:
        (folder / f"{name}.calls").unlink(missing_ok=True)
    unsupervised = detect(folder, CommandRunner(tmp_path / "absent-helper"), workspace)
    assert unsupervised.problems == dict.fromkeys(TOOLS, process.SUPERVISOR_MISSING)
    assert unsupervised.state is ToolchainState.PROBLEM
    assert not any(calls(folder, name) for name in TOOLS)


def test_capability_parsing_follows_the_reference(tmp_path):
    source = ToolchainSource(ToolchainSourceKind.CONFIGURED, tmp_path)

    def with_help(text: str) -> Toolchain:
        return Toolchain(source, tmp_path, help={"blastn": text})

    tools = with_help(" -dust <String>\n -strand\n   see -word_size and (-gapopen)\n\t-penalty 1\n")
    # As in the reference, the test is a substring: a mention between spaces counts too.
    assert tools.supported(Program.BLASTN) == {"dust", "strand", "word_size"}
    assert tools.supported(Program.BLASTP) == frozenset()  # no help for that program
    assert not with_help(" -strand").supports("strand", Program.BLASTN)  # neither space nor newline
    # The default follows the first -task line within eight lines; quotes are trimmed.
    filler = "   note\n"
    task = " -task <String>\n" + filler * 7 + "   Default = `megablast'\n"
    assert with_help(task).resolved_task(Program.BLASTN) == "megablast"
    assert with_help(" -task <String>\n" + filler * 8 + "   Default = `megablast'\n").resolved_task(
        Program.BLASTN
    ) == "blastn"
    assert with_help("   Default = `megablast'\n -task <String>\n").resolved_task(
        Program.BLASTN
    ) == "blastn"
    assert with_help(" -task <String>\n   Default = ' dc-megablast `\n").resolved_task(
        Program.BLASTN
    ) == "dc-megablast"
    assert with_help("  -task indented\n   Default = `x'\n").resolved_task(Program.BLASTN) == "blastn"
    assert with_help("").resolved_task(Program.BLASTX) == "blastx"
    assert tools.to_json(False)["tasks"]["blastp"] == "blastp"


# ------------------------------------------------------------------- real BLAST+


def test_real_shared_blast_is_complete_native_and_qualified(blast_bin, supervisor, local_home):
    source = resolve_source(Preferences(blast_folder=str(blast_bin)))
    with Workspace(local_home / "Jobs") as workspace:
        tools = Toolchain.detect(source, CommandRunner(supervisor), workspace, Cancellation())
        again = Toolchain.detect(source, CommandRunner(supervisor), workspace, Cancellation())
    assert tools.problems == {} and tools.state is ToolchainState.READY
    assert tuple(tools.paths) == TOOLS and again.paths == tools.paths
    assert {line.split(" ")[-1] for line in tools.versions.values()} == {"2.17.0+"}
    assert tools.versions["blast_formatter"] == "blast_formatter: 2.17.0+"
    assert tools.version == "2.17.0+" and tools.native and tools.qualified
    wire = tools.to_json(shared_available=False)
    # The flag sets and default tasks recorded in the wire contract are the real ones.
    assert wire["supported"] == READY["supported"]
    assert wire["tasks"] == READY["tasks"]
    for program in Program:
        assert len(tools.help[program.value]) > 5_000
        assert tools.supports("evalue", program) and tools.supports("max_target_seqs", program)
        assert tools.supports("outfmt", program) and tools.supports("db", program)
        assert not tools.supports("nonexistent_option", program)
        SearchSettings(threads=2).arguments(program, tools.supported(program))
