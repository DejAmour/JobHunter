"""Runs started from the dashboard: the thread, the status, and the ledger.

The point of these tests is the seam the CLI never needed: a browser run whose
progress a web page can read while it is still going. The browser itself is
stubbed — one fixture test in ``test_recorded_forms.py`` already proves the
filler, and re-proving it through Flask would only make the suite slower.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from jobhunter import db, fill, runs, web

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def clean_registry():
    """Runs live in a module-level registry; a leftover would be seen by the
    next test's job page, because every test's store starts at job id 1."""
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
    path.write_text(
        '[profile]\nname = "Jed Dahlke"\ncv = ""\n\n[search]\nterms = ["risk"]\n',
        encoding="utf-8",
    )
    return path


def add_job(store: Path, *, url: str = "https://apply.example.test/j/1", title: str = "Risk Analyst") -> int:
    with db.connect(store) as connection:
        return db.upsert_job(
            connection,
            url=url,
            company="Acme",
            title=title,
            decision="apply",
            description="A risk role.",
        )


def fake_report(**overrides):
    report = runs_fill_report()
    for key, value in overrides.items():
        setattr(report, key, value)
    return report


def runs_fill_report():
    from jobhunter import fill

    return fill.FillReport(url="https://apply.example.test/j/1", ats="workable")


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_record_attempt_creates_a_draft_row_with_the_evidence(tmp_path, store):
    job_id = add_job(store)
    report = fake_report(
        filled=["first_name", "email"],
        required_left=["Degree Status"],
        screenshot=str(tmp_path / "shot.png"),
        trace_path=str(tmp_path / "trace"),
    )

    runs.record_attempt(store, job_id, report, variant="Risk", market="uk")

    with db.connect(store) as connection:
        row = connection.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    assert row["stage"] == "draft"
    assert row["variant"] == "Risk"
    assert "filled form (workable)" in row["note"]
    assert "still required: Degree Status" in row["note"]
    assert "submitted=False" in row["note"]


def test_record_attempt_appends_instead_of_duplicating(store):
    job_id = add_job(store)
    runs.record_attempt(store, job_id, fake_report(filled=["email"]))
    runs.record_attempt(store, job_id, fake_report(filled=["email"]))

    with db.connect(store) as connection:
        rows = connection.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["note"].count("filled form") == 2


def test_a_run_reports_progress_as_json(store, config_path):
    job_id = add_job(store)
    run = runs.Run(id="run-test-json", job_id=job_id, status="running", title="Risk Analyst")
    run.filled = ["email"]
    run.review = [("Salary?", "no answer in the bank")]
    runs._RUNS[run.id] = run

    client = web.create_app(store, config_path).test_client()
    response = client.get("/runs/run-test-json.json")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "running"
    assert payload["filled"] == ["email"]
    assert payload["review"] == [["Salary?", "no answer in the bank"]]


def test_the_done_button_releases_a_held_browser(store, config_path):
    job_id = add_job(store)
    run = runs.Run(id="run-test-hold", job_id=job_id, status="waiting")
    runs._RUNS[run.id] = run

    client = web.create_app(store, config_path).test_client()
    response = client.post("/runs/run-test-hold/release")
    assert response.status_code == 200
    assert run.release.is_set()


def test_starting_a_fill_does_not_block_the_request(store, config_path, monkeypatch):
    """The request returns while the worker is still going; that is the seam."""
    job_id = add_job(store)
    gate = threading.Event()
    seen: dict = {}

    def worker(run, *args, **kwargs):
        seen["run"] = run
        gate.wait(5)
        run.status = "done"

    monkeypatch.setattr(runs, "_fill_worker", worker)
    client = web.create_app(store, config_path).test_client()

    response = client.post(f"/jobs/{job_id}/fill", data={"hold": "1"})

    assert response.status_code == 302
    assert "/jobs/" in response.headers["Location"]
    assert wait_until(lambda: "run" in seen)
    assert runs.active_for(job_id) is not None
    gate.set()
    assert wait_until(lambda: runs.active_for(job_id) is None)


def test_a_second_fill_for_the_same_job_reuses_the_running_one(store, monkeypatch):
    job_id = add_job(store)
    gate = threading.Event()

    def worker(run, *args, **kwargs):
        gate.wait(5)

    monkeypatch.setattr(runs, "_fill_worker", worker)
    first = runs.start_fill(store, {}, job_id, root=ROOT)
    second = runs.start_fill(store, {}, job_id, root=ROOT)
    gate.set()
    assert first.id == second.id


def test_the_job_page_offers_the_fill_controls(store, config_path):
    job_id = add_job(store)
    client = web.create_app(store, config_path).test_client()

    body = client.get(f"/jobs/{job_id}").get_data(as_text=True)
    assert "Fill the form" in body
    assert 'name="hold"' in body
    assert 'name="submit"' in body
    assert 'id="run-status"' in body


def test_discovery_runs_in_the_background_and_keeps_its_log(store, tmp_path, monkeypatch):
    from jobhunter import discover

    firms = tmp_path / "firms.toml"
    firms.write_text(
        '[[firms]]\nname = "Acme"\nats = "greenhouse"\nslug = "acme"\n', encoding="utf-8"
    )

    def fake_run(config, registry, *, on_progress=None, **kwargs):
        on_progress("  Acme: 5 listed, 2 match title, 2 in scope")
        result = discover.Result(firm="Acme")
        result.seen = 5
        result.after_title = 2
        result.kept = 2
        result.stored = 2
        return [result]

    monkeypatch.setattr(discover, "run", fake_run)
    run = runs.start_discovery(store, {}, firms)

    assert wait_until(lambda: run.status == "done")
    assert any("Acme: 5 listed" in line for line in run.lines)
    assert run.message.startswith("2 new postings")


def test_a_second_discovery_reuses_the_running_one(store, tmp_path, monkeypatch):
    firms = tmp_path / "firms.toml"
    firms.write_text('[[firms]]\nname = "Acme"\nats = "greenhouse"\nslug = "acme"\n', encoding="utf-8")
    gate = threading.Event()

    def worker(run, *args, **kwargs):
        gate.wait(5)

    monkeypatch.setattr(runs, "_discovery_worker", worker)
    first = runs.start_discovery(store, {}, firms)
    second = runs.start_discovery(store, {}, firms)
    gate.set()
    assert first.id == second.id


def test_the_jobs_page_has_a_read_the_boards_button(store, config_path):
    client = web.create_app(store, config_path).test_client()
    body = client.get("/jobs").get_data(as_text=True)
    assert "Read the boards now" in body
    assert 'action="/discover"' in body


def test_pressing_read_the_boards_starts_a_run(store, config_path, monkeypatch):
    gate = threading.Event()

    def worker(run, *args, **kwargs):
        gate.wait(5)

    monkeypatch.setattr(runs, "_discovery_worker", worker)
    client = web.create_app(store, config_path).test_client()
    response = client.post("/discover", data={})
    gate.set()

    assert response.status_code == 302
    assert "run=" in response.headers["Location"]


def test_a_held_browser_resumes_when_the_page_changes(monkeypatch):
    """Signing in changes the page; the run must notice, not just wait."""

    class Page:
        calls = 0

        def evaluate(self, script):
            Page.calls += 1
            if Page.calls == 1:  # the state when the hold began
                return {"url": "https://acme.myworkday.com/signin", "passwords": 1, "fields": 2}
            return {"url": "https://acme.myworkday.com/apply", "passwords": 0, "fields": 9}

    run = runs.Run(id="run-hold-resume", job_id=1, status="running")
    monkeypatch.setattr(runs, "HOLD_SECONDS", 10)
    resumed = runs._hold(run, None, Page(), resume_on_change=True)
    assert resumed is True
    assert run.status == "running"


def test_a_held_browser_waits_for_done_when_nothing_may_be_resumed(monkeypatch):
    run = runs.Run(id="run-hold-done", job_id=1, status="running")
    monkeypatch.setattr(runs, "HOLD_SECONDS", 10)
    run.release.set()
    assert runs._hold(run, None, None, resume_on_change=False) is False


def test_a_broken_fill_is_not_held(tmp_path, monkeypatch):
    page = tmp_path / "page.html"
    page.write_text("<html><body><p>hi</p></body></html>", encoding="utf-8")

    class Failing(fill.Ats):
        name = "failing"

        def fill_form(self, page, values, ctx, report):
            report.error = "the employer's form is broken"

    monkeypatch.setitem(fill.FILLERS, "failing", Failing)
    held = []
    fill.run(
        page.as_uri(), fill.Values(), ats="failing", headless=True,
        hold=lambda page, resume: held.append(resume) or False,
    )
    assert held == []


def test_a_sign_in_wall_is_held_then_resumed_and_filled_again(tmp_path, monkeypatch):
    page = tmp_path / "page.html"
    page.write_text("<html><body><input name='email'></body></html>", encoding="utf-8")
    calls = []

    class Wall(fill.Ats):
        name = "wall"

        def fill_form(self, page, values, ctx, report):
            calls.append("fill")
            if len(calls) == 1:
                report.error = "sign-in required: register this employer once"
            else:
                report.filled.append("email")

    monkeypatch.setitem(fill.FILLERS, "wall", Wall)
    held, published = [], []

    def hold(page, resume):
        held.append(resume)
        return len(held) == 1  # the human signed in once

    report = fill.run(
        page.as_uri(), fill.Values(), ats="wall", headless=True, hold=hold,
        on_report=lambda r: published.append(r.error),
    )
    assert held == [True, False]
    assert published and "sign-in" in published[0]
    assert calls == ["fill", "fill"]
    assert report.filled == ["email"]


def test_a_manual_sign_in_is_remembered(monkeypatch, tmp_path):
    """The password typed into the held browser is stored, and never reported.

    The owner asked for this explicitly: remember the login so the next run at
    that employer is unattended. It goes to the credential store only.
    """
    from jobhunter import accounts

    home = tmp_path / "home"
    home.mkdir()
    store = home / "jobs.db"
    db.init(store)
    (home / "config.toml").write_text('[profile]\nemail = "me@example.test"\n', encoding="utf-8")
    with db.connect(store) as connection:
        job_id = db.upsert_job(
            connection,
            url="https://acme.wd3.myworkdayjobs.com/en-US/site/job/1",
            company="Acme",
            title="Analyst",
        )

    secret = "Sup3r-secret!x9"

    class Page:
        reads = 0

        def evaluate(self, script):
            if "fields[0].value" in script:
                return secret
            Page.reads += 1
            joined = Page.reads > 1  # the page moved after the first look
            return {
                "url": "https://acme.wd3.myworkdayjobs.com/en-US/site/apply" if joined else "https://acme.wd3.myworkdayjobs.com/en-US/site/sign-in",
                "passwords": 0 if joined else 1,
                "fields": 9 if joined else 2,
            }

    class Release:
        def wait(self, seconds):
            return False

    run = runs.Run(id="run-capture", job_id=job_id, status="running")
    run.release = Release()

    resumed = runs._hold(run, store, Page(), resume_on_change=True)

    assert resumed is True
    saved = accounts.find(home, "Acme", ats="workday")
    assert saved is not None
    assert saved.tenant == "acme.wd3"
    assert accounts.password(saved) == secret
    # The secret is in the store and nowhere a page or trace could read it.
    assert secret not in json.dumps(run.as_dict(), default=str)
    assert all(secret not in note for note in run.notes)

    accounts.remove(home, "Acme")


def test_a_new_account_is_created_with_a_generated_password(monkeypatch):
    calls = {}

    def fake_sign_in(self, page, *, email, password, create=False, on_code=None, wait_ms=2500):
        calls.update(email=email, password=password, create=create)
        return "created"

    monkeypatch.setattr(fill.Workday, "sign_in", fake_sign_in)
    monkeypatch.setattr(fill.Workday, "prepare", lambda self, page, **kwargs: "")
    steps = ["create-account", "review"]
    monkeypatch.setattr(
        fill.Workday, "_settle", lambda self, page, **kwargs: steps.pop(0) if steps else "review"
    )

    class FakePage:
        url = "https://acme.wd3.myworkdayjobs.com/en-US/site/apply"

        def wait_for_timeout(self, milliseconds):
            pass

    created: list[str] = []
    report = fill.Workday().fill(
        FakePage(),
        fill.Values(org="Acme", email=""),
        None,
        login=fill.Login(email="me@example.test", create=True, on_created=created.append),
    )

    assert report.sign_in == "created"
    assert calls["create"] is True
    assert calls["email"] == "me@example.test"
    assert len(created) == 1 and len(created[0]) >= 12
    assert calls["password"] == created[0]
    # The password is handed over, never put into the report.
    assert created[0] not in json.dumps(report.__dict__, default=str)
