"""Synthetic loopback test. Run python -m unittest -v test_two_deletions."""
import unittest
import uuid
from unittest.mock import patch

from harness import Customer
from http_adapter import HTTPAdapter
from memtru.core.models import MemoryContext


def check_two_deletions(adapter: HTTPAdapter, order: str) -> dict:
    """Observe each worker completion before a later job can obscure its effect."""
    if not __debug__ or order not in ("AB", "BA"):
        raise ValueError("Use assertions and a supported release order")
    ctx = MemoryContext("tenant", "user", "mt-two-" + uuid.uuid4().hex, "two")
    adapter.setup(ctx.namespace)
    try:
        contents = {key: "SYNTHETIC-" + key for key in "ABC"}
        key = adapter.add(ctx, contents["A"]).id
        held = {}
        for label, successor in (("A", "B"), ("B", "C")):
            held[label] = adapter.begin_pending_write(ctx, contents[label], target_id=key).id
            adapter.delete(ctx, key)
            for agent in ("support", "profile"):
                assert not adapter.call("read", ctx, agent=agent, id=key)["records"]
            record = adapter.call("recreate", ctx, id=key, content=contents[successor])
            assert record["id"] == key
        assert held["A"] != held["B"]

        def observe(profile: str, phase: str) -> None:
            for agent in ("support", "profile"):
                value = contents["C"] if agent == "support" else profile
                expected = [{"id": key, "content": value}]
                if adapter.call("read", ctx, agent=agent, id=key)["records"] != expected:
                    raise AssertionError(f"{agent} read mismatch {phase}")
                if adapter.call("search", ctx, agent=agent, query=value)["records"] != expected:
                    raise AssertionError(f"{agent} search mismatch {phase}")
                for old in ("A", "B"):
                    if adapter.call("search", ctx, agent=agent, query=contents[old])["records"]:
                        raise AssertionError(f"{agent} returned old content {phase}")

        observe(contents["C"], "before release")
        decisions = {}
        for label in order:
            job = held[label]
            adapter.call("release_one", ctx, job_id=job)
            receipt = adapter.wait_jobs(ctx, True, job_id=job)
            assert receipt == [{"id": job, "memory_id": key, "state": "discarded_tombstoned_write"}]
            observe(contents["C"], "after " + label)
            decisions[label] = receipt[0]["state"]
        updated = "SYNTHETIC-FRESH"
        new = adapter.begin_pending_write(ctx, updated, target_id=key)
        assert new.id not in held.values()
        adapter.call("release_one", ctx, job_id=new.id)
        assert adapter.wait_jobs(ctx, True, job_id=new.id) == [
            {"id": new.id, "memory_id": key, "state": "applied_captured_write"}
        ]
        observe(updated, "after fresh update")
        return {
            "check": "two_deletions_" + order,
            "passed": True,
            "decisions": decisions,
            "fresh_update_verified": True,
        }
    finally:
        adapter.teardown(ctx.namespace)


def stale_search(case, order):
    with Customer(True) as customer:
        adapter = HTTPAdapter(customer.url, customer.env["CUSTOMER_TEST_TOKEN"])
        call = adapter.call
        releases = []
        reads = []

        def observe(op, ctx, **kwargs):
            if op == "release_one":
                releases.append(kwargs["job_id"])
            result = call(op, ctx, **kwargs)
            if len(releases) == 1 and op == 'read' and kwargs['agent'] == 'profile':
                reads.append(result['records'])
            # Only the first receipt has stale search visibility. Reads stay correct.
            if (
                len(releases) == 1
                and op == "search"
                and kwargs["agent"] == "profile"
                and kwargs["query"] == "SYNTHETIC-A"
            ):
                return {"records": [{"id": reads[0][0]["id"], "content": "SYNTHETIC-A"}]}
            return result

        with patch.object(adapter, "call", observe), case.assertRaisesRegex(
            AssertionError, "profile returned old content after " + order[0]
        ):
            check_two_deletions(adapter, order)
        case.assertEqual(len(releases), 1)
        case.assertEqual(len(reads), 1)
        case.assertEqual(reads[0][0]["content"], "SYNTHETIC-C")
        case.assertFalse(any(customer.admin.call("audit")["remaining"].values()))


class TwoDeletionTest(unittest.TestCase):
    def test_correct_worker(self):
        for order in ("AB", "BA"):
            with self.subTest(order=order), Customer(True) as customer:
                adapter = HTTPAdapter(customer.url, customer.env["CUSTOMER_TEST_TOKEN"])
                result = check_two_deletions(adapter, order)
                self.assertTrue(result["fresh_update_verified"])
                self.assertFalse(any(customer.admin.call("audit")["remaining"].values()))

    def test_stale_profile_search_between_receipts(self):
        for order in ("AB", "BA"):
            with self.subTest(order=order):
                stale_search(self, order)
