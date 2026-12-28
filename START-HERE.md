# Test your first real application boundary

This is a standalone synthetic application, with two deterministic agent handlers,
a persistent SQLite database and a separate worker process. It is not a commercial
customer system, an LLM evaluation or an automatic integration with your agents.

Requires Python 3.11+ and `memtru==0.1.9` from PyPI. No repository access, account,
cloud resources, model keys or extra dependencies are required.

1. Create and activate a virtual environment, then `pip install memtru==0.1.9`.
2. In this directory run `python prove.py --repeat 1 --output-dir ./reports`.
3. Open `reports/index.html`. The broken worker must FAIL and the fixed worker
   must PASS; the comparison resolves the same finding. A successful proof runner
   exits zero because it observed both expected outcomes. It does not mean the
   broken target passed. Reuse requires a new output directory.

In the same-ID check, a synthetic preference is deleted and recreated with a
new value under the same ID. The proof releases the old job and then retries it with its original
generation and payload. After each attempt, it checks the exact receipt and both
agents' read and search paths before releasing a new job. The new job must update the profile
to a third value while support retains the recreated value. The runner
tests each worker in a disposable database. It covers one local replay of a delayed write across deletion,
not distributed retries or physical erasure.

Read the full integration path and mapping checklist:
https://memtru.com/docs/first-real-agent

Review the Python source before running it. The fixture starts loopback-only API
and worker processes, creates ephemeral test/admin credentials in the environment,
and removes only its temporary database after stopping its own processes. Reports
contain synthetic observations. Do not serve this directory publicly or point
this sandbox-only adapter at production. Cleanup after an unclean interruption
requires inspecting the exact owned temporary processes/directory.

To test your own application, implement the adapter contract against its actual
write/search/delete and controlled delayed-write paths. Keep identity checks in
your application's authorization layer, observe all agreed copies without creating
new ones, and never advertise unsupported lifecycle capabilities.
