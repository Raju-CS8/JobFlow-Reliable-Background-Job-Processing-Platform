"""Honest throughput benchmark for JobFlow.

What it measures (and what it does not)
---------------------------------------
* Real worker PROCESSES claim jobs from a real PostgreSQL queue.
* All jobs are inserted in one transaction AFTER the workers are up, so every worker starts
  from the same line and process start-up time is not counted.
* Throughput = jobs / (last completed_at - first started_at), both read from the database
  clock, not from this script's timer. Latency percentiles are per-job service time
  (completed_at - started_at).
* Every run verifies correctness: each job completed exactly once (one attempt row each).
* Results depend on YOUR machine (CPU cores, disk, PostgreSQL settings). Quote numbers only
  together with the environment block that is saved next to them.

Safety: it TRUNCATES the jobs tables, so it only runs on a database whose name ends with
_test or _bench.

Usage (from the repo root, with the database URL in the environment):
    $env:JOBFLOW_DATABASE_URL="postgresql://USER:PASSWORD@localhost:5432/jobflow_test"
    python benchmark.py
    python benchmark.py --jobs 300 --work-ms 50 --workers 1 2 4 8 --repeat 3
"""

import argparse
import json
import math
import os
import platform
import signal
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

ROOT = Path(__file__).resolve().parent


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def prepare_database(engine: Engine) -> None:
    from alembic.config import Config

    from alembic import command

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(config, "head")
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE job_attempts, jobs CASCADE"))


