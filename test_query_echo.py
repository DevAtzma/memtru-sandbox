"""Offline query-echo control. Run python -m unittest -v test_query_echo."""
import unittest
import uuid

from harness import Customer
from http_adapter import HTTPAdapter
from memtru.core.models import MemoryContext


def classify(before, after, current, old_row, current_row):
    """One synthetic record per query, with a separate positive control."""
    if before != [old_row] or current != [current_row]:
        return "INCONCLUSIVE"
    if after == []:
        return "ABSENT_AT_PROBE"
    if after == [old_row]:
        return "STALE_CONTENT_OBSERVED"
    return "INCONCLUSIVE"


class QueryEchoTest(unittest.TestCase):
    def test_withheld_suffix(self):
        query = "SYNTHETIC-A"
        stored = query + "-" + uuid.uuid4().hex
        ctx = MemoryContext("tenant", "user", "mt-echo-" + uuid.uuid4().hex, "echo")
        with Customer(True) as customer:
            adapter = HTTPAdapter(customer.url, customer.env["CUSTOMER_TEST_TOKEN"])
            adapter.setup(ctx.namespace)
            try:
                def search(prefix):
                    return adapter.call("search", ctx, agent="profile", query=prefix)["records"]

                key = adapter.add(ctx, stored).id
                old = {"id": key, "content": stored}
                before = search(query)
                adapter.delete(ctx, key)
                self.assertEqual(adapter.call("read", ctx, agent="profile", id=key)["records"], [])
                fresh = "SYNTHETIC-C-" + uuid.uuid4().hex
                new = {"id": adapter.add(ctx, fresh).id, "content": fresh}
                after = search(query)
                current = search("SYNTHETIC-C")
                self.assertEqual(classify(before, after, current, old, new), "ABSENT_AT_PROBE")

                # Injected controls only. Keep these out of latency measurements.
                echo = [{"id": key, "content": query}]
                self.assertIn(query, echo[0]["content"])  # the naive check flags this
                for rows in (echo, [{"id": "other", "content": stored}], None):
                    self.assertEqual(classify(before, rows, current, old, new), "INCONCLUSIVE")
                self.assertEqual(classify([], [], current, old, new), "INCONCLUSIVE")
                self.assertEqual(classify(before, [], [], old, new), "INCONCLUSIVE")
                self.assertEqual(classify(before, [old], current, old, new), "STALE_CONTENT_OBSERVED")
            finally:
                adapter.teardown(ctx.namespace)
            self.assertFalse(any(customer.admin.call("audit")["remaining"].values()))
