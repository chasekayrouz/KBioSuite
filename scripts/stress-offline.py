"""Repeat deterministic workload/error lifecycles; no network or app launches."""

import argparse
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]

# Real BLAST+ lifecycles plus deterministic interruption at specific mutation boundaries.
LOCAL_CASES = (
    "test_stress.py",
    "test_engine_database.py::test_cancel_during_import",
    "test_engine_search.py::test_cancel_each_search_stage",
    "test_engine_search.py::test_cancel_while_real_command_is_running",
    "test_engine_search.py::test_cancel_while_indexing_real_rows",
    "test_engine_search.py::test_cancel_during_csv_writing_preserves_previous_file",
    "test_process.py::test_cancel_immediately_after_launch",
    "test_library.py::test_publication_crash_recovery",
    "test_session.py::test_read_results_during_export_and_late_cancel_after_export_commit",
    "test_workspace.py::test_partial_export_failure_cancellation_and_permission_preserve_destination",
    "test_workspace.py::test_a_killed_export_leaves_a_partial_that_recovery_removes",
    "test_exports.py::test_mid_export_cancel_preserves_destination",
    "test_exports.py::test_one_pair_200000_hsps_bounded_rss",
)


def run_workload(name, paths, junit):
    with TemporaryDirectory(dir=junit.parent, prefix="work-") as work:
        root = Path(work)
        env = {
            **os.environ,
            "KBIOSUITE_RESOURCES": str(root / "Resources"),
            "KBLAST_LOCAL_HOME": str(root / "Local"),
            "KANNOTATE_HOME": str(root / "Kannotate"),
            "KMATCH_HOME": str(root / "Kmatch"),
            "KMATCH_CACHE": str(root / "Kmatch-cache"),
        }
        options = []
        if name == "kblast-local":
            env.update(KBLAST_LOCAL_INTEGRATION="1", PYTHONPATH=str(ROOT / "tests/kblast"))
            options = ["-p", "local.stress_audit", "-o", "junit_family=xunit1"]
        return subprocess.run(
            [
                sys.executable, "-m", "pytest", "-q", *options, *paths,
                f"--basetemp={root / 'pytest'}", f"--junitxml={junit}",
            ],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("iterations must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    suites = {
        "kblast": [
            "tests/kblast/test_blast_lifecycle.py",
            "tests/kblast/test_rid_import.py",
            "tests/kblast/test_retrieval.py",
            "tests/kblast/test_pipeline.py",
        ],
        "kblast-local": [f"tests/kblast/local/{case}" for case in LOCAL_CASES],
        "kannotate": [
            "tests/kannotate/test_gui.py",
            "tests/kannotate/test_desktop_api.py",
            "tests/kannotate/test_io.py",
        ],
        # Engines are faked: export/cancellation and database activation lifecycles only.
        "kmatch": [
            "tests/kmatch/test_kmatch_core.py",
            "tests/kmatch/test_alignment.py",
            "tests/kmatch/test_stabilization.py",
        ],
    }
    report = {
        "status": "passed",
        "layer": "offline stress",
        "started_at": datetime.now(UTC).isoformat(),
        "results": [],
    }
    for name, paths in suites.items():
        for iteration in range(args.iterations):
            stamp = f"{name}-{iteration + 1:02d}"
            started = time.perf_counter()
            junit = output / (stamp + ".xml")
            result = run_workload(name, paths, junit)
            (output / (stamp + ".log")).write_text(result.stdout + result.stderr)
            entry = {
                "component": name,
                "iteration": iteration + 1,
                "status": "passed" if result.returncode == 0 else "failed",
                "seconds": round(time.perf_counter() - started, 3),
                "exit_code": result.returncode,
            }
            if junit.exists():
                suite = ET.parse(junit).getroot().find("testsuite")
                entry.update(
                    {
                        key: int(suite.get(key, "0"))
                        for key in ["tests", "failures", "errors", "skipped"]
                    }
                )
                if name == "kblast-local":
                    entry["workloads"] = [
                        {
                            "name": case.get("name"), "seconds": float(case.get("time")),
                            **{
                                prop.get("name"): int(prop.get("value"))
                                for prop in case.findall("properties/property")
                            },
                        } for case in suite.findall("testcase")
                    ]
                    if entry["skipped"]:
                        entry["status"] = "failed"
            report["results"].append(entry)
            if entry["status"] == "failed":
                report["status"] = "failed"
            (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    if report["status"] == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
