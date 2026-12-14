"""Browser runs the dashboard can start and watch.

The CLI blocks a terminal for the length of a form. The dashboard cannot: a
request must return while the browser is still working, so a run is a thread
plus a small record of what it is doing, which the job page polls.

The one interactive moment - a headed browser left open so a human can finish
the parts this tool deliberately will not touch, and submit - is a
``threading.Event`` instead of ``input()``. The terminal version still works; it
just passes its own waiter.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import db

#: How long a held browser waits for the human before closing itself. Long
#: enough to read a form, short enough that a forgotten tab does not live
#: forever.
HOLD_SECONDS = 30 * 60


@dataclass
class Run:
    id: str
    job_id: int
    kind: str = "fill"
    status: str = "queued"  # queued | running | waiting | done | failed | interrupted
    outcome: str = ""
    message: str = ""
    title: str = ""
    company: str = ""
    variant: str = ""
    market: str = ""
    steps: list[str] = field(default_factory=list)
    filled: list[str] = field(default_factory=list)
    empty_answers: list[str] = field(default_factory=list)
    answered: list[tuple[str, str]] = field(default_factory=list)
    review: list[tuple[str, str]] = field(default_factory=list)
    required_left: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    screenshot: str = ""
    trace: str = ""
    site_cookies: int = 0
    submitted: bool = False
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None
    release: threading.Event = field(default_factory=threading.Event, repr=False)
    lines: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.status in ("queued", "running", "waiting")

    def log(self, text: str) -> None:
        """One progress line, kept for the page that is watching."""
        text = str(text).strip()
        if not text:
            return
        self.lines.append(text)
        del self.lines[:-400]

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "outcome": self.outcome,
            "message": self.message,
            "title": self.title,
            "company": self.company,
            "variant": self.variant,
            "market": self.market,
            "steps": self.steps,
            "filled": self.filled,
            "empty_answers": self.empty_answers,
            "answered": [list(pair) for pair in self.answered],
            "review": [list(pair) for pair in self.review],
            "required_left": self.required_left,
            "notes": self.notes,
            "has_screenshot": bool(self.screenshot),
            "trace": self.trace,
            "submitted": self.submitted,
            "error": self.error,
            "lines": self.lines[-200:],
            "elapsed": round((self.finished or time.time()) - self.started, 1),
        }


_RUNS: dict[str, Run] = {}
_LOCK = threading.Lock()

#: One interactive browser at a time. Two Playwright sync connections to the same
#: Chrome time out, and two humans clicking in the same window would confuse each
#: other anyway. Held for the life of the run, including the wait for Done.
_BRIDGE = threading.Lock()


def _claim_bridge(run: Run, store: Path | None) -> bool:
    if _BRIDGE.acquire(blocking=False):
        return True
    run.status = "failed"
    run.outcome = "blocked"
    run.message = (
        "another browser task is already open. Finish it (press Save session, "
        "Capture destination or Done), then try again."
    )
    run.finished = time.time()
    save_run(store, run)
    return False


def save_run(store: Path | None, run: Run) -> None:
    """Persist a run snapshot into SQLite so reload/restart never loses it."""
    if store is None:
        return
    payload = json.dumps(
        {
            "steps": list(run.steps),
            "filled": list(run.filled),
            "empty_answers": list(run.empty_answers),
            "answered": [list(pair) for pair in run.answered],
            "review": [list(pair) for pair in run.review],
            "required_left": list(run.required_left),
            "notes": list(run.notes),
            "lines": list(run.lines[-200:]),
        },
        ensure_ascii=False,
    )
    try:
        with db.connect(store) as connection:
            connection.execute(
                """
                INSERT INTO runs (
                    id, job_id, kind, status, outcome, message, title, company,
                    variant, market, payload, screenshot, trace, submitted,
                    error, started_at, finished_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    outcome = excluded.outcome,
                    message = excluded.message,
                    title = excluded.title,
                    company = excluded.company,
                    variant = excluded.variant,
                    market = excluded.market,
                    payload = excluded.payload,
                    screenshot = excluded.screenshot,
                    trace = excluded.trace,
                    submitted = excluded.submitted,
                    error = excluded.error,
                    finished_at = excluded.finished_at
                """,
                (
                    run.id,
                    run.job_id,
                    run.kind,
                    run.status,
                    run.outcome,
                    run.message,
                    run.title,
                    run.company,
                    run.variant,
                    run.market,
                    payload,
                    run.screenshot,
                    run.trace,
                    1 if run.submitted else 0,
                    run.error,
                    run.started,
                    run.finished,
                ),
            )
    except Exception:  # noqa: BLE001 - persistence must not crash a worker
        pass


def _row_to_run(row) -> Run:
    try:
        data = json.loads(row["payload"] or "{}")
    except ValueError:
        data = {}
    return Run(
        id=str(row["id"]),
        job_id=int(row["job_id"] or 0),
        kind=str(row["kind"] or "fill"),
        status=str(row["status"] or "done"),
        outcome=str(row["outcome"] or ""),
        message=str(row["message"] or ""),
        title=str(row["title"] or ""),
        company=str(row["company"] or ""),
        variant=str(row["variant"] or ""),
        market=str(row["market"] or ""),
        steps=list(data.get("steps") or []),
        filled=list(data.get("filled") or []),
        empty_answers=list(data.get("empty_answers") or []),
        answered=[tuple(pair) for pair in (data.get("answered") or []) if len(pair) == 2],
        review=[tuple(pair) for pair in (data.get("review") or []) if len(pair) == 2],
        required_left=list(data.get("required_left") or []),
        notes=list(data.get("notes") or []),
        screenshot=str(row["screenshot"] or ""),
        trace=str(row["trace"] or ""),
        submitted=bool(row["submitted"]),
        error=str(row["error"] or ""),
        started=float(row["started_at"] or 0.0),
        finished=float(row["finished_at"]) if row["finished_at"] is not None else None,
        lines=list(data.get("lines") or []),
    )


def recover_orphaned(store: Path) -> int:
    """Mark any active runs left behind by a previous server process as interrupted."""
    with _LOCK:
        live_ids = set(_RUNS.keys())
    with db.connect(store) as connection:
        rows = connection.execute(
            "SELECT id FROM runs WHERE status IN ('queued', 'running', 'waiting')"
        ).fetchall()
        orphans = [str(row["id"]) for row in rows if str(row["id"]) not in live_ids]
        if not orphans:
            return 0
        now_ts = time.time()
        for run_id in orphans:
            connection.execute(
                """
                UPDATE runs
                SET status = 'interrupted',
                    outcome = 'interrupted',
                    message = 'interrupted by server restart',
                    finished_at = COALESCE(finished_at, ?)
                WHERE id = ?
                """,
                (now_ts, run_id),
            )
    return len(orphans)


def get(run_id: str, *, store: Path | None = None) -> Run | None:
    if not run_id:
        return None
    with _LOCK:
        found = _RUNS.get(run_id)
    if found is not None or store is None:
        return found
    try:
        with db.connect(store) as connection:
            row = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row) if row is not None else None
    except Exception:  # noqa: BLE001
        return None


def latest_for(store: Path, job_id: int, *, kind: str = "") -> Run | None:
    """Most recent run for a job, from memory if active else from SQLite."""
    active = active_for(job_id)
    if active is not None:
        return active
    sql = "SELECT * FROM runs WHERE job_id = ?"
    params: list = [job_id]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY started_at DESC LIMIT 1"
    try:
        with db.connect(store) as connection:
            row = connection.execute(sql, params).fetchone()
        return _row_to_run(row) if row is not None else None
    except Exception:  # noqa: BLE001
        return None


def latest_by_job(store: Path) -> dict[int, Run]:
    """Map every job_id with fill history to its latest Run."""
    result: dict[int, Run] = {}
    try:
        with db.connect(store) as connection:
            rows = connection.execute(
                """
                SELECT r.* FROM runs r
                JOIN (
                    SELECT job_id, MAX(started_at) AS latest
                    FROM runs
                    WHERE kind = 'fill' AND job_id > 0
                    GROUP BY job_id
                ) m ON r.job_id = m.job_id AND r.started_at = m.latest
                WHERE r.kind = 'fill'
                """
            ).fetchall()
        for row in rows:
            run = _row_to_run(row)
            result[run.job_id] = run
    except Exception:  # noqa: BLE001
        pass
    with _LOCK:
        for run in _RUNS.values():
            if run.kind == "fill" and run.job_id > 0:
                existing = result.get(run.job_id)
                if existing is None or run.started >= existing.started:
                    result[run.job_id] = run
    return result


def active_for(job_id: int) -> Run | None:
    with _LOCK:
        for run in _RUNS.values():
            if run.job_id == job_id and run.active:
                return run
    return None


def active_discovery() -> Run | None:
    with _LOCK:
        return next(
            (run for run in _RUNS.values() if run.kind == "discovery" and run.active),
            None,
        )


def recent(limit: int = 20) -> list[Run]:
    with _LOCK:
        return sorted(_RUNS.values(), key=lambda run: run.started, reverse=True)[:limit]


def start_fill(
    store: Path,
    config: dict,
    job_id: int,
    *,
    root: Path,
    advance: bool = False,
    submit: bool = False,
    hold: bool = True,
    ats: str = "",
) -> Run:
    """Prepare the pack, then fill the form in a background thread.

    Preparing first is deliberate: the pack is what a human reads while the
    browser is open, and it records a draft even if the form itself fails.
    """
    with _LOCK:
        running = next(
            (run for run in _RUNS.values() if run.job_id == job_id and run.active), None
        )
        if running is not None:
            return running
        run = Run(id=uuid.uuid4().hex[:10], job_id=job_id)
        _RUNS[run.id] = run

    # Classify before anything expensive happens. An aggregator listing is not a
    # form, and a closed advert is not a form: saying so immediately is the
    # difference between a named outcome and "no filler for this site".
    from . import resolve

    with db.connect(store) as connection:
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is not None and not ats:
        url = db.effective_url(row)
        closed = bool(row["closed"]) if "closed" in row.keys() else False
        classified = resolve.classify(url, closed=closed)
        if classified.category in ("closed", "aggregator", "account_board"):
            outcomes = {
                "closed": "closed",
                "aggregator": "aggregator hand-off required",
                "account_board": f"needs account on {classified.board or classified.host}",
            }
            run.status = "failed"
            run.outcome = outcomes[classified.category]
            run.error = f"{classified.reason} {classified.next_action}".strip()
            run.message = run.error
            run.finished = time.time()
            save_run(store, run)
            return run

    save_run(store, run)
    thread = threading.Thread(
        target=_fill_worker,
        args=(run, store, config, root),
        kwargs={"advance": advance, "submit": submit, "hold": hold, "ats": ats},
        name=f"fill-{job_id}",
        daemon=True,
    )
    thread.start()
    return run


def start_discovery(
    store: Path,
    config: dict,
    firms_path: Path,
    *,
    only: str = "",
    ats: str = "",
    max_detail: int = 25,
) -> Run:
    """Read the boards again, in the background, and keep the log.

    Discovery is minutes long and mostly waiting on other people's servers, so a
    request thread is the wrong place for it. One run at a time: two crawls of
    the same boards is how a rate limit becomes a block.
    """
    with _LOCK:
        running = next(
            (run for run in _RUNS.values() if run.kind == "discovery" and run.active), None
        )
        if running is not None:
            return running
        run = Run(id=uuid.uuid4().hex[:10], job_id=0, kind="discovery")
        _RUNS[run.id] = run

    save_run(store, run)
    thread = threading.Thread(
        target=_discovery_worker,
        args=(run, store, config, Path(firms_path)),
        kwargs={"only": only, "ats": ats, "max_detail": max_detail},
        name="discovery",
        daemon=True,
    )
    thread.start()
    return run


def active_session_login(site: str) -> Run | None:
    with _LOCK:
        return next(
            (
                run
                for run in _RUNS.values()
                if run.kind == "session" and run.title == site and run.active
            ),
            None,
        )


def start_session_login(site: str, home: Path, *, store: Path | None = None) -> Run:
    """Open a headed browser so the human can sign in to a board and save cookies."""
    with _LOCK:
        running = next(
            (
                run
                for run in _RUNS.values()
                if run.kind == "session" and run.title == site and run.active
            ),
            None,
        )
        if running is not None:
            return running
        run = Run(id=uuid.uuid4().hex[:10], job_id=0, kind="session", title=site)
        _RUNS[run.id] = run

    save_run(store, run)
    thread = threading.Thread(
        target=_session_worker,
        args=(run, site, home, store),
        name=f"session-{site}",
        daemon=True,
    )
    thread.start()
    return run


def _looks_signed_in(page) -> bool:
    """Whether the page reads as signed in, re-read once after a reload.

    The first read often lands while the login URL is still showing: the site
    redirects to the signed-in page only after the session cookie is in place,
    which can take a moment. A reload plus a short wait turns "saved 16 cookies,
    but the page did not look signed in" into an accurate verdict.
    """
    from . import sessions

    for attempt in range(2):
        try:
            if sessions.looks_signed_in(page.inner_text("body") or ""):
                return True
        except Exception:  # noqa: BLE001
            pass
        if attempt == 0:
            try:
                page.reload(wait_until="domcontentloaded", timeout=20_000)
                page.wait_for_timeout(2_500)
            except Exception:  # noqa: BLE001
                return False
    return False


def _session_worker(run: Run, site: str, home: Path, store: Path | None) -> None:
    import os

    from . import browserbridge, sessions

    if not _claim_bridge(run, store):
        return
    browser = None
    try:
        if site not in sessions.SITES:
            raise ValueError(f"unknown board {site!r}")
        from playwright.sync_api import sync_playwright

        target = sessions.path_for(site, home)
        target.parent.mkdir(parents=True, exist_ok=True)

        run.status = "running"
        run.message = f"starting your browser at {sessions.SITES[site]}"
        save_run(store, run)

        # A real Chrome/Edge, not the bundled Chromium: Reed's sign-in rejects
        # the latter with a Cloudflare 403 and Google's "may not be secure".
        # The dedicated profile on its own port means the everyday browser is
        # never touched, and the window is left open for the next run.
        browserbridge.launch(home, sessions.SITES[site])

        with sync_playwright() as pw:
            browser = browserbridge.attach(pw)
            if browser is None:
                raise browserbridge.BrowserUnavailable(
                    "the browser did not expose a debugging port; close every Chrome/Edge "
                    "window and press Sign in again"
                )
            context, page = browserbridge.open_page(browser, sessions.SITES[site])

            run.status = "waiting"
            run.message = (
                f"sign in to {site} in the browser window that just opened, then press "
                "'Save session' here"
            )
            save_run(store, run)

            run.release.wait(HOLD_SECONDS)
            run.status = "running"
            run.message = f"saving {site} session cookies"
            save_run(store, run)

            host = urlsplit(sessions.SITES[site]).hostname or ""
            run.site_cookies = browserbridge.save_site_state(context, target, host)
            signed_in = _looks_signed_in(page)

        try:
            os.chmod(target, 0o600)
        except OSError:
            pass

        run.status = "done"
        if signed_in:
            run.outcome = "session saved"
            run.message = f"saved {run.site_cookies} cookies for {site}"
        else:
            run.outcome = "session saved (not signed in)"
            run.message = (
                f"saved {run.site_cookies} cookies, but the page did not look signed in. "
                f"Sign in to {site} in that window and press Save session again."
            )
    except Exception as error:  # noqa: BLE001
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        run.status = "failed"
        run.outcome = "blocked"
        run.error = f"{type(error).__name__}: {error}"
        run.message = run.error
    finally:
        _BRIDGE.release()
        run.finished = time.time()
        save_run(store, run)


def pick_destination(urls: list[str], listing: str) -> str:
    """The employer page a human's Apply click produced, out of every open tab.

    Copies of the listing, aggregator hosts, account boards and sign-in pages
    are not destinations. A URL on a board we can fill wins; otherwise the
    first other external http(s) page.
    """
    from . import resolve

    listing_host = urlsplit(listing).netloc.lower()
    fillable: list[str] = []
    boards: list[str] = []
    for url in urls:
        if not url or not url.startswith(("http://", "https://")):
            continue
        host = urlsplit(url).netloc.lower()
        if host == listing_host:
            continue
        if resolve.board_for_host(host):
            boards.append(url)
            continue
        if resolve.looks_like_aggregator(url):
            continue
        lowered = url.lower()
        if any(word in lowered for word in ("/login", "/signin", "/sign-in", "/account", "google.com", "facebook.com")):
            continue
        fillable.append(url)

    for url in fillable:
        if resolve.classify(url).ats:
            return url
    # A hand-off to a board that needs an account is still where the application
    # happens; saving it turns "aggregator" into "needs an account on Reed".
    return fillable[0] if fillable else (boards[0] if boards else "")


def start_resolve(
    store: Path,
    home: Path,
    job_id: int,
    url: str,
) -> Run:
    """Open an aggregator listing in the real browser and capture where Apply goes."""
    with _LOCK:
        running = next(
            (
                run
                for run in _RUNS.values()
                if run.kind == "resolve" and run.job_id == job_id and run.active
            ),
            None,
        )
        if running is not None:
            return running
        run = Run(id=uuid.uuid4().hex[:10], job_id=job_id, kind="resolve")
        _RUNS[run.id] = run

    save_run(store, run)
    thread = threading.Thread(
        target=_resolve_worker,
        args=(run, store, home, url),
        name=f"resolve-{job_id}",
        daemon=True,
    )
    thread.start()
    return run


def _resolve_worker(run: Run, store: Path, home: Path, url: str) -> None:
    from . import browserbridge

    if not _claim_bridge(run, store):
        return
    browser = None
    try:
        run.status = "running"
        run.message = f"opening {url} in your browser"
        save_run(store, run)

        browserbridge.launch(home, url)
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = browserbridge.attach(pw)
            if browser is None:
                raise browserbridge.BrowserUnavailable(
                    "the browser did not expose a debugging port; close every Chrome/Edge "
                    "window and press Resolve again"
                )
            context, page = browserbridge.open_page(browser, url)
            before = {id(item): item.url for item in context.pages}

            run.status = "waiting"
            run.message = (
                "in the browser window: click Apply, let the employer's page open, "
                "then press Capture destination here"
            )
            save_run(store, run)

            run.release.wait(HOLD_SECONDS)
            run.status = "running"
            run.message = "reading the tabs that are open"
            save_run(store, run)

            urls = [
                item.url
                for item in context.pages
                if id(item) not in before or item.url != before[id(item)]
            ]

        destination = pick_destination(urls, url)
        if not destination:
            hosts = sorted({urlsplit(candidate).netloc for candidate in urls if candidate})
            run.status = "failed"
            run.outcome = "destination not captured"
            run.message = (
                "no employer page was open. Click Apply in the browser window first; if it "
                f"stays on the listing, open the employer's page yourself. Tabs seen: {', '.join(hosts) or 'none'}"
            )
            return

        with db.connect(store) as connection:
            db.set_resolved_url(connection, run.job_id, destination)
        run.status = "done"
        run.outcome = "destination captured"
        run.message = destination
    except Exception as error:  # noqa: BLE001
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        run.status = "failed"
        run.outcome = "blocked"
        run.error = f"{type(error).__name__}: {error}"
        run.message = run.error
    finally:
        _BRIDGE.release()
        run.finished = time.time()
        save_run(store, run)


def _discovery_worker(
    run: Run,
    store: Path,
    config: dict,
    firms_path: Path,
    *,
    only: str = "",
    ats: str = "",
    max_detail: int = 25,
) -> None:
    import tomllib

    from . import cv, discover, screening

    try:
        db.init(store)
        if not firms_path.is_file():
            raise FileNotFoundError(f"no firm registry at {firms_path}")
        with firms_path.open("rb") as handle:
            registry = tomllib.load(handle).get("firms", [])
        if not registry:
            raise ValueError(f"{firms_path} has no [[firms]] entries")

        run.status = "running"
        run.message = f"reading {len(registry)} employer boards"
        run.log(run.message)
        save_run(store, run)

        cv_path = config.get("profile", {}).get("cv", "")
        cv_text = ""
        if cv_path and Path(cv_path).is_file():
            if Path(cv_path).suffix.lower() in {".pdf", ".docx"}:
                cv_text = cv.extract(Path(cv_path))[0]
            else:
                cv_text = Path(cv_path).read_text(encoding="utf-8", errors="ignore")

        results = discover.run(
            config,
            registry,
            store=store,
            cv_text=cv_text,
            candidate=screening.candidate_from(config),
            only=only,
            only_ats=ats,
            max_detail=max_detail,
            verbose=False,
            on_progress=run.log,
        )

        saved = sum(result.kept for result in results)
        failed = [result for result in results if result.error]
        run.log(discover.summary(results))
        run.message = f"{saved} new posting{'s' if saved != 1 else ''} in scope"
        if failed:
            run.message += f"; {len(failed)} board{'s' if len(failed) != 1 else ''} failed"
        run.status = "done"
        run.outcome = "done"
    except Exception as error:  # noqa: BLE001 - a crawl may not take the server down
        run.status = "failed"
        run.outcome = "failed"
        run.error = f"{type(error).__name__}: {error}"
        run.message = run.error
        run.log(run.error)
    finally:
        run.finished = time.time()
        save_run(store, run)


def _named_outcome(report) -> str:
    """Every fill run ends in a named outcome, never a vague 'failed'."""
    err = (report.error or "").lower()
    if report.submitted:
        return "submitted"
    if err:
        if "closed" in err or "no longer available" in err or "no form fields found" in err:
            return "closed"
        if "account" in err or "sign in" in err or "locked" in err:
            return "needs account"
        if "captcha" in err or "datadome" in err or "403" in err or "blocked" in err:
            return "blocked"
        return "blocked"
    if report.required_left or report.questions_review or report.empty_answers:
        return "filled (tasks left)"
    return "filled (ready to submit)"


def _fill_worker(run: Run, store: Path, config: dict, root: Path, **options) -> None:
    from . import accounts as accounts_module
    from . import apply as apply_pack
    from . import cv
    from . import fill as form_fill
    from . import mailbox, resolve

    try:
        run.status = "running"
        run.message = "preparing the pack"
        save_run(store, run)

        cv_path = config.get("profile", {}).get("cv", "")
        cv_text = ""
        if cv_path and Path(cv_path).is_file():
            if Path(cv_path).suffix.lower() in {".pdf", ".docx"}:
                cv_text = cv.extract(Path(cv_path))[0]
            else:
                cv_text = Path(cv_path).read_text(encoding="utf-8", errors="ignore")
        apply_pack.prepare(store, root, run.job_id, config, cv_text=cv_text, record_it=True)

        with db.connect(store) as connection:
            pack = apply_pack.build(connection, run.job_id, config, root=root, cv_text=cv_text)
        run.title = pack.job["title"]
        run.company = pack.job["company"]
        run.variant = pack.variant
        run.market = pack.market

        url = db.effective_url(pack.job)
        ats_override = options.get("ats", "")
        closed_flag = bool(pack.job["closed"]) if "closed" in pack.job.keys() else False
        classified = resolve.classify(url, closed=closed_flag, ats_override=ats_override)

        if not ats_override and classified.category in ("closed", "aggregator", "account_board"):
            outcome_map = {
                "closed": "closed",
                "aggregator": "aggregator hand-off required",
                "account_board": f"needs account on {classified.board or classified.host}",
            }
            run.status = "failed"
            run.outcome = outcome_map[classified.category]
            run.error = f"{classified.reason} {classified.next_action}".strip()
            run.message = run.error
            return

        cv_file = root / "output" / pack.cv_path
        values = form_fill.values_from(
            config, cv_path=str(cv_file), org=pack.job["company"], market=pack.market
        )
        run.message = f"opening {url}"
        save_run(store, run)

        home = store.parent
        account = accounts_module.for_url(home, url)
        # With no remembered login, the run may still MAKE the account: it has
        # the email, it can generate a password, and it can read the code from
        # the inbox. That is the "fully auto" path the owner asked for.
        create_account = (
            True if account is None else not accounts_module.session_path(home, account).is_file()
        )

        created: dict[str, str] = {}

        def remember_created(password: str) -> None:
            created["password"] = password

        on_code = None
        if mailbox.available(config):
            started = time.time()

            def fetch_code():
                found = mailbox.latest_code(config, since=started, wait_seconds=120)
                return found.value if found else ""

            on_code = fetch_code

        waiter = None
        if options.get("hold"):
            waiter = lambda page, resume_on_change: _hold(  # noqa: E731 - a thunk
                run, store, page, resume_on_change
            )

        def publish(report) -> None:
            """Put the report on the run before the browser is held.

            Without this the page said "waiting" and nothing else: the reason
            (an account wall, a missing answer) only existed in the worker's
            memory until the human pressed Done.
            """
            _absorb(run, report)
            run.status = "waiting"
            run.message = (
                "browser open: sign in or finish the form there, then press Done here"
            )
            save_run(store, run)

        report = form_fill.run(
            url,
            values,
            ats=ats_override,
            ctx=form_fill.context_for(config, pack),
            submit=bool(options.get("submit")),
            advance=bool(options.get("advance")),
            headless=not options.get("hold"),
            hold=waiter,
            on_report=publish,
            screenshot_dir=root / "output" / "applications" / apply_pack._slug(
                f"{pack.job['company']}-{pack.job['title']}"
            ),
            account=account,
            home=home,
            create_account=create_account,
            on_code=on_code,
            on_created=remember_created,
            mail_config=config,
        )

        if created.get("password"):
            tenant = accounts_module.tenant_from_url(url)
            accounts_module.add(
                home,
                pack.job["company"],
                values.email,
                ats="workday",
                password=created["password"],
                tenant=tenant,
            )
            run.notes = [*run.notes, f"created and remembered the login for {pack.job['company']}"]

        _absorb(run, report)
        run.outcome = _named_outcome(report)
        record_attempt(store, run.job_id, report, variant=pack.variant, market=pack.market)

        if run.outcome == "closed" and "listing has closed" in (report.error or "").lower():
            with db.connect(store) as connection:
                db.mark_closed(connection, run.job_id, True)

        if report.error:
            run.status = "failed"
            run.message = report.error
        else:
            run.status = "done"
            run.message = "submitted" if report.submitted else "filled; nothing sent"
    except Exception as error:  # noqa: BLE001 - a run may not take the server down
        run.status = "failed"
        run.outcome = "blocked"
        run.error = f"{type(error).__name__}: {error}"
        run.message = run.error
    finally:
        run.finished = time.time()
        save_run(store, run)


def _absorb(run: Run, report) -> None:
    """Copy a FillReport onto the run row, field by field."""
    run.steps = list(report.steps)
    run.filled = list(report.filled)
    run.empty_answers = list(report.empty_answers)
    run.answered = list(report.questions_answered)
    run.review = list(report.questions_review)
    run.required_left = list(report.required_left)
    run.notes = list(report.notes)
    run.screenshot = report.screenshot
    run.trace = report.trace_path
    run.submitted = report.submitted
    run.error = report.error


def _page_state(page) -> dict | None:
    """Enough to tell that the human changed the page, and nothing more.

    Field *values* are ignored on purpose: typing a password must not count as
    progress, but the page that appears after signing in must.
    """
    try:
        return page.evaluate(
            """
            () => ({
              url: location.href,
              passwords: Array.from(document.querySelectorAll('input[type=password]'))
                .filter((el) => el.offsetParent !== null).length,
              fields: document.querySelectorAll('input, select, textarea').length,
            })
            """
        )
    except Exception:  # noqa: BLE001
        return None


def _typed_password(page) -> str:
    """What is in the visible password field right now, or ''.

    Only ever used while a run is held for a human sign-in, and handed straight
    to the credential store - never to the run record, the trace or a message.
    """
    try:
        return page.evaluate(
            """
            () => {
              const fields = Array.from(document.querySelectorAll('input[type=password]'))
                .filter((el) => el.offsetParent !== null);
              return fields.length ? (fields[0].value || '') : '';
            }
            """
        ) or ""
    except Exception:  # noqa: BLE001
        return ""


def _remember_login(store: Path, run: Run, tenant: str, password: str) -> str:
    """Store the login the human just made, keyed by the employer's tenant."""
    from . import accounts as accounts_module

    config_path = store.parent / "config.toml"
    email = ""
    try:
        import tomllib

        with config_path.open("rb") as handle:
            config = tomllib.load(handle)
        email = str((config.get("profile") or {}).get("email", ""))
    except Exception:  # noqa: BLE001 - a missing email is not fatal
        email = ""
    with db.connect(store) as connection:
        row = connection.execute(
            "SELECT company FROM jobs WHERE id = ?", (run.job_id,)
        ).fetchone()
    firm = (row["company"] if row else "") or tenant.split(".")[0]
    account = accounts_module.find(store.parent, firm, ats="workday")
    if account is not None and password and accounts_module.has_password(account):
        return firm  # already remembered; never overwrite a working password
    accounts_module.add(
        store.parent,
        firm,
        email or (account.email if account else ""),
        ats="workday",
        password=password or None,
        tenant=tenant,
    )
    return firm


def _hold(
    run: Run,
    store: Path | None = None,
    page=None,
    resume_on_change: bool = False,
    config: dict | None = None,
) -> bool:
    """Keep the browser open until the dashboard says the human is finished.

    Returns True when the run should carry on: with ``resume_on_change`` (a
    sign-in wall), signing in changes the page, and the filler is run again on
    what is now showing. Without it, only the Done button ends the wait, because
    a page that changes after a submit must not be filled a second time.

    While waiting at a sign-in, the password the human types is kept in memory
    and, once the page moves on, stored in the credential store (they asked for
    that; it is never written anywhere else).
    """
    run.status = "waiting"
    run.message = "browser open: finish and submit the application there, then press Done here"
    save_run(store, run)

    start = _page_state(page) if (page is not None and resume_on_change) else None
    typed = ""
    deadline = time.time() + HOLD_SECONDS
    while time.time() < deadline:
        if run.release.wait(0.5):
            break
        if page is not None and start is not None:
            typed = _typed_password(page) or typed
            now = _page_state(page)
            if now is not None and now != start:
                if typed and store is not None:
                    from . import accounts as accounts_module

                    tenant = accounts_module.tenant_from_url(now.get("url", ""))
                    if tenant:
                        firm = _remember_login(store, run, tenant, typed)
                        run.notes = [*run.notes, f"remembered the login for {firm}"]
                run.message = "the page moved; continuing to fill"
                save_run(store, run)
                run.status = "running"
                return True
    run.status = "running"
    run.message = "closing the browser"
    save_run(store, run)
    return False


def record_attempt(store: Path, job_id: int, report, *, variant: str = "", market: str = "") -> None:
    """Write what the run did into the application ledger.

    One row per application attempt: created if the pack did not already record
    one, appended to if it did. ``submitted`` stays False unless the page moved.
    """
    with db.connect(store) as connection:
        row = connection.execute(
            "SELECT id, note FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        stamp = db.now()[:16].replace("T", " ")
        entry = f"{stamp}: filled form ({report.ats}), submitted={bool(report.submitted)}"
        if report.steps:
            entry += f", steps {' -> '.join(report.steps)}"
        if report.screenshot:
            entry += f", screenshot {report.screenshot}"
        if report.trace_path:
            entry += f", trace {report.trace_path}"
        if report.required_left:
            entry += f", still required: {', '.join(report.required_left)[:300]}"

        sent = bool(report.submitted)
        reached = bool(report.filled or report.steps)
        if row is None and reached:
            db.record_application(
                connection,
                job_id=job_id,
                status="draft",
                approval="pending",
                proof_path=report.screenshot or report.trace_path or None,
                note=entry,
                stage="applied" if sent else "draft",
                variant=variant,
                country=market,
            )
        elif row is not None:
            note = (row["note"] or "").strip()
            connection.execute(
                "UPDATE applications SET note = ?, updated_at = ? WHERE id = ?",
                (f"{note}\n{entry}".strip(), db.now(), row["id"]),
            )
            if sent:
                db.set_application_stage(connection, int(row["id"]), "applied")
