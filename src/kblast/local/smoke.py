"""Exercise the Local workspace in its native window using generated, offline inputs."""

import csv
import hashlib
import json
import random
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from .models import JOBS, STAGING


def run_local_smoke(desktop, session, output, phase="workflow"):
    """Drive the page controls; inject only the paths normally returned by modal dialogs."""
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    js = desktop._window.run_js

    def wait(check, description):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.05)
        state = session.snapshot()
        raise ValueError(
            f"Local smoke timed out waiting for {description}. "
            f"{state['outcome']} {state['blocked'] or ''}"
        )

    def element(selector):
        return f"document.querySelector({json.dumps(selector)})"

    def click(selector):
        node = element(selector)
        wait(lambda: js(f"!!{node} && !{node}.disabled"), selector)
        js(f"{node}.click()")

    def fill(selector, value, event="input"):
        node = element(selector)
        js(f"{node}.value={json.dumps(value)};{node}.dispatchEvent(new Event('{event}'))")

    def text_in(selector, text):
        wait(lambda: js(f"{element(selector)}?.textContent.includes({json.dumps(text)})"), text)

    def completed(kind, previous=None):
        def check():
            outcome = session.snapshot()["outcome"]
            if outcome and outcome["kind"] == kind and outcome["operation_id"] != previous:
                if outcome["status"] != "completed":
                    raise ValueError(outcome["message"])
                return True
            return False

        wait(check, kind)
        return session.snapshot()["outcome"]

    def active(name):
        return js(
            f"{element('#workspace-tab-' + name)}?.getAttribute('aria-selected') === 'true'"
            f" && {element('#' + name + '-workspace')}?.hidden === false"
        )

    def no_workspaces():
        for folder in (JOBS, STAGING):
            if names := list((session.root / folder).iterdir()):
                raise ValueError(f"Unexpected {folder} entries: {names}")

    wait(lambda: active("ncbi"), "default NCBI workspace")
    click("#workspace-tab-local")
    wait(lambda: active("local"), "Local workspace")
    text_in("#lb-tool-chip-text", "ready")
    state = session.snapshot()
    if not state["can_run"]:
        raise ValueError(state["blocked"])
    no_workspaces()
    evidence = {
        "ok": True,
        "tabs": ["ncbi", "local"],
        "supervisor": str(session.runner.supervisor),
        "toolchain": state["toolchain"],
        "library": str(session.root),
    }
    if phase == "ready":
        return evidence

    protein = "".join(random.Random(81).choices("ACDEFGHIKLMNPQRSTVWY", k=130))
    assert hashlib.sha256(protein.encode()).hexdigest() == (
        "4fe0606b8cacefc26b896bc94c967667eb0db9e5368a9961a023165b8a6b764e"
    )
    if phase in ("close", "interrupt"):
        copies = 1000 if phase == "interrupt" else 1
        click("#lb-program-blastp")
        for side, count in (("query", min(100, copies)), ("subject", copies)):
            click(f"#lb-{side}-kind-paste")
            fill(f"#lb-{side}-paste", "".join(f">{i}\n{protein}\n" for i in range(count)))
        click("#lb-run")
        if phase == "interrupt":
            wait(lambda: session.snapshot()["operation"], "search admission")
            return evidence
        completed("search")
        held = session.snapshot()["result"]["id"]
        from PyObjCTools import AppHelper

        def request_close():
            AppHelper.callAfter(desktop._window.native.performClose_, None)
            wait(lambda: js("document.querySelector('#lb-close-dialog').open"), "close dialog")
            if session.snapshot()["close_request"]["reason"] != "result":
                raise ValueError("Native close did not identify the held result.")

        request_close()
        click("#lb-close-keep")
        wait(lambda: session.snapshot()["close_request"] is None, "Keep working")
        if session.snapshot()["result"]["id"] != held:
            raise ValueError("Declining native close lost the result.")
        request_close()
        return {**evidence, "held_result": held, "close_prompt": True}

    query = f">matching query\n{protein}\n>no hit\n" + "P" * 90
    subject = output / "local-subject.fa"
    subject.write_text(f">matching subject\n{protein}\n")
    table, html, streamed = [output / name for name in ("hits.csv", "hits.html", "stream.csv")]
    with ExitStack() as stack:
        stack.enter_context(patch.object(desktop, "pick_files", return_value=[str(subject)]))
        stack.enter_context(
            patch.object(
                desktop, "pick_destination", side_effect=[str(table), str(html), str(streamed)]
            )
        )
        click("#lb-program-blastp")
        click("#lb-query-kind-paste")
        fill("#lb-query-paste", query)
        fill("#lb-evalue", "1e-8")
        click("#lb-subject-kind-files")
        click("#lb-subject-choose")
        text_in("#lb-subject-files", subject.name)
        click("#lb-subject-save")
        fill("#lb-subject-save-name", "Smoke database")
        click("#lb-run")
        searched = completed("search")
        current = session.snapshot()["result"]
        if current["hit_count"] != 1 or current["query_count"] != 2 or len(searched["saved"]) != 1:
            raise ValueError("Local smoke expected two queries, one hit and one saved database.")
        click("#lb-result-query-kb2")
        text_in("#lb-hits-content", "No reported subject hits")
        click("#lb-result-query-kb1")
        click("#lb-hit-rows .lb-hit-name")
        text_in("#lb-alignment-text", protein[:15])
        click("#workspace-tab-ncbi")
        wait(lambda: active("ncbi"), "NCBI panel after search")
        click("#workspace-tab-local")
        wait(lambda: active("local"), "Local panel after search")
        if session.snapshot()["result"]["id"] != current["id"]:
            raise ValueError("Switching workspaces discarded the interactive result.")
        previous = None
        for fmt in ("csv", "html"):
            click("#lb-export")
            click(f"#lb-export-format-{fmt}")
            click("#lb-export-all")
            click("#lb-export-go")
            previous = completed("export", previous)["operation_id"]
            text_in("#lb-status-text", "Export complete")
        click("#lb-dismiss")
        click("#lb-confirm-go")
        completed("dismiss")
        no_workspaces()
        click("#lb-tab-search")
        click("#lb-subject-kind-saved")
        saved_id = searched["saved"][0]["id"]
        wait(
            lambda: js(
                f"!!document.querySelector('#lb-subject-saved option[value=\"{saved_id}\"]')"
            ),
            "saved database",
        )
        fill("#lb-subject-saved", saved_id, "change")
        click("#lb-mode-csv")
        click("#lb-csv-destination-button")
        click("#lb-run")
        outcome = completed("search", searched["operation_id"])
    no_workspaces()
    with table.open(newline="") as a, streamed.open(newline="") as b:
        indexed_rows = list(csv.reader(a, strict=True))
        streamed_rows = list(csv.reader(b, strict=True))
    if (
        indexed_rows != streamed_rows
        or len(streamed_rows) != 2
        or len(indexed_rows[1]) != len(indexed_rows[0])
        or not html.read_text().rstrip().endswith("</body></html>")
        or not js(
            "(() => {const doc = new DOMParser().parseFromString("
            + json.dumps(html.read_text())
            + ", 'text/html'); return doc.title === 'Kblast Local BLAST report'"
            " && doc.querySelectorAll('section table').length === 2"
            " && doc.querySelector('tbody td')?.textContent.includes('matching subject')"
            " && doc.querySelector('section pre')?.textContent.includes("
            + json.dumps(protein)
            + ");})()"
        )
        or outcome["csv"]["rows"] != 1
        or session.snapshot()["result"] is not None
    ):
        raise ValueError("Local smoke export or final result state did not match the search.")
    return {
        **evidence,
        "program": "blastp",
        "version": current["details"]["version"],
        "queries": 2,
        "hits": 1,
        "no_hit_queries": 1,
        "alignment_opened": True,
        "result_survived_tab_switch": True,
        "dismissed": True,
        "csv_rows": 1,
        "saved_database": saved_id,
        "exports": [p.name for p in (table, html, streamed)],
        "picker_paths_injected": True,
    }
