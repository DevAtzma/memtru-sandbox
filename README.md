# Memtru memory deletion sandbox

Can a background worker restore a memory after two agents have deleted their copies? Run this sandbox and inspect the evidence. It uses synthetic data and a local HTTP service with an independent worker process. No Memtru account, customer data, API key, or paid service is required.

[View the sandbox reports](https://devatzma.github.io/memtru-sandbox/) · [Open in GitHub Codespaces](https://codespaces.new/DevAtzma/memtru-sandbox) · [Memtru demo and walkthrough](https://memtru.com/demo/integration)

Codespaces requires a GitHub account with available included usage. You can also clone or download the repository and use Python 3.11+ locally. Create and activate a virtual environment, then run:

```sh
python -m pip install memtru==0.1.9
python prove.py --repeat 1 --output-dir ./reports
```

Open `reports/index.html` locally, or download it with its reports folder from Codespaces. The CLI should detect the broken replay (FAIL), confirm the fixed behavior (PASS), and flag a missing positive control (INCONCLUSIVE). The sandbox validates its own fixture. Applying the check to another system requires a scoped adapter and an authorized test environment.

If you try it, share your result or first setup blocker in [the independent run request](https://github.com/DevAtzma/memtru-sandbox/issues/1). Please share your platform and observed result. Leave credentials and customer data out.

The sandbox files use the evaluation license in LICENSE.txt. The Memtru package has its own license.

### Manual adapter checks

`prove.py` registers and cleans up a synthetic test namespace automatically. When using the adapter directly with the sandbox, call `adapter.setup(namespace)` once before making requests, use that same fresh `mt-`-prefixed namespace in your test context, and call `adapter.teardown(namespace)` in a finally block. A 403 can mean that the test namespace is missing, invalid, or unregistered. Keep these direct checks on your local synthetic fixture.
