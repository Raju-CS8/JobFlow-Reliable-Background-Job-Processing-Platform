**# JobFlow: reliable background job processing on PostgreSQL

JobFlow is a job queue. Clients submit jobs over a REST API, the jobs are stored in PostgreSQL,
and independent worker processes claim and run them. It is built to stay correct when workers
crash, run concurrently, or fail halfway.

**Stack:** Python 3.10+, FastAPI, PostgreSQL, SQLAlchemy 2, Alembic, pytest, GitHub Actions
(React + Vite dashboard in `frontend/`).

## How it works

```
 client ──POST /jobs──▶  API  ──INSERT──▶  PostgreSQL  ◀──claim / heartbeat / finish──  workers
                                           jobs, job_attempts                          (N processes)
```

1. **Submit.** `POST /jobs` validates the request, stores a `PENDING` job and returns at once.
2. **Claim.** A worker runs one SQL statement: select the best runnable job
   (`FOR UPDATE SKIP LOCKED`), mark it `RUNNING`, increment the attempt counter, set a lease and
   write the attempt-history row, all in one transaction. Workers never block each other and
   never claim the same job.
3. **Run.** While the processor works, a heartbeat thread renews the lease.
4. **Finish.** The worker saves the outcome with a compare-and-set update that only succeeds if
   it still owns the attempt.
5. **Recover.** If a worker dies, its lease expires and a reaper puts the job back (or fails it
   when attempts are used up).

```
PENDING ──claim──▶ RUNNING ──▶ COMPLETED
                     │  ▲
                     │  └── claim after back-off ── RETRYING
                     ├──▶ RETRYING  (transient failure with attempts left, or lease expired)
                     └──▶ FAILED    (permanent failure, or attempts exhausted)
```

## Guarantees (and non-guarantees)

| Guarantee | How |
|---|---|
| A job is never claimed by two workers at once | `FOR UPDATE SKIP LOCKED` inside one atomic claim statement |
| A crashed worker's job is recovered | Heartbeat-renewed leases plus a reaper (`kill -9` is tested) |
| A stale worker cannot overwrite a newer attempt | Fencing: updates require matching `claimed_by` and `attempt_count` |
| Retries do not stampede a failing dependency | Exponential back-off with jitter, capped |
| Retried HTTP submissions do not create duplicates | `Idempotency-Key` header, `INSERT ... ON CONFLICT DO NOTHING` |
| Illegal states are impossible | State machine in code plus database `CHECK` constraints |
| Every attempt is auditable | `job_attempts` table (worker, error, timestamps, final status) |

**Delivery is at-least-once, not exactly-once.** If a worker finishes the work but dies before
saving the result, the job runs again. Processors must therefore be idempotent (see
`processors/base.py`).

## Quick start

```bash
pip install -e ".[dev]"
cp .env.example .env          # Windows: copy .env.example .env  (then set JOBFLOW_DATABASE_URL)
alembic upgrade head          # or: jobflow migrate

jobflow api                   # terminal 1  (http://localhost:8000/docs)
jobflow worker                # terminal 2  (start several for parallelism)
cd frontend && npm install && npm run dev      # optional dashboard
```

