"""Pre-run URL classification, aggregator hand-off, and persisted run state."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from jobhunter import db, resolve, runs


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


def add_job(
    store: Path,
    *,
    url: str = "https://job-boards.greenhouse.io/mangroup/jobs/1",
    company: str = "Man Group",
    title: str = "Risk Analyst",
    decision: str = "apply",
    posted_at: str | None = None,
) -> int:
    with db.connect(store) as connection:
        return db.upsert_job(
            connection,
            url=url,
            company=company,
            title=title,
            decision=decision,
            posted_at=posted_at,
            description="A quantitative risk role.",
        )


# --- URL classification ---------------------------------------------------


def test_classifies_supported_ats_urls():
    gh = resolve.classify("https://job-boards.greenhouse.io/mangroup/jobs/1")
    assert gh.category == "known_ats"
    assert gh.ats == "greenhouse"
    assert gh.can_fill is True
    assert gh.needs_account is False
    assert resolve.coverage_bucket(gh) == "can-fill-now"

    wd = resolve.classify("https://mgpru.wd3.myworkdayjobs.com/mandgprudential/job/1")
    assert wd.category == "known_ats"
    assert wd.ats == "workday"
    assert wd.can_fill is True
    assert wd.needs_account is True
    assert resolve.coverage_bucket(wd, has_account=False) == "needs-account"
    assert resolve.coverage_bucket(wd, has_account=True) == "can-fill-now"


def test_classifies_known_ats_without_filler_honestly():
    oracle = resolve.classify("https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/123")
    assert oracle.category == "known_ats"
    assert oracle.ats == "oracle"
    assert oracle.can_fill is False
    assert "Oracle" in oracle.reason
    assert resolve.coverage_bucket(oracle) == "unknown"

    sr = resolve.classify("https://jobs.smartrecruiters.com/Acme/123")
    assert sr.category == "known_ats"
    assert sr.ats == "smartrecruiters"
    assert sr.can_fill is False
    assert "DataDome" in sr.reason


def test_classifies_aggregators_and_account_boards_distinctly():
    adzuna = resolve.classify("https://www.adzuna.co.uk/jobs/land/ad/5977566092")
    assert adzuna.category == "aggregator"
    assert adzuna.can_fill is False
    assert resolve.coverage_bucket(adzuna) == "aggregator-only"

    reed = resolve.classify("https://www.reed.co.uk/jobs/risk-analyst/57520923")
    assert reed.category == "account_board"
    assert reed.board == "reed"
    assert reed.needs_account is True
    assert reed.can_fill is False
    assert resolve.coverage_bucket(reed) == "needs-account"

    indeed = resolve.classify("https://uk.indeed.com/viewjob?jk=abc123")
    assert indeed.category == "account_board"
    assert indeed.board == "indeed"

    linkedin = resolve.classify("https://www.linkedin.com/jobs/view/4012345678")
    assert linkedin.category == "account_board"
    assert linkedin.board == "linkedin"


def test_resolved_url_overrides_aggregator_without_losing_original_url(store):
    job_id = add_job(store, url="https://www.adzuna.co.uk/jobs/land/ad/5977566092")
    with db.connect(store) as connection:
        db.set_resolved_url(connection, job_id, "https://jobs.ashbyhq.com/neudata/123")
        row = connection.execute("SELECT url, resolved_url FROM jobs WHERE id = ?", (job_id,)).fetchone()

    assert row["url"] == "https://www.adzuna.co.uk/jobs/land/ad/5977566092"
    assert row["resolved_url"] == "https://jobs.ashbyhq.com/neudata/123"

    classified = resolve.classify(row["url"], resolved_url=row["resolved_url"])
    assert classified.category == "known_ats"
    assert classified.ats == "ashby"
    assert classified.can_fill is True
    assert resolve.coverage_bucket(classified) == "can-fill-now"


def test_closed_flag_takes_precedence():
    classified = resolve.classify("https://job-boards.greenhouse.io/mangroup/jobs/1", closed=True)
    assert classified.category == "closed"
    assert classified.can_fill is False
    assert resolve.coverage_bucket(classified) == "closed"


# --- Run persistence & startup recovery -----------------------------------


def test_runs_persist_in_sqlite_and_survive_memory_clear(store):
    job_id = add_job(store)
    run = runs.Run(
        id="persist001",
        job_id=job_id,
        status="done",
        outcome="filled (tasks left)",
        message="filled; nothing sent",
        title="Risk Analyst",
        company="Man Group",
        filled=["first_name", "email"],
        required_left=["Salary expectation"],
        review=[("Why Man Group?", "no answer in the bank")],
        screenshot="shot.png",
        trace="trace-dir",
        finished=time.time(),
    )
    runs.save_run(store, run)
    runs._RUNS.clear()

    loaded = runs.get("persist001", store=store)
    assert loaded is not None
    assert loaded.id == "persist001"
    assert loaded.status == "done"
    assert loaded.outcome == "filled (tasks left)"
    assert loaded.filled == ["first_name", "email"]
    assert loaded.required_left == ["Salary expectation"]
    assert loaded.review == [("Why Man Group?", "no answer in the bank")]

    latest = runs.latest_for(store, job_id)
    assert latest is not None
    assert latest.id == "persist001"


def test_orphaned_active_runs_are_marked_interrupted_on_startup(store):
    job_id = add_job(store)
    running = runs.Run(id="orphan001", job_id=job_id, status="waiting", message="browser open")
    finished = runs.Run(id="done001", job_id=job_id, status="done", outcome="submitted", finished=time.time())
    runs.save_run(store, running)
    runs.save_run(store, finished)
    runs._RUNS.clear()

    recovered = runs.recover_orphaned(store)
    assert recovered == 1

    loaded_orphan = runs.get("orphan001", store=store)
    assert loaded_orphan is not None
    assert loaded_orphan.status == "interrupted"
    assert loaded_orphan.outcome == "interrupted"
    assert "restart" in loaded_orphan.message.lower()
    assert loaded_orphan.finished is not None

    loaded_done = runs.get("done001", store=store)
    assert loaded_done is not None
    assert loaded_done.status == "done"
    assert loaded_done.outcome == "submitted"
