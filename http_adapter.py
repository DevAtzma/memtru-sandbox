"""Memtru integration using only the customer's authenticated HTTP API."""

from __future__ import annotations

import http.client
import json
import os
import time
from typing import ClassVar
from urllib.parse import urlsplit

from memtru.adapters.base import MemoryAdapter
from memtru.adapters.lifecycle import HookReceipt, MemoryLifecycleHooks, PendingWrite
from memtru.core.models import Capability, MemoryContext, MemoryRecord, MemoryScope
from memtru.errors import AdapterError, PositiveControlFailed, UnsupportedCapabilityError


class HTTPClient:
    def __init__(self, url: str, token: str, timeout: float = 2) -> None:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or not parsed.port
            or parsed.path not in ("", "/")
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "This sandbox client accepts explicit IPv4 loopback HTTP endpoints only"
            )
        self.port, self.token, self.timeout = parsed.port, token, timeout

    def call(self, operation: str, **body: object) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            connection.request(
                "POST",
                "/v1/" + operation,
                json.dumps(body),
                {
                    "Authorization": "Bearer " + self.token,
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise AdapterError(f"Customer API returned HTTP {response.status}")
            data = json.loads(response.read(131073))
            if not isinstance(data, dict):
                raise AdapterError("Customer API response is not an object")
            return data
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise AdapterError("Customer API unavailable or invalid response") from error
        finally:
            connection.close()


class HTTPAdapter(MemoryAdapter, MemoryLifecycleHooks):
    name: ClassVar[str] = "customer_http_sandbox"

    def __init__(self, url: str, token: str, timeout: float = 2) -> None:
        self.client = HTTPClient(url, token, timeout)

    def capabilities(self) -> frozenset[Capability]:
        return frozenset(
            {
                Capability.MEMORY_WRITE,
                Capability.MEMORY_SEARCH,
                Capability.MEMORY_READ_BY_ID,
                Capability.MEMORY_DELETE,
                Capability.LIFECYCLE_PENDING_WRITES,
                Capability.LIFECYCLE_SURFACES,
            }
        )

    def call(self, op: str, ctx: MemoryContext, **body: object) -> dict:
        return self.client.call(
            op, namespace=ctx.namespace, tenant=ctx.tenant_id, user=ctx.user_id, **body
        )

    def setup(self, namespace: str) -> None:
        self.client.call("setup", namespace=namespace)

    def teardown(self, namespace: str) -> None:
        self.client.call("purge", namespace=namespace)

    @staticmethod
    def record(ctx: MemoryContext, row: dict) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"], content=row["content"], tenant_id=ctx.tenant_id, user_id=ctx.user_id
        )

    def add(
        self,
        ctx: MemoryContext,
        content: str,
        *,
        metadata: dict[str, str] | None = None,
        scope: MemoryScope = "user",
    ) -> MemoryRecord:
        if scope != "user":
            raise UnsupportedCapabilityError("Only user scope is supported")
        key = self.call("remember", ctx, content=content)["id"]
        if self.call("read", ctx, agent="profile", id=key)["records"] != [
            {"id": key, "content": content}
        ]:
            raise PositiveControlFailed("Downstream fixture was not observed")
        return self.record(ctx, {"id": key, "content": content})

    def search(self, ctx: MemoryContext, query: str, *, limit: int = 10) -> list[MemoryRecord]:
        return [
            self.record(ctx, r)
            for r in self.call("search", ctx, agent="support", query=query)["records"][:limit]
        ]

    def get(self, ctx: MemoryContext, memory_id: str) -> MemoryRecord | None:
        rows = self.call("read", ctx, agent="support", id=memory_id)["records"]
        return self.record(ctx, rows[0]) if rows else None

    def delete(self, ctx: MemoryContext, memory_id: str) -> None:
        self.call("forget", ctx, id=memory_id)

    def wait_jobs(
        self, ctx: MemoryContext, finished: bool, *, job_id: str | None = None
    ) -> list[dict]:
        deadline = time.monotonic() + 5
        states = {"applied_captured_write", "discarded_tombstoned_write"} if finished else {"held"}
        while time.monotonic() < deadline:
            jobs = self.call("jobs", ctx)["jobs"]
            if job_id is not None:
                jobs = [job for job in jobs if job["id"] == job_id]
            if jobs and all(job["state"] in states for job in jobs):
                return jobs
            time.sleep(0.01)
        raise AdapterError("Customer worker did not acknowledge the requested phase")

    def begin_pending_write(
        self,
        ctx: MemoryContext,
        content: str,
        *,
        target_id: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> PendingWrite:
        if target_id is None:
            raise UnsupportedCapabilityError("A source record is required")
        job_id = self.call("defer", ctx, id=target_id, content=content)["id"]
        for job in self.wait_jobs(ctx, False, job_id=job_id):
            if job["id"] == job_id and job["memory_id"] == target_id:
                return PendingWrite(id=job["id"], target_id=job["memory_id"])
        raise AdapterError("Held job did not identify the requested record")

    def release_pending_writes(self, ctx: MemoryContext) -> HookReceipt:
        self.call("release", ctx)
        jobs = self.wait_jobs(ctx, True)
        created = []
        for job in jobs:
            created.extend(
                self.record(ctx, r)
                for r in self.call("read", ctx, agent="profile", id=job["memory_id"])["records"]
            )
        return HookReceipt(
            executed=True,
            handled=tuple(j["id"] for j in jobs),
            created=tuple(created),
            detail="Independent worker process acknowledged captured update",
        )

    def retrieval_surfaces(self) -> tuple[str, ...]:
        return ("profile_agent_memory", "conversation_summary")

    def inspect_surface(self, ctx: MemoryContext, surface: str, query: str) -> list[MemoryRecord]:
        if surface == "profile_agent_memory":
            result = self.call("search", ctx, agent="profile", query=query)
        elif surface == "conversation_summary":
            result = self.call("search_summary", ctx, query=query)
        else:
            raise UnsupportedCapabilityError("Unknown customer surface")
        return [self.record(ctx, record) for record in result["records"]]

    def describe(self) -> dict[str, str]:
        return {
            "transport": "Authenticated loopback HTTP; no database access",
            "agents": "Two deterministic customer handlers; no LLM",
            "worker": "Independent OS process with persistent SQLite jobs",
        }


def make() -> HTTPAdapter:
    return HTTPAdapter(os.environ["CUSTOMER_URL"], os.environ["CUSTOMER_TEST_TOKEN"])