Try it: `python demo_batch.py` submits a mix of jobs and checks the real results.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/jobs` | Submit a job. Optional `Idempotency-Key` header. 201 new, 200 duplicate, 409 key reused with a different body, 422 invalid, 413 too large |
| GET | `/jobs` | List jobs (`limit`, `offset`, `status`) |
| GET | `/jobs/{id}` | Job details with the full attempt history |
| GET | `/stats` | Counts per status |
| GET | `/job-types` | Supported job types |
| GET | `/health`, `/ready` | Liveness and readiness (database) probes |

## Job types

| Type | Purpose |
|---|---|
| `order_reconciliation` | Validates a batch of orders and returns counts, per-currency totals (never summed across currencies, exact decimal arithmetic) and a list of issues. Invalid orders are reported; the job still completes. |
| `sleep`, `flaky` | Diagnostic types used by tests and benchmarks (simulated work; transient failures for the first N attempts). |

Add a type by implementing `JobProcessor` and registering it in `processors/registry.py`.

## Configuration

Environment variables (or `.env`); see `.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `JOBFLOW_DATABASE_URL` | required | PostgreSQL URL |
| `JOBFLOW_LEASE_SECONDS` | 60 | How long a worker may be silent before its job is recovered |
| `JOBFLOW_JOB_TIMEOUT_SECONDS` | 900 | After this long a running job stops renewing its lease, so a hung job gets recovered |
| `JOBFLOW_POLL_INTERVAL_SECONDS` | 1.0 | Idle worker poll interval |
| `JOBFLOW_RETRY_BASE_SECONDS` / `_MAX_SECONDS` | 1 / 300 | Back-off bounds |
| `JOBFLOW_CORS_ORIGINS` | `["http://localhost:5173"]` | Allowed browser origins |

## Testing

```bash
psql -U postgres -c "CREATE DATABASE jobflow_test;"
export JOBFLOW_TEST_DATABASE_URL=postgresql://USER:PASSWORD@localhost:5432/jobflow_test
# PowerShell: $env:JOBFLOW_TEST_DATABASE_URL="postgresql://USER:PASSWORD@localhost:5432/jobflow_test"
pytest
```

The suite runs against real PostgreSQL and refuses to run on any database whose name does not
end in `_test`. It includes real worker processes racing on one queue and a worker killed with
`SIGKILL` whose job another worker recovers (those two tests skip on Windows). CI runs
everything on Python 3.10 and 3.12.

## Benchmark

```bash
export JOBFLOW_DATABASE_URL=postgresql://USER:PASSWORD@localhost:5432/jobflow_test
python benchmark.py --jobs 120 --work-ms 200 --workers 1 2 4 --repeat 5 --skip-overhead
```

It starts real worker processes, loads all jobs at once, and measures throughput from the
database's own timestamps. It verifies that no job ran twice and saves the results with the
machine details to `benchmarks/latest.json`.

**Measured results** (4-core Windows 10 laptop, PostgreSQL 18.1 on the same machine,
Python 3.10; 120 jobs with 200 ms of simulated work each; median of 5 runs):

| Workers | Jobs/sec | Speedup | Efficiency |
|---|---|---|---|
| 1 | 4.5 | 1.00x | 100% |
| 2 | 8.8 | 1.97x | 98% |
| 4 | 17.4 | 3.88x | 97% |

Run-to-run spread was under 2%, and there were 0 duplicate executions. The work is simulated
with sleeps, so this measures how well the queue scales, not a real workload. Each job also
costs about 17 ms of database work (claim and save). Numbers depend on the machine; rerun the
command to get yours.

## Design decisions

* **Why PostgreSQL as the queue?** Jobs are already data: transactions, constraints, indexes and
  `SKIP LOCKED` give correct claiming without another moving part. The trade-off is throughput:
  this suits thousands of jobs per second at most, not a Kafka-scale firehose.
* **Why not Celery/Redis?** They need a broker, and their reliability depends on settings such as
  acknowledgement mode and visibility timeouts. Here the guarantees live in one database.
* **Why sync workers?** Jobs are I/O or CPU bound and isolated per process; threads are used only
  for the lease heartbeat.

## Known limitations

* A hung processor blocks its own worker (the job is recovered, but that worker stays stuck).
* Strict priority can starve LOW jobs under constant HIGH load (no aging yet).
* No job cancellation, dead-letter queue or authentication yet.
* Workers poll (`LISTEN/NOTIFY` would cut idle load); list pagination uses OFFSET.

## Layout

```
jobflow/domain/       job entity, state machine, retry policy
jobflow/repository/   PostgreSQL queue: claim, fencing, reaper, idempotent insert
jobflow/worker/       worker loop, executor, lease heartbeat
jobflow/processors/   job types and registry
jobflow/api/          FastAPI routes and schemas
alembic/              migrations      tests/   test suite      benchmark.py   benchmark
```**
