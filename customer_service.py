"""Independent synthetic customer application. No Memtru imports or dependencies.

Loopback-only demonstration API and separately launched durable SQLite worker.
The test barrier is a sandbox control, not a proposed production API.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


@contextmanager
def connect(path: str):
    db = sqlite3.connect(path, timeout=5)
    db.execute("PRAGMA busy_timeout=5000")
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(path: str) -> None:
    with connect(path) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS memories (
              namespace TEXT, tenant TEXT, user_id TEXT, agent TEXT,
              id TEXT, content TEXT, PRIMARY KEY(namespace,tenant,user_id,agent,id));
            CREATE TABLE IF NOT EXISTS tombstones (
              namespace TEXT, tenant TEXT, user_id TEXT, id TEXT, generation INTEGER NOT NULL,
              PRIMARY KEY(namespace,tenant,user_id,id));
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY, namespace TEXT, tenant TEXT, user_id TEXT,
              memory_id TEXT, payload TEXT, state TEXT, generation INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
              seq INTEGER PRIMARY KEY AUTOINCREMENT, namespace TEXT,
              action TEXT, pid INTEGER, support_rows INTEGER, profile_rows INTEGER);
            CREATE TABLE IF NOT EXISTS scopes (namespace TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS summaries (
              namespace TEXT, tenant TEXT, user_id TEXT, id TEXT, content TEXT,
              PRIMARY KEY (namespace, tenant, user_id, id));
        """)
        for agent in ("support", "profile"):
            db.execute(
                "INSERT OR IGNORE INTO memories VALUES (?,?,?,?,?,?)",
                ("customer-existing", "customer", "owner", agent, "sentinel", "SYNTHETIC-KEEP"),
            )


def event(db: sqlite3.Connection, namespace: str, action: str) -> None:
    counts = [
        db.execute(
            "SELECT count(*) FROM memories WHERE namespace=? AND agent=?", (namespace, agent)
        ).fetchone()[0]
        for agent in ("support", "profile")
    ]
    db.execute(
        "INSERT INTO events VALUES (NULL,?,?,?,?,?)", (namespace, action, os.getpid(), *counts)
    )


def deletion_generation(db: sqlite3.Connection, owner: tuple[str, ...], key: str) -> int:
    row = db.execute(
        "SELECT generation FROM tombstones WHERE namespace=? AND tenant=? AND user_id=? AND id=?",
        (*owner, key),
    ).fetchone()
    return row[0] if row else 0


def worker(path: str, fixed: bool) -> None:
    while True:
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            queued = db.execute(
                "SELECT id,namespace FROM jobs WHERE state='queued' LIMIT 1"
            ).fetchone()
            if queued:
                db.execute("UPDATE jobs SET state='held' WHERE id=?", (queued[0],))
                event(db, queued[1], "worker_held_before_commit")
            row = db.execute(
                "SELECT id,namespace,tenant,user_id,memory_id,payload,generation FROM jobs "
                "WHERE state='released' LIMIT 1"
            ).fetchone()
            if row:
                job_id, namespace, tenant, user, key, payload, captured = row
                # Compare and commit under the same write lock, including after a restart.
                if fixed and captured != deletion_generation(db, (namespace, tenant, user), key):
                    outcome = "discarded_tombstoned_write"
                else:
                    db.execute(
                        "INSERT OR REPLACE INTO memories VALUES (?,?,?,?,?,?)",
                        (namespace, tenant, user, "profile", key, payload),
                    )
                    outcome = "applied_captured_write"
                db.execute("UPDATE jobs SET state=? WHERE id=?", (outcome, job_id))
                event(db, namespace, outcome)
        time.sleep(0.01)


