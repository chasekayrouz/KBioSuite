"""The private startup check has no dependency on a configured user account."""

import json

import pytest
from install_acceptance import private_environment, read_ready, startup


def test_private_gui_environment_does_not_inherit_owner_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "unused-fixture-value")
    monkeypatch.setenv("KSTACK_RESOURCES", "external-location")
    home = tmp_path / "home"
    env = private_environment(home)
    assert not {"NCBI_API_KEY", "KSTACK_RESOURCES", "PYTHONPATH"} & env.keys()
    assert env["HOME"] == env["CFFIXED_USER_HOME"] == str(home)
    for key in ("KBLAST_LOCAL_HOME", "KANNOTATE_HOME", "KMATCH_HOME", "KMATCH_CACHE",
                "KBIOSUITE_RESOURCES", "TMPDIR"):
        assert env[key].startswith(str(home) + "/")


def test_private_startup_checks_empty_homes_and_never_opens_tools_by_identifier(tmp_path):
    env = private_environment(tmp_path / "home")
    assert startup("KBioSuite", tmp_path) == (["--smoke-idle"], None)
    for name, field, key in [("Kmatch", "home", "KMATCH_HOME"),
                             ("Kannotate", "runtime", "KANNOTATE_HOME")]:
        args, report = startup(name, tmp_path)
        assert args == ["--bridge-check-dir", tmp_path]
        report.write_text(json.dumps({"ok": True, field: "unrelated"}))
        with pytest.raises(RuntimeError, match="wrong data directory"):
            read_ready(report, name, env)
        report.write_text(json.dumps({"ok": True, field: env[key]}))
        assert read_ready(report, name, env)
    args, report = startup("Kblast", tmp_path)
    assert "--check-eutils" not in args and tmp_path / "runs" in args
    report.write_text(json.dumps({"ok": True, "eutils_key_configured": True}))
    with pytest.raises(RuntimeError, match="credentials"):
        read_ready(report, "Kblast", env)


def test_retries_only_the_exact_private_registration(tmp_path, monkeypatch):
    import plistlib

    import install_acceptance as acceptance

    twin = tmp_path / "Kmatch.app"
    (twin / "Contents").mkdir(parents=True)
    identifier = "org.kbiosuite.kmatch.acceptance.fixture"
    (twin / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
    observations = iter([{twin}, set()])
    monkeypatch.setattr(acceptance, "registrations", lambda: next(observations))
    commands = []
    monkeypatch.setattr(acceptance.subprocess, "run", lambda args, **kw: commands.append(args))
    with pytest.raises(RuntimeError, match="identity changed"):
        acceptance.unregister_twin(twin, "different-identifier")
    assert not commands
    acceptance.unregister_twin(twin, identifier)
    assert commands == [[acceptance.LSREGISTER, "-u", twin]] * 2
