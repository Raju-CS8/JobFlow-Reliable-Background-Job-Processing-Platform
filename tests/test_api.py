"""HTTP API tests (real app, real database)."""

import uuid

import pytest
from fastapi.testclient import TestClient

from jobflow.app import create_app
from tests.helpers import job_row, query

ORDERS = {"orders": [{"order_id": "A", "amount": 10, "currency": "INR", "status": "PAID"}]}


@pytest.fixture
def client(clean_db):
    return TestClient(create_app())


def submit(client, **overrides):
    body = {"job_type": "order_reconciliation", "payload": ORDERS, **overrides}
    headers = overrides.pop("headers", None)
    return client.post("/jobs", json={k: v for k, v in body.items() if k != "headers"}, headers=headers)


class TestSubmit:
    def test_creates_pending_job(self, client):
        response = submit(client)
        assert response.status_code == 201
        data = response.json()
        assert data["status"] == "PENDING" and data["created"] is True
        assert job_row(uuid.UUID(data["id"]))["status"] == "PENDING"

    def test_priority_and_max_attempts_are_stored(self, client):
        data = submit(client, priority="HIGH", max_attempts=5).json()
        row = job_row(uuid.UUID(data["id"]))
        assert row["priority"] == 2 and row["max_attempts"] == 5

    def test_unknown_job_type_is_rejected_up_front(self, client):
        response = submit(client, job_type="nope")
        assert response.status_code == 422 and "supported types" in response.json()["detail"]

    def test_malformed_payload_is_rejected_up_front(self, client):
        assert submit(client, payload={}).status_code == 422
        assert submit(client, payload={"orders": "x"}).status_code == 422

    @pytest.mark.parametrize(
        "body",
        [{"priority": "URGENT"}, {"max_attempts": 0}, {"max_attempts": 11}, {"surprise": 1}],
    )
    def test_invalid_request_fields_are_422(self, client, body):
        assert submit(client, **body).status_code == 422

    def test_payload_size_limit(self, client, monkeypatch):
        from jobflow.api.routes import get_app_settings
        from jobflow.config import get_settings

        small = get_settings().model_copy(update={"max_payload_bytes": 50})
        client.app.dependency_overrides[get_app_settings] = lambda: small
        assert submit(client).status_code == 413

    def test_nan_in_payload_is_a_clean_422_not_a_500(self, client):
        response = client.post(
            "/jobs",
            content='{"job_type": "sleep", "payload": {"seconds": NaN}}',
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422


class TestIdempotency:
    def test_same_key_same_body_returns_original_job(self, client):
        headers = {"Idempotency-Key": "order-42"}
        first = submit(client, headers=headers)
        second = submit(client, headers=headers)
        assert first.status_code == 201 and second.status_code == 200
        assert first.json()["id"] == second.json()["id"] and second.json()["created"] is False
        assert query("SELECT count(*) AS n FROM jobs")[0]["n"] == 1

    def test_same_key_different_body_is_a_conflict(self, client):
        headers = {"Idempotency-Key": "k"}
        submit(client, headers=headers)
        assert submit(client, priority="HIGH", headers=headers).status_code == 409

    def test_different_keys_create_different_jobs(self, client):
        a = submit(client, headers={"Idempotency-Key": "a"}).json()["id"]
        b = submit(client, headers={"Idempotency-Key": "b"}).json()["id"]
        assert a != b


class TestRead:
    def test_get_job_includes_attempt_history(self, client, repo):
        job_id = uuid.UUID(submit(client).json()["id"])
        repo.claim_next("w1", 60)
        repo.complete(job_id, "w1", 1, {"ok": 1})
        body = client.get(f"/jobs/{job_id}").json()
        assert body["status"] == "COMPLETED" and body["result"] == {"ok": 1}
        assert [(a["attempt_number"], a["status"], a["worker_id"]) for a in body["attempts"]] == [
            (1, "COMPLETED", "w1")
        ]

    def test_retrying_job_exposes_next_attempt_time(self, client, repo):
        job_id = uuid.UUID(submit(client).json()["id"])
        repo.claim_next("w1", 60)
        repo.schedule_retry(job_id, "w1", 1, "blip", 30)
        body = client.get(f"/jobs/{job_id}").json()
        assert body["status"] == "RETRYING" and body["next_attempt_at"] is not None

    def test_unknown_job_is_404_and_bad_uuid_is_422(self, client):
        assert client.get(f"/jobs/{uuid.uuid4()}").status_code == 404
        assert client.get("/jobs/not-a-uuid").status_code == 422

    def test_list_pagination_and_status_filter(self, client):
        for _ in range(3):
            submit(client)
        body = client.get("/jobs", params={"limit": 2}).json()
        assert len(body["jobs"]) == 2 and body["total_count"] == 3 and body["limit"] == 2
        assert client.get("/jobs", params={"status": "COMPLETED"}).json()["total_count"] == 0
        assert client.get("/jobs", params={"status": "BOGUS"}).status_code == 422
        assert client.get("/jobs", params={"limit": 0}).status_code == 422

    def test_stats_keys_match_the_frontend_contract(self, client):
        submit(client)
        assert client.get("/stats").json() == {
            "total_count": 1, "pending": 1, "running": 0, "completed": 0, "failed": 0, "retrying": 0,
        }

    def test_job_types(self, client):
        assert client.get("/job-types").json()["job_types"] == [
            "flaky", "order_reconciliation", "sleep",
        ]


class TestOperational:
    def test_health_and_ready(self, client):
        assert client.get("/health").json() == {"status": "healthy"}
        assert client.get("/ready").json() == {"status": "ready"}

    def test_ready_reports_503_when_database_is_down(self, client, monkeypatch):
        def broken():
            raise ConnectionError("down")

        monkeypatch.setattr("jobflow.api.routes.check_database", broken)
        response = client.get("/ready")
        assert response.status_code == 503 and response.json() == {"status": "unavailable"}

    def test_request_id_is_echoed_or_generated(self, client):
        assert client.get("/health", headers={"X-Request-ID": "abc"}).headers["X-Request-ID"] == "abc"
        assert client.get("/health").headers["X-Request-ID"]

    def test_cors_is_restricted_to_configured_origins(self, client):
        ok = client.options(
            "/jobs",
            headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"},
        )
        bad = client.options(
            "/jobs",
            headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
        )
        assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
        assert "access-control-allow-origin" not in bad.headers