def enqueue(engine: Engine, count: int, work_seconds: float) -> None:
    """Insert `count` jobs atomically, using server-side defaults for everything else."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO jobs (id, job_type, payload) "
                "SELECT gen_random_uuid(), 'sleep', "
                "jsonb_build_object('seconds', CAST(:s AS float)) "
                "FROM generate_series(1, :n)"
            ),
            {"s": work_seconds, "n": count},
        )


def worker_sessions(engine: Engine) -> int:
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE application_name = 'jobflow' AND datname = current_database()"
            )
        ).scalar_one()


def wait_for(condition, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.1)
    raise TimeoutError(f"timed out waiting for {what}")


def start_workers(engine: Engine, count: int) -> list[subprocess.Popen]:
    wait_for(lambda: worker_sessions(engine) == 0, 30, "old worker connections to close")
    env = {
        **os.environ,
        "JOBFLOW_POLL_INTERVAL_SECONDS": "0.02",
        "JOBFLOW_LOG_LEVEL": "WARNING",
    }
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "jobflow.cli", "worker", "--worker-id", f"bench-{i}"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for i in range(count)
    ]
    wait_for(lambda: worker_sessions(engine) >= count, 90, f"{count} workers to start")
    for process in processes:
        if process.poll() is not None:
            raise RuntimeError("a worker process exited during start-up")
    return processes


def stop_workers(processes: list[subprocess.Popen]) -> None:
    for process in processes:
        if process.poll() is None:
            if sys.platform == "win32":
                process.terminate()
            else:
                process.send_signal(signal.SIGTERM)  # graceful: finish the current job
    for process in processes:
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run_case(engine: Engine, workers: int, jobs: int, work_ms: float) -> dict:
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE job_attempts, jobs CASCADE"))
    processes = start_workers(engine, workers)
    try:
        enqueue(engine, jobs, work_ms / 1000)
        budget = max(60.0, jobs * (work_ms / 1000) / workers * 4 + 30)

        def done() -> bool:
            with engine.connect() as connection:
                return (
                    connection.execute(
                        text("SELECT count(*) FROM jobs WHERE status = 'COMPLETED'")
                    ).scalar_one()
                    == jobs
                )

        wait_for(done, budget, f"{jobs} jobs to complete")
    finally:
        stop_workers(processes)

    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT extract(epoch FROM max(completed_at) - min(started_at)) AS window_s, "
                "percentile_cont(0.5) WITHIN GROUP "
                "  (ORDER BY extract(epoch FROM completed_at - started_at)) * 1000 AS p50_ms, "
                "percentile_cont(0.95) WITHIN GROUP "
                "  (ORDER BY extract(epoch FROM completed_at - started_at)) * 1000 AS p95_ms, "
                "count(*) FILTER (WHERE attempt_count <> 1 OR status <> 'COMPLETED') AS bad, "
                "count(DISTINCT claimed_by) AS workers_used "
                "FROM jobs"
            )
        ).mappings().one()
        attempts = connection.execute(text("SELECT count(*) FROM job_attempts")).scalar_one()
    return {
        "workers": workers,
        "jobs": jobs,
        "window_s": float(row["window_s"]),
        "jobs_per_s": jobs / float(row["window_s"]),
        "p50_ms": float(row["p50_ms"]),
        "p95_ms": float(row["p95_ms"]),
        "workers_used": int(row["workers_used"]),
        # correctness: every job ran exactly once => one attempt row per job, none abnormal
        "duplicate_or_abnormal": int(row["bad"]) + abs(attempts - jobs),
    }


def environment(engine: Engine) -> dict:
    with engine.connect() as connection:
        version = connection.execute(text("SHOW server_version")).scalar_one()
    return {
        "date_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "cpu_count": os.cpu_count(),
        "postgres": version,
        "database_on_same_machine": True,
        "worker_poll_interval_s": 0.02,
    }


def summarise(cases: list[dict], repeat: int) -> list[dict]:
    rows = []
    for workers in sorted({c["workers"] for c in cases}):
        runs = [c for c in cases if c["workers"] == workers]
        throughputs = [c["jobs_per_s"] for c in runs]
        rows.append(
            {
                "workers": workers,
                "jobs_per_s_median": statistics.median(throughputs),
                "jobs_per_s_min": min(throughputs),
                "jobs_per_s_max": max(throughputs),
                "p50_ms": statistics.median(c["p50_ms"] for c in runs),
                "p95_ms": statistics.median(c["p95_ms"] for c in runs),
                "duplicates": sum(c["duplicate_or_abnormal"] for c in runs),
                "runs": len(runs),
            }
        )
    base = next((r for r in rows if r["workers"] == 1), None)
    for r in rows:
        if base:
            r["speedup"] = r["jobs_per_s_median"] / base["jobs_per_s_median"]
            r["efficiency"] = r["speedup"] / r["workers"]
    return rows


def print_table(title: str, rows: list[dict]) -> None:
    print(f"\n{title}")
    print(
        "| workers | jobs/s (median) | min-max | speedup | efficiency "
        "| p50 ms | p95 ms | duplicates |"
    )
    print("|---|---|---|---|---|---|---|---|")
    for r in rows:
        speedup = f"{r['speedup']:.2f}x" if "speedup" in r else "-"
        efficiency = f"{r['efficiency'] * 100:.0f}%" if "efficiency" in r else "-"
        print(
            f"| {r['workers']} | {r['jobs_per_s_median']:.1f} | "
            f"{r['jobs_per_s_min']:.1f}-{r['jobs_per_s_max']:.1f} | {speedup} | {efficiency} | "
            f"{r['p50_ms']:.0f} | {r['p95_ms']:.0f} | {r['duplicates']} |"
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--jobs", type=int, default=300, help="jobs per run (scaling test)")
    parser.add_argument("--work-ms", type=float, default=50, help="simulated work per job")
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--repeat", type=int, default=3, help="runs per worker count")
    parser.add_argument("--overhead-jobs", type=int, default=2000, help="jobs with zero work")
    parser.add_argument("--overhead-workers", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--skip-overhead", action="store_true")
    parser.add_argument("--output", default=str(ROOT / "benchmarks" / "latest.json"))
    args = parser.parse_args()

    from jobflow.config import get_settings

    url = get_settings().database_url
    database = make_url(url).database or ""
    if not database.endswith(("_test", "_bench")):
        print(f"Refusing to run on database {database!r}: the name must end with _test or _bench.")
        return 2
    engine = create_engine(url, pool_size=2, connect_args={"application_name": "jobflow-bench"})
    prepare_database(engine)

    env = environment(engine)
    print("Environment:", json.dumps(env))
    print(f"Scaling test: {args.jobs} jobs x {args.work_ms:g} ms of work, "
          f"workers {args.workers}, {args.repeat} runs each")

    scaling_cases = []
    for workers in args.workers:
        for run in range(args.repeat):
            case = run_case(engine, workers, args.jobs, args.work_ms)
            scaling_cases.append(case)
            print(
                f"  workers={workers} run={run + 1}: {case['jobs_per_s']:.1f} jobs/s "
                f"(workers used: {case['workers_used']}, "
                f"duplicates: {case['duplicate_or_abnormal']})"
            )
    scaling = summarise(scaling_cases, args.repeat)
    print_table(f"Scaling ({args.jobs} jobs, {args.work_ms:g} ms work each, "
                f"median of {args.repeat} runs)", scaling)
    ideal = [(r["workers"], 1000 / args.work_ms * r["workers"]) for r in scaling]
    print("Ideal throughput with zero overhead (workers / work time):",
          ", ".join(f"{w} workers = {tp:.0f}/s" for w, tp in ideal))

    overhead = []
    if not args.skip_overhead:
        overhead_cases = [
            run_case(engine, workers, args.overhead_jobs, 0)
            for workers in args.overhead_workers
            for _ in range(args.repeat)
        ]
        overhead = summarise(overhead_cases, args.repeat)
        print_table(f"Queue overhead ({args.overhead_jobs} jobs with NO work: claim + save only)",
                    overhead)

    total_duplicates = sum(r["duplicates"] for r in scaling + overhead)
    print(f"\nCorrectness: {total_duplicates} duplicate/abnormal jobs across all runs "
          "(must be 0).")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {"environment": env, "settings": vars(args), "scaling": scaling,
             "overhead": overhead, "raw_runs": scaling_cases},
            indent=2,
        )
    )
    print(f"Saved: {output}")
    return 0 if total_duplicates == 0 else 1


if __name__ == "__main__":
    sys.exit(main())