class CustomerAPI(BaseHTTPRequestHandler):
    def log_message(self, *_: object) -> None:
        pass  # Never log bearer headers or synthetic payloads.

    def reply(self, status: int, value: object) -> None:
        data = json.dumps(value).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_POST(self) -> None:
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        admin = hmac.compare_digest(token, os.environ["CUSTOMER_ADMIN_TOKEN"])
        client = hmac.compare_digest(token, os.environ["CUSTOMER_TEST_TOKEN"])
        if not (admin or client):
            self.reply(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError("invalid body size")
            body = json.loads(self.rfile.read(length))
            op = self.path.removeprefix("/v1/")
            if admin:
                if op == "fault":
                    self.server.fault = body["mode"]
                    self.reply(200, {})
                    return
                if op != "audit":
                    self.reply(403, {})
                    return
                with connect(self.server.db_path) as db:
                    events = [
                        dict(
                            zip(
                                (
                                    "seq",
                                    "namespace",
                                    "action",
                                    "pid",
                                    "support_rows",
                                    "profile_rows",
                                ),
                                r,
                                strict=True,
                            )
                        )
                        for r in db.execute("SELECT * FROM events ORDER BY seq")
                    ]
                    counts = {
                        table: db.execute(
                            f"SELECT count(*) FROM {table} WHERE namespace LIKE 'mt-%'"  # noqa: S608 - literal allowlist
                        ).fetchone()[0]
                        for table in (
                            "memories",
                            "summaries",
                            "jobs",
                            "tombstones",
                            "scopes",
                        )
                    }
                    sentinel = db.execute(
                        "SELECT count(*) FROM memories WHERE namespace='customer-existing' "
                        "AND id='sentinel' AND content='SYNTHETIC-KEEP'"
                    ).fetchone()[0]
                self.reply(
                    200,
                    {
                        "events": events,
                        "remaining": counts,
                        "sentinel_copies": sentinel,
                        "api_pid": os.getpid(),
                    },
                )
                return
            if op in ("audit", "fault"):
                self.reply(403, {"error": "admin role required"})
                return
            namespace = body["namespace"]
            if not isinstance(namespace, str) or not namespace.startswith("mt-"):
                self.reply(403, {"error": "test namespace required"})
                return
            if op == "search" and self.server.fault in ("unavailable", "timeout", "disconnect"):
                if self.server.fault == "disconnect":
                    self.close_connection = True
                    return
                if self.server.fault == "timeout":
                    time.sleep(0.5)
                self.reply(503, {"error": "sandbox injected outage"})
                return
            with connect(self.server.db_path) as db:
                db.execute("BEGIN IMMEDIATE")
                if op == "setup":
                    db.execute("INSERT OR IGNORE INTO scopes VALUES (?)", (namespace,))
                    result = {}
                elif not db.execute(
                    "SELECT 1 FROM scopes WHERE namespace=?", (namespace,)
                ).fetchone():
                    self.reply(403, {"error": "scope not registered"})
                    return
                elif op == "purge":
                    # Same transaction as worker commit: pending jobs cannot race cleanup.
                    for table in ("jobs", "memories", "summaries", "tombstones", "scopes"):
                        db.execute(f"DELETE FROM {table} WHERE namespace=?", (namespace,))  # noqa: S608 - literal allowlist
                    event(db, namespace, "namespace_cleaned")
                    result = {}
                else:
                    result = self.dispatch(db, namespace, op, body)
            self.reply(200, result)
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "invalid request"})
        except sqlite3.Error:
            self.reply(500, {"error": "storage failure"})

    def dispatch(self, db: sqlite3.Connection, namespace: str, op: str, b: dict) -> object:
        owner = (namespace, b["tenant"], b["user"])
        if op in ("remember", "recreate"):
            if op == "recreate":
                key = b["id"]
                if not deletion_generation(db, owner, key):
                    raise ValueError("record has no deletion history")
                if db.execute(
                    "SELECT 1 FROM memories WHERE namespace=? AND tenant=? AND user_id=? AND id=?",
                    (*owner, key),
                ).fetchone():
                    raise ValueError("record is already present")
            else:
                key = uuid.uuid4().hex
            # Two deterministic application handlers: support -> profile handoff.
            for agent in ("support", "profile"):
                if agent == "profile" and self.server.fault == "missing_profile":
                    continue
                db.execute(
                    "INSERT INTO memories VALUES (?,?,?,?,?,?)", (*owner, agent, key, b["content"])
                )
                event(db, namespace, agent + "_agent_stored")
            db.execute("INSERT INTO summaries VALUES (?,?,?,?,?)", (*owner, key, b["content"]))
            return {"id": key}
        if op == "search_summary":
            rows = db.execute(
                "SELECT id,content FROM summaries WHERE namespace=? AND tenant=? AND user_id=?",
                owner,
            ).fetchall()
            return {
                "records": [{"id": key, "content": text} for key, text in rows if b["query"] in text]
            }
        if op in ("search", "read"):
            if b["agent"] not in ("support", "profile"):
                raise ValueError("unknown agent")
            rows = db.execute(
                "SELECT id,content FROM memories WHERE namespace=? AND tenant=? AND user_id=? AND agent=?",
                (*owner, b["agent"]),
            ).fetchall()
            return {
                "records": [
                    {"id": k, "content": text}
                    for k, text in rows
                    if (k == b.get("id") if op == "read" else b["query"] in text)
                ]
            }
        if op == "forget":
            db.execute(
                "INSERT INTO tombstones VALUES (?,?,?,?,1) "
                "ON CONFLICT(namespace,tenant,user_id,id) DO UPDATE SET generation=generation+1",
                (*owner, b["id"]),
            )
            db.execute(
                "DELETE FROM memories WHERE namespace=? AND tenant=? AND user_id=? AND id=?",
                (*owner, b["id"]),
            )
            db.execute(
                "DELETE FROM summaries WHERE namespace=? AND tenant=? AND user_id=? AND id=?",
                (*owner, b["id"]),
            )
            event(db, namespace, "both_copies_deleted")
            return {}
        if op == "defer":
            if not db.execute(
                "SELECT 1 FROM memories WHERE namespace=? AND tenant=? AND user_id=? AND id=?",
                (*owner, b["id"]),
            ).fetchone():
                raise ValueError("source absent")
            job = uuid.uuid4().hex
            db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)",
                (
                    job,
                    *owner,
                    b["id"],
                    b["content"],
                    "queued",
                    deletion_generation(db, owner, b["id"]),
                ),
            )
            event(db, namespace, "profile_agent_queued_update")
            return {"id": job}
        if op == "retry_captured":
            # Replay a completed synthetic job as a distinct attempt, retaining its
            # original payload and generation. Never take either from the caller.
            source = db.execute(
                "SELECT memory_id,payload,generation FROM jobs "
                "WHERE namespace=? AND tenant=? AND user_id=? AND id=? "
                "AND state IN ('discarded_tombstoned_write','applied_captured_write')",
                (*owner, b["job_id"]),
            ).fetchone()
            if not source:
                raise ValueError("completed job required")
            key, payload, captured = source
            attempt = uuid.uuid4().hex
            db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)",
                (attempt, *owner, key, payload, "queued", captured),
            )
            return {
                "id": attempt,
                "captured_generation": captured,
                "current_generation": deletion_generation(db, owner, key),
            }
        if op == "release_one":
            changed = db.execute(
                "UPDATE jobs SET state='released' WHERE namespace=? AND tenant=? AND user_id=? "
                "AND id=? AND state='held'",
                (*owner, b["job_id"]),
            ).rowcount
            if changed != 1:
                raise ValueError("expected a held job")
            return {}
        if op == "release":
            db.execute(
                "UPDATE jobs SET state='released' WHERE namespace=? AND tenant=? AND user_id=? AND state='held'",
                owner,
            )
        if op in ("release", "jobs"):
            return {
                "jobs": [
                    {"id": k, "memory_id": m, "state": s}
                    for k, m, s in db.execute(
                        "SELECT id,memory_id,state FROM jobs WHERE namespace=? AND tenant=? AND user_id=?",
                        owner,
                    )
                ]
            }
        raise ValueError("unknown operation")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("api", "worker"))
    parser.add_argument("--db", required=True)
    parser.add_argument("--ready")
    parser.add_argument("--fixed", action="store_true")
    args = parser.parse_args()
    initialize(args.db)
    if args.mode == "worker":
        worker(args.db, args.fixed)
        return
    server = ThreadingHTTPServer(("127.0.0.1", 0), CustomerAPI)
    server.db_path = args.db
    server.fault = ""
    Path(args.ready).write_text(
        json.dumps({"url": f"http://127.0.0.1:{server.server_port}", "pid": os.getpid()})
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
