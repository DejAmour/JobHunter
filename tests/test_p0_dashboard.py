"""P0 dashboard features: freshness filter, aggregator paste, coverage report, run recovery, sessions."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobhunter import db, runs, web


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture(autouse=True)
def clean_runs():
    runs._RUNS.clear()
    yield
    runs._RUNS.clear()


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "jobs.db"
    db.init(path)
    return path


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[profile]\nname = "Jed Dahlke"\ncv = ""\n\n[search]\nterms = []\n', encoding="utf-8")
    return path


def add_job(
    store: Path,
    *,
    url: str,
    title: str,
    company: str = "Acme",
    decision: str = "apply",
    posted_at: str | None = None,
    discovered_at: str | None = None,
    coverage: float | None = 0.7,
    country: str = "uk",
) -> int:
    with db.connect(store) as connection:
        job_id = db.upsert_job(
            connection,
            url=url,
            company=company,
            title=title,
            decision=decision,
            posted_at=posted_at,
            coverage=coverage,
            country=country,
            description="A quantitative risk role.",
        )
        if discovered_at is not None:
            connection.execute("UPDATE jobs SET discovered_at = ? WHERE id = ?", (discovered_at, job_id))
        return job_id


def test_jobs_defaults_to_last_14_days_and_allows_all(store, config_path):
    today = datetime.now(UTC).date()
    recent = (today - timedelta(days=3)).isoformat()
    old = (today - timedelta(days=25)).isoformat()

    add_job(store, url="https://job-boards.greenhouse.io/a/jobs/1", title="Fresh Role", posted_at=recent)
    add_job(store, url="https://job-boards.greenhouse.io/a/jobs/2", title="Stale Role", posted_at=old)
    add_job(
        store,
        url="https://job-boards.greenhouse.io/a/jobs/3",
        title="Undated Fresh Role",
        posted_at=None,
        discovered_at=f"{recent}T10:00:00+00:00",
    )

    client = web.create_app(store, config_path).test_client()

    default_body = client.get("/jobs").get_data(as_text=True)
    assert "Fresh Role" in default_body
    assert "Undated Fresh Role" in default_body
    assert "Stale Role" not in default_body

    all_body = client.get("/jobs?days=all").get_data(as_text=True)
    assert "Fresh Role" in all_body
    assert "Stale Role" in all_body


def test_aggregator_job_shows_paste_box_and_reclassifies_after_paste(store, config_path):
    job_id = add_job(
        store,
        url="https://www.adzuna.co.uk/jobs/land/ad/5977566092",
        title="Credit Risk Analyst",
        company="Adzuna Listing",
    )
    client = web.create_app(store, config_path).test_client()

    before = client.get(f"/jobs/{job_id}").get_data(as_text=True)
    assert "destination URL" in before
    assert "Open listing in browser" in before
    assert "Fill the form" not in before

    response = client.post(
        f"/jobs/{job_id}/resolve",
        data={"resolved_url": "https://jobs.lever.co/acme/abc-123"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    after = response.get_data(as_text=True)
    assert "Fill the form" in after
    assert "jobs.lever.co/acme/abc-123" in after


def test_unknown_portal_shows_manual_primary_and_generic_opt_in(store, config_path):
    job_id = add_job(
        store,
        url="https://careers.bespoke-bank.example/apply/42",
        title="Quant Analyst",
        company="Bespoke Bank",
    )
    client = web.create_app(store, config_path).test_client()
    body = client.get(f"/jobs/{job_id}").get_data(as_text=True)
    assert "Try generic filler" in body
    assert 'value="generic"' in body


def test_coverage_report_groups_apply_jobs_and_surfaces_last_run(store, config_path):
    today = datetime.now(UTC).date().isoformat()
    gh_id = add_job(
        store,
        url="https://job-boards.greenhouse.io/mangroup/jobs/1",
        title="GH Risk Role",
        company="Man Group",
        posted_at=today,
    )
    add_job(
        store,
        url="https://www.adzuna.co.uk/jobs/land/ad/123",
        title="Adzuna Role",
        company="Agency",
        posted_at=today,
    )
    add_job(
        store,
        url="https://www.reed.co.uk/jobs/analyst/456",
        title="Reed Role",
        company="Reed Co",
        posted_at=today,
    )
    add_job(
        store,
        url="https://careers.unknown.example/jobs/789",
        title="Unknown Role",
        company="Unknown Co",
        posted_at=today,
    )
    add_job(
        store,
        url="https://job-boards.greenhouse.io/mangroup/jobs/2",
        title="Excluded Role",
        company="Man Group",
        decision="exclude",
        posted_at=today,
    )

    runs.save_run(
        store,
        runs.Run(
            id="covrun01",
            job_id=gh_id,
            status="done",
            outcome="filled (tasks left)",
            message="filled; nothing sent",
            finished=time.time(),
        ),
    )

    client = web.create_app(store, config_path).test_client()
    response = client.get("/coverage")
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    assert "GH Risk Role" in body
    assert "Adzuna Role" in body
    assert "Reed Role" in body
    assert "Unknown Role" in body
    assert "Excluded Role" not in body
    assert "can-fill-now" in body
    assert "aggregator-only" in body
    assert "needs-account" in body
    assert "filled (tasks left)" in body


def test_create_app_recovers_orphaned_runs_and_job_page_shows_persisted_run(store, config_path):
    job_id = add_job(
        store,
        url="https://job-boards.greenhouse.io/mangroup/jobs/99",
        title="Quant Risk",
    )
    runs.save_run(
        store,
        runs.Run(
            id="orphan-restart",
            job_id=job_id,
            status="waiting",
            message="browser open",
        ),
    )
    runs._RUNS.clear()

    client = web.create_app(store, config_path).test_client()
    payload = client.get("/runs/orphan-restart.json").get_json()
    assert payload["status"] == "interrupted"
    assert payload["outcome"] == "interrupted"

    job_page = client.get(f"/jobs/{job_id}").get_data(as_text=True)
    assert 'data-run="orphan-restart"' in job_page


def test_filling_an_aggregator_without_a_destination_ends_named_and_without_spending_a_browser(store, config_path, monkeypatch):
    job_id = add_job(
        store,
        url="https://www.adzuna.co.uk/jobs/land/ad/5977566092",
        title="Credit Risk Analyst",
        company="Adzuna Listing",
    )
    monkeypatch.setattr(runs, "_fill_worker", lambda *args, **kwargs: pytest.fail("must not launch a browser"))
    client = web.create_app(store, config_path).test_client()

    response = client.post(f"/jobs/{job_id}/fill", data={"hold": "1"})
    assert response.status_code == 302
    run_id = response.headers["Location"].split("run=")[1]
    payload = client.get(f"/runs/{run_id}.json").get_json()

    assert payload["status"] == "failed"
    assert payload["outcome"] == "aggregator hand-off required"
    assert "aggregator" in payload["message"].lower()
    assert "Paste destination URL" in payload["message"] or "paste the employer url" in payload["message"].lower()


def test_pick_destination_ignores_the_listing_and_aggregator_tabs():
    listing = "https://www.adzuna.com.au/details/5965487293"
    assert (
        runs.pick_destination(
            [
                listing,
                "https://www.adzuna.com.au/land/ad/5965487293?aztt=x",
                "about:blank",
                "https://jobs.lever.co/acme/abc-123",
            ],
            listing,
        )
        == "https://jobs.lever.co/acme/abc-123"
    )
    assert (
        runs.pick_destination(
            [listing, "https://careers.someagency.test/apply/42"], listing
        )
        == "https://careers.someagency.test/apply/42"
    )
    # A hand-off to an account board is still where the application happens.
    assert runs.pick_destination([listing, "https://www.reed.co.uk/jobs/x/1"], listing) == "https://www.reed.co.uk/jobs/x/1"
    assert runs.pick_destination([listing], listing) == ""
    # A fillable form beats a board when both are open.
    assert (
        runs.pick_destination(
            [listing, "https://www.reed.co.uk/jobs/x/1", "https://jobs.lever.co/acme/1"],
            listing,
        )
        == "https://jobs.lever.co/acme/1"
    )


def test_viewjobs_is_an_account_board_not_an_unknown_site():
    from jobhunter import resolve

    classified = resolve.classify(
        "https://www.viewjobs.com.au/listing/15d781d7-6150-49ab-b6a9-6fe165128a8e"
    )
    assert classified.category == "account_board"
    assert classified.board == "viewjobs"
    assert classified.needs_account is True
    assert resolve.coverage_bucket(classified) == "needs-account"


def test_only_one_interactive_browser_runs_at_a_time(store):
    job_id = add_job(store, url="https://www.adzuna.com.au/details/1", title="X")
    run = runs.Run(id="second", job_id=job_id, kind="resolve")
    runs._BRIDGE.acquire()
    try:
        assert runs._claim_bridge(run, store) is False
    finally:
        runs._BRIDGE.release()
    assert run.status == "failed"
    assert run.outcome == "blocked"
    assert "another browser task" in run.message


def test_pasting_the_listing_back_is_rejected_as_a_destination(store, config_path):
    job_id = add_job(
        store,
        url="https://www.adzuna.com.au/details/5965487293?utm_medium=api&utm_source=4c0ce9d0",
        title="Junior Investment Analyst",
        company="RIVA Recruitment",
    )
    client = web.create_app(store, config_path).test_client()

    response = client.post(
        f"/jobs/{job_id}/resolve",
        data={"resolved_url": "https://www.adzuna.com.au/details/5965487293"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "still the aggregator listing" in response.get_data(as_text=True)

    with db.connect(store) as connection:
        row = connection.execute("SELECT resolved_url FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert row["resolved_url"] == ""


def test_resolve_in_browser_starts_a_run_and_saves_a_captured_destination(store, config_path, monkeypatch):
    job_id = add_job(
        store,
        url="https://www.adzuna.com.au/details/5965487293",
        title="Junior Investment Analyst",
        company="RIVA Recruitment",
    )
    seen: dict = {}

    def fake_worker(run, store_arg, home_arg, url):
        seen["url"] = url
        with db.connect(store_arg) as connection:
            db.set_resolved_url(connection, run.job_id, "https://jobs.workable.com/acme/j/ABC")
        run.status = "done"
        run.outcome = "destination captured"
        run.message = "https://jobs.workable.com/acme/j/ABC"
        run.finished = time.time()
        runs.save_run(store_arg, run)

    monkeypatch.setattr(runs, "_resolve_worker", fake_worker)
    client = web.create_app(store, config_path).test_client()

    response = client.post(f"/jobs/{job_id}/resolve-browser")
    assert response.status_code == 302
    run_id = response.headers["Location"].split("run=")[1]
    assert wait_until(lambda: client.get(f"/runs/{run_id}.json").get_json()["outcome"] == "destination captured")
    payload = client.get(f"/runs/{run_id}.json").get_json()
    assert payload["outcome"] == "destination captured"

    body = client.get(f"/jobs/{job_id}").get_data(as_text=True)
    assert "Fill the form" in body
    assert "jobs.workable.com/acme/j/ABC" in body


def test_dashboard_session_login_starts_a_session_run(store, config_path, monkeypatch):
    gate = threading.Event()
    seen: dict = {}

    def fake_session_worker(run, site, home, store_arg):
        seen["site"] = site
        run.status = "waiting"
        gate.wait(5)
        run.status = "done"

    monkeypatch.setattr(runs, "_session_worker", fake_session_worker)
    client = web.create_app(store, config_path).test_client()

    response = client.post("/sessions/reed/login", data={"next": "/coverage"})
    assert response.status_code == 302
    assert "session_run=" in response.headers["Location"]
    gate.set()
