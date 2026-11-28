"""Self-checking demo: submit a mix of jobs to a running JobFlow and compare real vs expected.

Start the system first (two terminals):   jobflow api      jobflow worker
Then run:                                 python demo_batch.py
Override the address with JOBFLOW_API_URL if needed.
"""

import os
import sys
import time

import requests

API = os.environ.get("JOBFLOW_API_URL", "http://localhost:8000")
RUN = int(time.time())
TERMINAL = {"COMPLETED", "FAILED"}

GOOD_ORDERS = [
    {"order_id": "A-1", "amount": 1500.50, "currency": "INR", "status": "PAID"},
    {"order_id": "A-2", "amount": 20, "currency": "USD", "status": "PENDING"},
]
MIXED_ORDERS = [
    {"order_id": "B-1", "amount": 99.99, "currency": "EUR", "status": "PAID"},
    {"order_id": "B-2", "amount": -5, "currency": "EUR", "status": "PAID"},  # bad amount
    {"order_id": "B-1", "amount": 10, "currency": "EUR", "status": "PAID"},  # duplicate id
]

# name, request body, expected HTTP status, expected final status, expected attempts
SCENARIOS = [
    ("valid orders", {"job_type": "order_reconciliation", "priority": "HIGH",
                      "payload": {"orders": GOOD_ORDERS}}, 201, "COMPLETED", 1),
    ("orders with problems (job still completes, issues are listed)",
     {"job_type": "order_reconciliation", "payload": {"orders": MIXED_ORDERS}},
     201, "COMPLETED", 1),
    ("transient failures twice, then success (automatic retry)",
     {"job_type": "flaky", "payload": {"fail_times": 2}, "max_attempts": 3},
     201, "COMPLETED", 3),
    ("always failing, attempts exhausted",
     {"job_type": "flaky", "payload": {"fail_times": 9}, "max_attempts": 2},
     201, "FAILED", 2),
    ("unknown job type (rejected at submit)",
     {"job_type": "does_not_exist", "payload": {}}, 422, None, None),
    ("malformed payload (rejected at submit)",
     {"job_type": "order_reconciliation", "payload": {"orders": "nope"}}, 422, None, None),
]


def main() -> int:
    submitted = []
    for index, (name, body, want_http, want_status, want_attempts) in enumerate(SCENARIOS):
        headers = {"Idempotency-Key": f"demo-{RUN}-{index}"}
        response = requests.post(f"{API}/jobs", json=body, headers=headers, timeout=10)
        submitted.append((name, response, want_http, want_status, want_attempts, headers, body))

    # Idempotency: sending scenario 0 again must return the same job, not create a new one.
    first = submitted[0]
    again = requests.post(f"{API}/jobs", json=first[6], headers=first[5], timeout=10)
    same_job = again.status_code == 200 and again.json()["id"] == first[1].json()["id"]

    failures = 0
    print(f"{'scenario':<62} {'expected':<18} actual")
    for name, response, want_http, want_status, want_attempts, _, _ in submitted:
        if response.status_code != want_http:
            actual, ok = f"HTTP {response.status_code}", False
        elif want_status is None:
            actual, ok = f"HTTP {response.status_code}", True
        else:
            job_id = response.json()["id"]
            deadline = time.time() + 60
            job = requests.get(f"{API}/jobs/{job_id}", timeout=10).json()
            while job["status"] not in TERMINAL and time.time() < deadline:
                time.sleep(0.5)
                job = requests.get(f"{API}/jobs/{job_id}", timeout=10).json()
            actual = f"{job['status']}, {job['attempt_count']} attempt(s)"
            ok = job["status"] == want_status and job["attempt_count"] == want_attempts
        expected = f"HTTP {want_http}" if want_status is None else f"{want_status}, {want_attempts}"
        print(f"{'PASS' if ok else 'FAIL'}  {name:<57} {expected:<18} {actual}")
        failures += 0 if ok else 1

    print(f"{'PASS' if same_job else 'FAIL'}  idempotent resubmit returns the same job (HTTP 200)")
    failures += 0 if same_job else 1
    print("\nAll checks passed." if failures == 0 else f"\n{failures} check(s) FAILED.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())