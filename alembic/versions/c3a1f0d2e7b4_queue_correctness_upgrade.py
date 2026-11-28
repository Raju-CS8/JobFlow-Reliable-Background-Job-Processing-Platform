"""Queue correctness upgrade: leases, fencing, idempotency, integer priority, timestamptz.

Revision ID: c3a1f0d2e7b4
Revises: bf16d475fd67
Create Date: 2026-11-27

Converts the original schema in place, preserving data:
* priority: 'HIGH'/'NORMAL'/'LOW' text  -> smallint 2/1/0 (sorts correctly, indexable)
* JSON -> JSONB; timestamp -> timestamptz (values were UTC)
* next_attempt_at -> available_at (NOT NULL, default now()); one simple claim predicate
* new: lease_expires_at, idempotency_key (unique)
* attempt_count now means "attempts started" (recomputed from job_attempts)
* RUNNING rows from the old schema get an already-expired lease so the reaper recovers them
* job_attempts: unique (job_id, attempt_number), new status ABANDONED
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3a1f0d2e7b4"
down_revision: str | None = "bf16d475fd67"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JOB_TIMESTAMPS = ("created_at", "updated_at", "started_at", "completed_at")


def upgrade() -> None:
    # ---- jobs: drop objects that depend on columns we are converting -----------------
    op.drop_index("ix_jobs_status_priority_created_at", table_name="jobs")
    op.drop_index("ix_jobs_status_next_attempt_at", table_name="jobs")
    op.drop_constraint("ck_jobs_priority", "jobs", type_="check")

    # ---- jobs: type conversions ------------------------------------------------------
    op.execute(
        "ALTER TABLE jobs ALTER COLUMN priority TYPE smallint USING "
        "(CASE priority WHEN 'HIGH' THEN 2 WHEN 'NORMAL' THEN 1 ELSE 0 END)"
    )
    op.execute("ALTER TABLE jobs ALTER COLUMN payload TYPE jsonb USING payload::jsonb")
    op.execute("ALTER TABLE jobs ALTER COLUMN result TYPE jsonb USING result::jsonb")
    for column in (*_JOB_TIMESTAMPS, "next_attempt_at"):
        op.execute(
            f"ALTER TABLE jobs ALTER COLUMN {column} TYPE timestamptz "
            f"USING {column} AT TIME ZONE 'UTC'"
        )

    # ---- jobs: next_attempt_at -> available_at ----------------------------------------
    op.alter_column("jobs", "next_attempt_at", new_column_name="available_at")
    op.execute("UPDATE jobs SET available_at = COALESCE(available_at, created_at)")
    op.alter_column("jobs", "available_at", nullable=False, server_default=sa.text("now()"))

    # ---- jobs: new columns ------------------------------------------------------------
    op.add_column("jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    op.add_column("jobs", sa.Column("idempotency_key", sa.String(255)))

    # ---- jobs: server-side defaults (single source of truth in the database) -----------
    op.alter_column("jobs", "status", server_default=sa.text("'PENDING'"))
    op.alter_column("jobs", "priority", server_default=sa.text("1"))
    op.alter_column("jobs", "payload", server_default=sa.text("'{}'::jsonb"))
    op.alter_column("jobs", "attempt_count", server_default=sa.text("0"))
    op.alter_column("jobs", "max_attempts", server_default=sa.text("3"))
    op.alter_column("jobs", "created_at", server_default=sa.text("now()"))
    op.alter_column("jobs", "updated_at", server_default=sa.text("now()"))

    # ---- data repair ------------------------------------------------------------------
    # Old attempt_count counted promotions; new meaning = attempts started.
    op.execute(
        "UPDATE jobs SET attempt_count = COALESCE("
        "(SELECT max(a.attempt_number) FROM job_attempts a WHERE a.job_id = jobs.id), 0)"
    )
    # Orphaned RUNNING rows: give them an expired lease so the reaper recovers them.
    op.execute(
        "UPDATE jobs SET claimed_by = COALESCE(claimed_by, 'migrated'), "
        "lease_expires_at = now() WHERE status = 'RUNNING'"
    )

    # ---- job_attempts -----------------------------------------------------------------
    for column in ("started_at", "finished_at"):
        op.execute(
            f"ALTER TABLE job_attempts ALTER COLUMN {column} TYPE timestamptz "
            f"USING {column} AT TIME ZONE 'UTC'"
        )
    op.execute(
        "DELETE FROM job_attempts a USING job_attempts b "
        "WHERE a.job_id = b.job_id AND a.attempt_number = b.attempt_number AND a.ctid > b.ctid"
    )
    op.drop_index("ix_job_attempts_job_id", table_name="job_attempts")
    op.create_unique_constraint(
        "uq_job_attempts_job_id_attempt_number", "job_attempts", ["job_id", "attempt_number"]
    )
    op.drop_constraint("ck_job_attempts_status", "job_attempts", type_="check")
    op.create_check_constraint(
        "ck_job_attempts_status",
        "job_attempts",
        "status IN ('RUNNING', 'COMPLETED', 'FAILED', 'RETRYING', 'ABANDONED')",
    )

    # ---- jobs: constraints and indexes ------------------------------------------------
    op.create_unique_constraint("uq_jobs_idempotency_key", "jobs", ["idempotency_key"])
    op.create_check_constraint("ck_jobs_priority", "jobs", "priority BETWEEN 0 AND 2")
    op.create_check_constraint("ck_jobs_attempt_count", "jobs", "attempt_count >= 0")
    op.create_check_constraint("ck_jobs_max_attempts", "jobs", "max_attempts >= 1")
    op.create_check_constraint(
        "ck_jobs_running_has_lease",
        "jobs",
        "status <> 'RUNNING' OR (claimed_by IS NOT NULL AND lease_expires_at IS NOT NULL)",
    )
    op.create_index(
        "ix_jobs_claimable",
        "jobs",
        [sa.text("priority DESC"), "available_at", "created_at"],
        postgresql_where=sa.text("status IN ('PENDING', 'RETRYING')"),
    )
    op.create_index(
        "ix_jobs_running_lease",
        "jobs",
        ["lease_expires_at"],
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.create_index("ix_jobs_created_at", "jobs", [sa.text("created_at DESC")])
    op.create_index(
        "ix_jobs_status_created_at", "jobs", ["status", sa.text("created_at DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_status_created_at", table_name="jobs")
    op.drop_index("ix_jobs_created_at", table_name="jobs")
    op.drop_index("ix_jobs_running_lease", table_name="jobs")
    op.drop_index("ix_jobs_claimable", table_name="jobs")
    for name in (
        "ck_jobs_running_has_lease",
        "ck_jobs_max_attempts",
        "ck_jobs_attempt_count",
        "ck_jobs_priority",
    ):
        op.drop_constraint(name, "jobs", type_="check")
    op.drop_constraint("uq_jobs_idempotency_key", "jobs", type_="unique")

    # job_attempts
    op.execute("UPDATE job_attempts SET status = 'FAILED' WHERE status = 'ABANDONED'")
    op.drop_constraint("ck_job_attempts_status", "job_attempts", type_="check")
    op.create_check_constraint(
        "ck_job_attempts_status",
        "job_attempts",
        "status IN ('RUNNING', 'COMPLETED', 'FAILED', 'RETRYING')",
    )
    op.drop_constraint("uq_job_attempts_job_id_attempt_number", "job_attempts", type_="unique")
    op.create_index("ix_job_attempts_job_id", "job_attempts", ["job_id"])
    for column in ("started_at", "finished_at"):
        op.execute(
            f"ALTER TABLE job_attempts ALTER COLUMN {column} TYPE timestamp "
            f"USING {column} AT TIME ZONE 'UTC'"
        )

    # jobs: RUNNING rows cannot exist without lease in the new model; downgrade keeps them.
    for column in (
        "created_at",
        "updated_at",
        "status",
        "priority",
        "payload",
        "attempt_count",
        "max_attempts",
    ):
        op.alter_column("jobs", column, server_default=None)
    op.drop_column("jobs", "idempotency_key")
    op.drop_column("jobs", "lease_expires_at")
    op.alter_column("jobs", "available_at", nullable=True, server_default=None)
    op.alter_column("jobs", "available_at", new_column_name="next_attempt_at")
    for column in (*_JOB_TIMESTAMPS, "next_attempt_at"):
        op.execute(
            f"ALTER TABLE jobs ALTER COLUMN {column} TYPE timestamp "
            f"USING {column} AT TIME ZONE 'UTC'"
        )
    op.execute("ALTER TABLE jobs ALTER COLUMN result TYPE json USING result::json")
    op.execute("ALTER TABLE jobs ALTER COLUMN payload TYPE json USING payload::json")
    op.execute(
        "ALTER TABLE jobs ALTER COLUMN priority TYPE varchar(10) USING "
        "(CASE priority WHEN 2 THEN 'HIGH' WHEN 1 THEN 'NORMAL' ELSE 'LOW' END)"
    )
    op.create_check_constraint("ck_jobs_priority", "jobs", "priority IN ('LOW', 'NORMAL', 'HIGH')")
    op.create_index(
        "ix_jobs_status_next_attempt_at", "jobs", ["status", "next_attempt_at"], unique=False
    )
    op.create_index(
        "ix_jobs_status_priority_created_at",
        "jobs",
        ["status", "priority", "created_at"],
        unique=False,
    )
