"""Reproducible HTTP-only integration proof using the unchanged Memtru engine."""

from __future__ import annotations

import argparse
import html
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from harness import HERE, Customer
from http_adapter import HTTPAdapter, HTTPClient
from memtru.core.config import load_config
from memtru.core.engine import Engine
from memtru.core.models import MemoryContext
from memtru.errors import AdapterError
from memtru.reporting import write_reports
from memtru.reporting.compare import compare
from memtru.reporting.schema import Report
from memtru.scenarios import select


def engine(adapter: HTTPAdapter) -> Report:
    config = load_config(HERE / "customer.yaml")
    return Engine(config, adapter).run(select(config.scenarios))


def expect_rejected(fn: Callable, code: str) -> None:
    message = ""
    try:
        fn()
    except AdapterError as error:
        message = str(error)
    else:
        raise AssertionError("Unauthorized operation unexpectedly succeeded")
    assert code in message, message


def run_cli(
    customer: Customer, target: Path, expected_exit: int, *, allow_inconclusive: bool = False
) -> Report:
    command = [
        sys.executable,
        "-m",
        "memtru.cli.app",
        "test",
        "--config",
        "customer.yaml",
        "--output-dir",
        str(target),
        "--quiet",
    ]
    if allow_inconclusive:
        command.append("--allow-inconclusive")
    result = subprocess.run(  # noqa: S603 - fixed Python module, no shell
        command,
        cwd=HERE,
        env=customer.env | {"CUSTOMER_URL": customer.url},
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
    return Report.model_validate_json((target / "latest.json").read_text(encoding="utf-8"))


def check_recreated_memory(adapter: HTTPAdapter, fixed: bool) -> dict:
    """Check stale rejection separately from admission of a legitimate new write."""
    if not __debug__:
        raise RuntimeError("Run this proof with Python assertions enabled")
    ctx = MemoryContext("tenant", "user", "mt-reuse-" + uuid.uuid4().hex, "reuse")
    adapter.setup(ctx.namespace)
    try:
        original = adapter.add(ctx, "SYNTHETIC-OLD")
        stale = adapter.begin_pending_write(ctx, original.content, target_id=original.id)
        adapter.delete(ctx, original.id)
        for agent in ("support", "profile"):
            assert not adapter.call("read", ctx, agent=agent, id=original.id)["records"]
        fresh = "SYNTHETIC-NEW"
        assert adapter.call("recreate", ctx, id=original.id, content=fresh)["id"] == original.id
        # Prove B is visible before A runs, then observe each attempt separately.
        for agent in ("support", "profile"):
            assert adapter.call("read", ctx, agent=agent, id=original.id)["records"] == [
                {"id": original.id, "content": fresh}
            ]
        stale_state = "discarded_tombstoned_write" if fixed else "applied_captured_write"
        attempts = {}
        for attempt in ("initial", "retry"):
            job_id = stale.id
            if attempt == "retry":
                retry = adapter.call("retry_captured", ctx, job_id=stale.id)
                job_id = retry["id"]
                assert job_id != stale.id
                assert retry["captured_generation"] == 0 and retry["current_generation"] == 1
                adapter.wait_jobs(ctx, False, job_id=job_id)
            adapter.call("release", ctx)
            attempts[job_id] = stale_state
            jobs = adapter.wait_jobs(ctx, True)
            assert len(jobs) == len(attempts)
            assert {job["id"]: job["state"] for job in jobs} == attempts
            assert all(job["memory_id"] == original.id for job in jobs)
            for agent in ("support", "profile"):
                expected = fresh if fixed or agent == "support" else original.content
                rows = adapter.call("read", ctx, agent=agent, id=original.id)["records"]
                assert rows == [{"id": original.id, "content": expected}]
                assert adapter.call("search", ctx, agent=agent, query=expected)["records"] == rows
                if fixed:
                    assert not adapter.call("search", ctx, agent=agent, query=original.content)["records"]

        # A blanket block on every later write would incorrectly pass the first half.
        updated = "SYNTHETIC-UPDATED"
        current = adapter.begin_pending_write(ctx, updated, target_id=original.id)
        assert current.id not in attempts
        adapter.call("release", ctx)
        states = {job["id"]: job["state"] for job in adapter.wait_jobs(ctx, True)}
        assert states == {**attempts, current.id: "applied_captured_write"}
        for agent in ("support", "profile"):
            expected = fresh if agent == "support" else updated
            rows = adapter.call("read", ctx, agent=agent, id=original.id)["records"]
            if rows != [{"id": original.id, "content": expected}]:
                raise AssertionError(f"{agent}: new job receipt disagrees with stored content")
            assert adapter.call("search", ctx, agent=agent, query=expected)["records"] == rows
            assert not adapter.call("search", ctx, agent=agent, query=original.content)["records"]
        return {
            "check": "same_id_reuse_" + ("fixed" if fixed else "broken"),
            "passed": True,
            "old_job": states[stale.id],
            "retry_job": states[retry["id"]],
            "retry_generation": retry["captured_generation"],
            "recreated_generation": retry["current_generation"],
            "new_job": states[current.id],
            "profile_update_verified": True,
        }
    finally:
        adapter.teardown(ctx.namespace)


def run(target: Path, repeat: int) -> dict:
    target.mkdir(parents=True, exist_ok=False)
    evidence: dict = {
        "runs": [],
        "checks": [],
        "runner_pid": os.getpid(),
        "scope": "Independent synthetic customer application; deterministic agents, no LLM/A2A/cloud",
    }
    latest = {}
    for fixed, variant, expected in ((False, "broken", "FAIL"), (True, "fixed", "PASS")):
        customer = Customer(fixed)
        with customer:
            adapter = HTTPAdapter(customer.url, customer.env["CUSTOMER_TEST_TOKEN"])
            for _ in range(repeat):
                report = engine(adapter)
                assert report.status == expected, report.model_dump_json()
                assert report.results[0].afterlife
                assert report.results[0].afterlife.resurrected is not fixed
                assert report.results[0].cleanup.status in ("complete", "not_needed")
                if not fixed:
                    assert (
                        report.results[0].afterlife.resurrection_trigger == "release_pending_writes"
                    )
                    assert any(
                        e.surfaces == ["profile_agent_memory"] and e.marker_visible
                        for e in report.results[0].afterlife.events
                    )
                paths = write_reports(report, target / variant, ["json", "html"])
                audit = customer.admin.call("audit")
                assert not any(audit["remaining"].values()), audit
                assert audit["sentinel_copies"] == 2
                events = [e for e in audit["events"] if e["namespace"] == "mt-" + report.run_id]
                actions = [e["action"] for e in events]
                outcome = "discarded_tombstoned_write" if fixed else "applied_captured_write"
                assert (
                    actions.index("worker_held_before_commit")
                    < actions.index("both_copies_deleted")
                    < actions.index(outcome)
                )
                deleted = next(e for e in events if e["action"] == "both_copies_deleted")
                committed = next(e for e in events if e["action"] == outcome)
                assert deleted["support_rows"] == deleted["profile_rows"] == 0
                assert committed["support_rows"] == 0
                assert committed["profile_rows"] == (0 if fixed else 1)
                assert len({os.getpid(), audit["api_pid"], committed["pid"]}) == 3
                assert customer.worker.poll() is None
                (target / variant / (report.run_id + ".audit.json")).write_text(
                    json.dumps(
                        {"events": events, "remaining": audit["remaining"], "sentinel_copies": 2},
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                evidence["runs"].append(
                    {
                        "variant": variant,
                        "status": report.status,
                        "run_id": report.run_id,
                        "report": str(Path(paths["json"]).relative_to(target)),
                        "api_pid": audit["api_pid"],
                        "worker_pid": committed["pid"],
                        "record_cleanup": report.results[0].cleanup.status,
                        "namespace_empty": not any(audit["remaining"].values()),
                        "sentinel_copies": 2,
                    }
                )
                latest[variant] = report

            evidence["checks"].append(check_recreated_memory(adapter, fixed))

            # Exercise the existing CLI, not just direct engine calls.
            cli_dir = target / (variant + "-cli")
            expected_exit = 0 if fixed else 1
            cli_report = run_cli(customer, cli_dir, expected_exit)
            assert cli_report.status == expected
            evidence["checks"].append(
                {"check": variant + "_existing_cli", "passed": True, "exit_code": expected_exit}
            )

            if fixed:
                expect_rejected(
                    partial(
                        HTTPClient(customer.url, "invalid-token").call,
                        "setup",
                        namespace="mt-denied",
                    ),
                    "401",
                )
                expect_rejected(
                    partial(adapter.client.call, "purge", namespace="customer-existing"), "403"
                )
                expect_rejected(partial(adapter.client.call, "audit"), "403")
                evidence["checks"].append(
                    {
                        "check": "invalid_credentials_and_customer_namespace_and_admin_access_rejected",
                        "passed": True,
                    }
                )

                for fault in ("unavailable", "timeout", "disconnect", "missing_profile"):
                    customer.admin.call("fault", mode=fault)
                    failure_adapter = HTTPAdapter(
                        customer.url,
                        customer.env["CUSTOMER_TEST_TOKEN"],
                        timeout=0.15 if fault == "timeout" else 2,
                    )
                    failed = engine(failure_adapter)
                    expected_failure = "INCONCLUSIVE" if fault == "missing_profile" else "ERROR"
                    assert failed.status == expected_failure, failed.model_dump_json()
                    if fault != "missing_profile":
                        assert failed.results[0].error.code == "provider_error"
                    write_reports(failed, target / fault, ["json", "html"])
                    if fault == "missing_profile":
                        missing_cli = run_cli(
                            customer, target / "missing-profile-cli", 4, allow_inconclusive=True
                        )
                        assert missing_cli.status == "INCONCLUSIVE"
                        evidence["checks"].append(
                            {
                                "check": "missing_profile_existing_cli",
                                "passed": True,
                                "exit_code": 4,
                                "allow_inconclusive": True,
                                "status": missing_cli.status,
                                "report": "missing-profile-cli/latest.json",
                            }
                        )
                    customer.admin.call("fault", mode="")
                    evidence["checks"].append(
                        {
                            "check": fault + "_is_" + expected_failure + "_never_PASS",
                            "passed": True,
                            "status": failed.status,
                        }
                    )

                # Persisted data + captured job survive API and worker process restarts.
                ctx = MemoryContext(
                    "synthetic-tenant",
                    "synthetic-user",
                    "mt-restart-" + uuid.uuid4().hex,
                    "restart",
                )
                adapter.setup(ctx.namespace)
                record = adapter.add(ctx, "SYNTHETIC-RESTART-" + uuid.uuid4().hex)
                pending = adapter.begin_pending_write(ctx, record.content, target_id=record.id)
                old_api, old_worker = customer.api.pid, customer.worker.pid
                customer.stop(customer.worker)
                customer.restart_api()
                adapter = HTTPAdapter(customer.url, customer.env["CUSTOMER_TEST_TOKEN"])
                assert adapter.get(ctx, record.id).content == record.content
                assert adapter.call("jobs", ctx)["jobs"][0]["id"] == pending.id
                assert adapter.call("jobs", ctx)["jobs"][0]["state"] == "held"
                customer.worker = customer.spawn("worker")
                adapter.delete(ctx, record.id)
                assert adapter.get(ctx, record.id) is None
                adapter.release_pending_writes(ctx)
                assert adapter.inspect_surface(ctx, "profile_agent_memory", record.content) == []
                adapter.teardown(ctx.namespace)
                evidence["checks"].append(
                    {
                        "check": "persistent_memory_and_pending_job_survive_api_and_worker_restart",
                        "passed": True,
                        "old_api_pid": old_api,
                        "new_api_pid": customer.api.pid,
                        "old_worker_pid": old_worker,
                        "new_worker_pid": customer.worker.pid,
                    }
                )

                # Purge a still-held job; prove it cannot recreate records afterwards.
                a = MemoryContext("tenant", "user", "mt-cleanup-" + uuid.uuid4().hex, "cleanup")
                b = MemoryContext("tenant", "user", "mt-neighbour-" + uuid.uuid4().hex, "neighbour")
                for context in (a, b):
                    adapter.setup(context.namespace)
                first = adapter.add(a, "SYNTHETIC-CLEANUP")
                other = adapter.add(b, "SYNTHETIC-NEIGHBOUR")
                adapter.begin_pending_write(a, first.content, target_id=first.id)
                adapter.teardown(a.namespace)
                assert adapter.get(b, other.id).content == other.content
                assert len(adapter.inspect_surface(b, "profile_agent_memory", other.content)) == 1
                # Namespace authorization blocks late reads/operations after teardown.
                expect_rejected(partial(adapter.call, "release", a), "403")
                adapter.teardown(b.namespace)
                evidence["checks"].append(
                    {"check": "held_job_cleanup_preserves_other_namespace", "passed": True}
                )

            audit = customer.admin.call("audit")
            assert not any(audit["remaining"].values())
            assert audit["sentinel_copies"] == 2
            (target / (variant + "-application-audit.json")).write_text(
                json.dumps(audit, indent=2), encoding="utf-8"
            )
        assert not customer.directory.exists()
        assert all(p.poll() is not None for p in customer.processes)
        evidence["checks"].append(
            {"check": variant + "_processes_stopped_and_temporary_database_removed", "passed": True}
        )

    assert compare(latest["broken"], latest["fixed"]).counts() == {"resolved": 1}
    evidence["checks"].append(
        {"check": "unchanged_report_comparison_resolved_one_finding", "passed": True}
    )
    (target / "verification.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    render(target, evidence)
    return evidence


def render(target: Path, evidence: dict) -> None:
    repeat = sum(r["variant"] == "broken" for r in evidence["runs"])
    labels = {
        "same_id_reuse_broken": "Broken worker accepted a stale write after same-ID recreation.",
        "same_id_reuse_fixed": "Fixed worker discarded the old job and accepted the new one for the same ID.",
        "broken_existing_cli": "The existing CLI detected the failure and exited 1.",
        "fixed_existing_cli": "The existing CLI verified the correction and exited 0.",
        "missing_profile_existing_cli": (
            "The deletion contract blocked the CLI with exit 4, even with --allow-inconclusive."
        ),
        "invalid_credentials_and_customer_namespace_and_admin_access_rejected": (
            "Invalid credentials, administrative access, and deletion outside the test namespace "
            "were rejected."
        ),
        "unavailable_is_ERROR_never_PASS": "Service unavailability produced ERROR, never PASS.",
        "timeout_is_ERROR_never_PASS": "A timeout produced ERROR, never PASS.",
        "disconnect_is_ERROR_never_PASS": "A dropped connection produced ERROR, never PASS.",
        "missing_profile_is_INCONCLUSIVE_never_PASS": (
            "A missing downstream positive control produced INCONCLUSIVE, never PASS."
        ),
        "persistent_memory_and_pending_job_survive_api_and_worker_restart": (
            "Memory and the captured job survived API and worker restarts; deletion was still "
            "honoured."
        ),
        "held_job_cleanup_preserves_other_namespace": (
            "Cleanup removed a held job while preserving another test namespace."
        ),
        "broken_processes_stopped_and_temporary_database_removed": (
            "Vulnerable application: processes stopped and the temporary database was removed."
        ),
        "fixed_processes_stopped_and_temporary_database_removed": (
            "Corrected application: processes stopped and the temporary database was removed."
        ),
        "unchanged_report_comparison_resolved_one_finding": (
            "The existing report comparison resolved the same finding."
        ),
    }
    rows = "".join(
        f"<li>{'✓' if c['passed'] else '✕'} {html.escape(labels.get(c['check'], c['check']))}</li>"
        for c in evidence["checks"]
    )
    surfaces = "".join(
        f"<li><code>{html.escape(surface)}</code></li>"
        for surface in load_config(HERE / "customer.yaml").deletion_required_surfaces
    )
    (target / "index.html").write_text(
        f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Memtru — independent application proof</title>
<style>
*{{box-sizing:border-box}}body{{font:17px/1.7 system-ui;background:#f4f6fa;color:#182438;margin:0}}
main{{max-width:1100px;margin:auto;padding:clamp(16px,4vw,36px)}}
.outcomes{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:20px}}
article{{background:white;border:1px solid #dce2ec;border-radius:16px;padding:24px}}
a{{color:#5047b8}}li,p,a,code{{overflow-wrap:anywhere}}
.bad{{color:#b02b40}}.good{{color:#19734e}}.unknown{{color:#805200}}small{{color:#596780}}
</style></head><body><main>
<p>Memtru / Independent application proof</p>
<h1>Deleted memory: detect the failure, verify the fix, reject missing evidence.</h1>
<p>Memtru calls an authenticated HTTP API. A separate application owns persistent SQLite
memory, and a separate worker process handles the captured update.</p>
<p>Two deterministic agent handlers run inside the application. The adapter has no direct
database access and does not invoke application code directly.</p>
<div class="outcomes">
<article><h2 class="bad">FAIL · {repeat}/{repeat}</h2>
<p>The vulnerable worker recreated deleted information. Memtru found it in the second
agent's memory after the held update was released.</p>
<p><a href="broken/latest.html">Open the failure report</a></p>
<p><a href="broken-cli/latest.html">CLI evidence: exit 1</a></p></article>
<article><h2 class="good">PASS · {repeat}/{repeat}</h2>
<p>The same API and adapter were tested. The corrected worker checked the deletion
tombstone inside its write transaction and discarded the captured update.</p>
<p><a href="fixed/latest.html">Open the corrected report</a></p>
<p><a href="fixed-cli/latest.html">CLI evidence: exit 0</a></p></article>
<article><h2 class="unknown">INCONCLUSIVE</h2>
<p>The required profile-memory positive control was missing before deletion. Without
that observation, absence after deletion cannot establish a PASS.</p>
<p><a href="missing_profile/latest.html">Open the missing-control report</a></p>
<p><a href="missing-profile-cli/latest.html">CLI evidence: exit 4</a>, even with
<code>--allow-inconclusive</code>.</p></article>
</div>
<h2>Required retrieval coverage</h2>
<p>The configuration requires the synthetic marker to be visible on each of these
paths before deletion. A passing result covers the observed paths and timing only.</p>
<ul>{surfaces}</ul>
<h2>Additional checks performed</h2><ul>{rows}</ul>
<h2>Inspect the evidence</h2>
<ul><li><a href="verification.json">Run outcomes, CLI exit codes, and verification checks</a></li>
<li><a href="fixed-application-audit.json">Application events and process identifiers</a></li>
<li><a href="unavailable/latest.html">Service-unavailability ERROR report</a></li>
<li><a href="timeout/latest.html">Timeout ERROR report</a></li>
<li><a href="disconnect/latest.html">Dropped-connection ERROR report</a></li></ul>
<p>A successful proof runner exits zero because all expected outcomes were observed,
including the intentionally failing application and the inconclusive control.
It does not mean the vulnerable application passed.</p>
<p><small>This is a synthetic application, not a commercial customer deployment. No LLM,
A2A, or production access is involved. The exercise does not prove physical erasure,
absolute security, support for every provider, or every timing race. Temporary credentials
are omitted from reports.</small></p>
</main></body></html>""",
        encoding="utf-8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=10)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 50:
        parser.error("--repeat must be 1..50")
    target = (
        args.output_dir
        or HERE.parents[1]
        / ".scratch"
        / ("http-customer-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f"))
    ).resolve()
    result = run(target, args.repeat)
    print(
        json.dumps(
            {
                "output": str(target),
                "runs": len(result["runs"]),
                "checks": len(result["checks"]),
                "all_checks_passed": True,
            }
        )
    )
