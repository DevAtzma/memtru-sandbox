"""Start and stop the independent customer processes. Never reads their database."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from http_adapter import HTTPClient

HERE = Path(__file__).resolve().parent


class Customer:
    def __init__(self, fixed: bool) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="memtru-http-customer-")
        self.directory = Path(self.temp.name)
        self.env = os.environ.copy()
        self.env.update(
            CUSTOMER_TEST_TOKEN=secrets.token_urlsafe(32),
            CUSTOMER_ADMIN_TOKEN=secrets.token_urlsafe(32),
        )
        self.processes: list[subprocess.Popen] = []
        self.fixed = fixed
        self.url = ""

    def spawn(self, mode: str) -> subprocess.Popen:
        # The service is stdlib-only. Bypass Windows venv launchers so the PID
        # we own is the actual service, not a wrapper with a child interpreter.
        args = [
            getattr(sys, "_base_executable", sys.executable),
            str(HERE / "customer_service.py"),
            mode,
            "--db",
            str(self.directory / "customer.sqlite3"),
        ]
        if self.fixed:
            args.append("--fixed")
        if mode == "api":
            args.extend(["--ready", str(self.directory / "ready.json")])
        # Fixed executable/script; no shell, no credentials in arguments.
        process = subprocess.Popen(  # noqa: S603 - fixed interpreter/script, no shell
            args, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        self.processes.append(process)
        return process

    def start_api(self) -> None:
        ready = self.directory / "ready.json"
        ready.unlink(missing_ok=True)
        self.api = self.spawn("api")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.api.poll() is not None:
                raise RuntimeError("Customer API failed to start")
            if ready.exists():
                try:
                    self.url = json.loads(ready.read_text())["url"]
                    self.admin = HTTPClient(self.url, self.env["CUSTOMER_ADMIN_TOKEN"])
                    self.admin.call("audit")
                    return
                except (ValueError, OSError):
                    pass
            time.sleep(0.02)
        raise TimeoutError("Customer API readiness deadline exceeded")

    def __enter__(self) -> Customer:
        try:
            self.start_api()
            self.worker = self.spawn("worker")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    @staticmethod
    def stop(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.stderr:
            process.stderr.close()

    def restart_api(self) -> None:
        self.stop(self.api)
        self.start_api()

    def __exit__(self, *_: object) -> None:
        for process in reversed(self.processes):
            self.stop(process)
        self.temp.cleanup()
