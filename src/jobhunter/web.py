"""The local dashboard.

One process, one SQLite file, bound to 127.0.0.1. Nothing leaves the machine and
there is no login because there is no remote access; if that ever changes, the
bound address changes first.

Deliberately server-rendered with no build step: the point is that in six months
``python -m jobhunter serve`` still works without a node_modules.
"""

from __future__ import annotations

import secrets
import sqlite3
import tomllib
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for

from . import accounts, credentials, cv, db, resolve, runs, screening, sessions

_CV_CACHE: dict[tuple, str] = {}

#: One token per process, embedded in each form and checked on POST. Bound to
#: 127.0.0.1 is not enough on its own: any page you visit can POST to localhost,
#: and one of these forms stores an employer password.
_CSRF = secrets.token_urlsafe(24)


def _candidate(config: dict) -> screening.Candidate:
    return screening.candidate_from(config)


def _cv_text_cached(path: Path) -> str:
    """Extract the CV once per file version; pypdf on every request is wasteful."""
    key = (str(path), path.stat().st_mtime)
    return _CV_CACHE.get(key) if key in _CV_CACHE else _CV_CACHE.setdefault(key, cv.extract(path)[0])

STAGES = ("draft", "applied", "assessment", "interview", "final", "offer", "rejected", "withdrawn")
DECISIONS = ("apply", "ask", "exclude")

# Agencies dominate aggregator results. They are not disqualifying — plenty of UK
# investment hiring runs through them — but they should be visible as such, so a
# "direct employer only" view is one click away. Matched on words that agencies
# put in their own names, plus a list of the ones that keep appearing. "Partners"
# is deliberately absent: Partners Group and Puma Growth Partners are employers.
AGENCY_WORDS = (
    "recruitment", "recruiter", "staffing", "resourcing", "talent",
    "executive search", "search & selection", "search and selection", "consultancy",
)

AGENCY_NAMES = (
    "harnham", "alexander lloyd", "robert walters", "michael page", "page personnel",
    "hays", "robert half", "morgan consulting", "kaizen recruitment", "profusion",
    "fourquarters", "bluefin", "perigon group", "salt search", "cer financial",
    "c james", "tebbutt", "the aquarium", "dash recruitment", "solitaire executive",
    "william buck", "hudson", "lorien", "la fosse", "eames", "durlston",
)


def is_agency(company: str, extra: tuple[str, ...] = ()) -> bool:
    name = f" {company.lower().strip()} "
    if any(word in name for word in (*AGENCY_WORDS, *[e.lower() for e in extra])):
        return True
    return any(known in name for known in AGENCY_NAMES)


@contextmanager
def _connect(store: Path):
    """A connection that is always closed.

    ``with sqlite3.connect(...)`` looks like it closes and does not â€” it commits
    and leaves the handle open, so every request leaked one. Enough leaked read
    transactions and the scraper could no longer write.
    """
    connection = sqlite3.connect(store, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    # Sorting by "listed" needs a comparable date; the raw column keeps the
    # board's own wording ("Posted 8 Days Ago"), so the conversion lives here.
    connection.create_function("listed_date", 2, db.listed_date)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _load_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _alerts_enabled(firms_path: Path) -> bool:
    """Whether the job-alert source is switched on in firms.toml."""
    try:
        with firms_path.open("rb") as handle:
            firms = tomllib.load(handle).get("firms", [])
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return any(
        firm.get("ats") == "alerts" and firm.get("enabled", True) is not False
        for firm in firms
    )


def create_app(store: Path, config_path: Path) -> Flask:
    app = Flask(__name__)
    db.init(store)
    runs.recover_orphaned(store)
    # The fact sheet holds address, salary and start date; the terminal merges
    # it at startup, and the dashboard must too or every fill started from a
    # button is missing those answers.
    from . import facts

    config = facts.merge(_load_config(config_path), store.parent)
    cvs = list(config.get("search", {}).get("cv_variants", []) or [])
    home = store.parent

    # Exposed for tests: the resolved config is the one every route uses, and
    # proving that facts.toml reached it is otherwise impossible from outside.
    app.config["JOBHUNTER_CONFIG"] = config

    def _cutoff_date(days_param: str) -> str:
        """ISO date cutoff for freshness filters ('14', '7', '30', or 'all')."""
        if days_param == "all":
            return ""
        try:
            n = int(days_param)
            if n <= 0:
                return ""
        except ValueError:
            n = 14
        return (datetime.now(UTC).date() - timedelta(days=n)).isoformat()

    def _classify_job(row) -> tuple[resolve.Classification, str]:
        resolved = ""
        closed = False
        try:
            resolved = row["resolved_url"] or ""
        except (KeyError, IndexError):
            pass
        try:
            closed = bool(row["closed"])
        except (KeyError, IndexError):
            pass
        classified = resolve.classify(row["url"] or "", resolved_url=resolved, closed=closed)
        has_account = False
        has_session = False
        if classified.needs_account:
            if classified.category == "known_ats":
                has_account = accounts.for_url(home, classified.url) is not None
            elif classified.category == "account_board" and classified.board:
                has_session = sessions.path_for(classified.board, home).is_file()
        bucket = resolve.coverage_bucket(
            classified, has_account=has_account, has_session=has_session
        )
        return classified, bucket

    @app.context_processor
    def inject() -> dict:
        with _connect(store) as connection:
            ready = connection.execute(
                "SELECT COUNT(1) n FROM jobs WHERE decision = 'apply'"
            ).fetchone()["n"]
            open_apps = connection.execute(
                "SELECT COUNT(1) n FROM applications "
                "WHERE stage NOT IN ('rejected','withdrawn')"
            ).fetchone()["n"]
            total = connection.execute("SELECT COUNT(1) n FROM jobs").fetchone()["n"]
            last = connection.execute("SELECT MAX(discovered_at) t FROM jobs").fetchone()["t"]
        return {
            "stages": STAGES,
            "decisions": DECISIONS,
            "today": datetime.now(UTC).date().isoformat(),
            "ready_count": ready,
            "open_count": open_apps,
            "total_count": total,
            "last_run": last,
            "csrf": _CSRF,
        }

    # --- overview ---------------------------------------------------------

    @app.get("/")
    def overview():
        with _connect(store) as connection:
            counts = {
                row["decision"]: row["n"]
                for row in connection.execute(
                    "SELECT decision, COUNT(*) n FROM jobs GROUP BY decision"
                )
            }
            by_country = {
                row["country"]: row["n"]
                for row in connection.execute(
                    "SELECT country, COUNT(*) n FROM jobs GROUP BY country"
                )
            }
            stages = {
                row["stage"]: row["n"]
                for row in connection.execute(
                    "SELECT stage, COUNT(*) n FROM applications GROUP BY stage"
                )
            }
            upcoming_assessments = connection.execute(
                """
                SELECT a.*, ap.id AS app_id, j.company, j.title
                FROM assessments a
                JOIN applications ap ON ap.id = a.application_id
                JOIN jobs j ON j.id = ap.job_id
                WHERE a.status = 'pending'
                ORDER BY COALESCE(a.due_at, '9999') LIMIT 8
                """
            ).fetchall()
            upcoming_interviews = connection.execute(
                """
                SELECT i.*, ap.id AS app_id, j.company, j.title
                FROM interviews i
                JOIN applications ap ON ap.id = i.application_id
                JOIN jobs j ON j.id = ap.job_id
                WHERE i.status = 'scheduled'
                ORDER BY COALESCE(i.scheduled_at, '9999') LIMIT 8
                """
            ).fetchall()
            recent = connection.execute(
                "SELECT * FROM jobs ORDER BY discovered_at DESC, id DESC LIMIT 12"
            ).fetchall()
            best = connection.execute(
                """
                SELECT * FROM jobs
                ORDER BY CASE decision WHEN 'apply' THEN 0 WHEN 'ask' THEN 1 ELSE 2 END,
                         COALESCE(coverage, -1) DESC,
                         discovered_at DESC
                LIMIT 8
                """
            ).fetchall()
            last_run = connection.execute("SELECT MAX(discovered_at) t FROM jobs").fetchone()["t"]
            outreach = connection.execute(
                """
                SELECT COUNT(*) n,
                       SUM(CASE WHEN dry_run = 0 THEN 1 ELSE 0 END) sent
                FROM outreach
                """
            ).fetchone()
            cvs_count = connection.execute("SELECT COUNT(*) n FROM cv_versions").fetchone()["n"]
            cutoff_14 = _cutoff_date("14")
            apply_recent = connection.execute(
                """
                SELECT * FROM jobs
                WHERE decision = 'apply'
                  AND COALESCE(listed_date(posted_at, discovered_at), substr(discovered_at, 1, 10)) >= ?
                """,
                (cutoff_14,),
            ).fetchall()

        coverage_counts = {
            "can-fill-now": 0,
            "needs-account": 0,
            "aggregator-only": 0,
            "closed": 0,
            "unknown": 0,
        }
        for row in apply_recent:
            _, bucket = _classify_job(row)
            coverage_counts[bucket] = coverage_counts.get(bucket, 0) + 1

        return render_template(
            "overview.html",
            counts=counts,
            by_country=by_country,
            stages=stages,
            assessments=upcoming_assessments,
            interviews=upcoming_interviews,
            recent=recent,
            best=best,
            outreach=outreach,
            cvs_count=cvs_count,
            last_run=last_run,
            coverage_counts=coverage_counts,
            coverage_total=len(apply_recent),
        )

    # --- jobs -------------------------------------------------------------

    @app.get("/jobs")
    def jobs():
        decision = request.args.get("decision", "")
        country = request.args.get("country", "")
        query = request.args.get("q", "").strip()
        senior = request.args.get("senior", "")
        agency = request.args.get("agency", "")
        sort = request.args.get("sort", "")
        kind = request.args.get("kind", "")
        board = request.args.get("board", "")
        days = request.args.get("days", "14")
        if days not in ("7", "14", "30", "all"):
            days = "14"
        page = max(1, int(request.args.get("page", 1) or 1))
        per_page = 75

        where = " WHERE 1 = 1"
        params: list = []
        cutoff = _cutoff_date(days)
        if cutoff:
            where += " AND COALESCE(listed_date(posted_at, discovered_at), substr(discovered_at, 1, 10)) >= ?"
            params.append(cutoff)
        if decision:
            where += " AND decision = ?"
            params.append(decision)
        if country:
            where += " AND country = ?"
            params.append(country)
        if query:
            where += " AND (title LIKE ? OR company LIKE ?)"
            params += [f"%{query}%", f"%{query}%"]
        if senior == "hide":
            where += " AND seniority = ''"
        if kind == "early":
            # Graduate schemes, internships, placements, spring weeks. Trackr
            # is a programmes tracker, so everything from it counts even when
            # the programme is called "2027 Analyst Programme".
            where += (
                " AND (lower(title) LIKE '%intern%' OR lower(title) LIKE '%graduate%'"
                " OR lower(title) LIKE '%placement%' OR lower(title) LIKE '%spring week%'"
                " OR lower(title) LIKE '%summer analyst%' OR lower(title) LIKE '%trainee%'"
                " OR source LIKE 'trackr%')"
            )
        elif kind == "internship":
            where += (
                " AND (lower(title) LIKE '%intern%' OR lower(title) LIKE '%placement%'"
                " OR lower(title) LIKE '%spring week%' OR lower(title) LIKE '%summer analyst%')"
            )
        elif kind == "graduate":
            where += " AND (lower(title) LIKE '%graduate%' OR source LIKE 'trackr%')"
        if board:
            where += " AND source LIKE ?"
            params.append(f"{board}%")
        if agency == "hide":
            # Filtered in Python because the agency rule is a word list, not a column.
            pass

        # "Listed" is the posting's own date, which is what "newest" means to a
        # person reading a job ad; "found" is when discovery first saw it. They
        # differ: a role found today may have been listed three weeks ago.
        ORDERS = {
            "best": (
                " ORDER BY CASE decision WHEN 'apply' THEN 0 WHEN 'ask' THEN 1 ELSE 2 END,"
                " coverage DESC NULLS LAST,"
                " listed_date(posted_at, discovered_at) DESC NULLS LAST, company, title"
            ),
            "newest": (
                " ORDER BY listed_date(posted_at, discovered_at) DESC NULLS LAST,"
                " discovered_at DESC, id DESC"
            ),
            "oldest": (
                " ORDER BY listed_date(posted_at, discovered_at) ASC NULLS LAST,"
                " discovered_at ASC, id ASC"
            ),
            "found": " ORDER BY discovered_at DESC, id DESC",
            "company": " ORDER BY company COLLATE NOCASE ASC, title COLLATE NOCASE ASC",
        }
        if not sort or sort not in ORDERS:
            sort = "best"
        # An explicit "newest" sort keeps its own order; otherwise apply-first,
        # then best coverage, then newest is the default reading order.
        order = ORDERS[sort] if sort != "best" else ORDERS["best"]
        if not request.args.get("sort"):
            sort = ""

        with _connect(store) as connection:
            total = connection.execute(f"SELECT COUNT(1) n FROM jobs{where}", params).fetchone()["n"]
            rows = connection.execute(
                f"SELECT * FROM jobs{where}{order} LIMIT ? OFFSET ?",
                [*params, per_page, (page - 1) * per_page],
            ).fetchall()
            applied = {row["job_id"] for row in connection.execute("SELECT job_id FROM applications")}
            boards = [
                row["family"]
                for row in connection.execute(
                    "SELECT DISTINCT substr(source, 1, instr(source || ':', ':') - 1) family"
                    " FROM jobs ORDER BY family"
                )
            ]

        if agency == "hide":
            rows = [row for row in rows if not is_agency(row["company"])]

        pages = max(1, (total + per_page - 1) // per_page)
        from . import runs

        discovery = runs.get(request.args.get("run", "")) or runs.active_discovery()
        return render_template(
            "jobs.html", jobs=rows, decision=decision, country=country, query=query,
            senior=senior, agency=agency, applied=applied, page=page, pages=pages, total=total,
            first=(page - 1) * per_page + 1, last=min(page * per_page, total),
            is_agency=is_agency, sort=sort, discovery=discovery, days=days,
            kind=kind, board=board, boards=boards,
        )

    @app.get("/jobs/<int:job_id>")
    def job(job_id: int):
        with _connect(store) as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                abort(404)
            application = connection.execute(
                "SELECT * FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
            ).fetchone()
            variants = connection.execute(
                "SELECT * FROM cv_versions ORDER BY label, market"
            ).fetchall()

        # Re-run the screen so the page can show its working, not just a verdict.
        report = None
        cv_path = Path(config.get("profile", {}).get("cv", ""))
        if row["description"] and cv_path.is_file():
            try:
                report = screening.screen(
                    row["description"], _cv_text_cached(cv_path), _candidate(config)
                )
            except Exception:
                report = None

        missing = [item.lstrip("• ").strip() for item in (report.missing if report else ())]

        from . import runs

        run = runs.get(request.args.get("run", ""), store=store) or runs.latest_for(store, job_id)
        classified, bucket = _classify_job(row)
        has_board_session = bool(
            classified.board and sessions.path_for(classified.board, home).is_file()
        )
        session_run = runs.get(request.args.get("session_run", ""), store=store)

        return render_template(
            "job.html",
            job=row,
            application=application,
            variants=variants,
            variants_config=cvs,
            report=report,
            missing=missing,
            agency=is_agency(row["company"]),
            run=run,
            can_fill=bool(db.effective_url(row).startswith("http")),
            classification=classified,
            bucket=bucket,
            session_present=has_board_session,
            session_run=session_run,
            effective_url=db.effective_url(row),
            destination_rejected=request.args.get("destination") == "rejected",
        )

    @app.post("/jobs/<int:job_id>/decision")
    def set_decision(job_id: int):
        decision = request.form.get("decision", "")
        if decision not in DECISIONS:
            abort(400)
        with _connect(store) as connection:
            connection.execute("UPDATE jobs SET decision = ? WHERE id = ?", (decision, job_id))
        return redirect(request.form.get("next") or url_for("job", job_id=job_id))

    @app.post("/jobs/<int:job_id>/note")
    def set_note(job_id: int):
        note = request.form.get("notes", "")[:2000]
        with _connect(store) as connection:
            connection.execute("UPDATE jobs SET notes = ? WHERE id = ?", (note, job_id))
        return redirect(url_for("job", job_id=job_id))

    @app.post("/jobs/<int:job_id>/fill")
    def start_fill(job_id: int):
        """Start a browser run and send the page to its progress panel."""
        from . import runs

        with _connect(store) as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            abort(404)

        ats_override = request.form.get("ats", "").strip().lower()
        if ats_override and ats_override not in (resolve.SUPPORTED_FILLERS | {"generic"}):
            ats_override = ""

        run = runs.start_fill(
            store,
            config,
            job_id,
            root=Path(__file__).resolve().parents[2],
            advance=request.form.get("advance") == "1",
            submit=request.form.get("submit") == "1",
            hold=request.form.get("hold") == "1",
            ats=ats_override,
        )
        return redirect(url_for("job", job_id=job_id, run=run.id))

    @app.post("/jobs/<int:job_id>/resolve")
    def resolve_destination(job_id: int):
        """Save the employer URL a human found by following an aggregator listing."""
        destination = (request.form.get("resolved_url") or "").strip()
        if destination and not destination.startswith(("http://", "https://")):
            abort(400)
        with _connect(store) as connection:
            row = connection.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                abort(404)
            if not destination:
                connection.execute("UPDATE jobs SET resolved_url = '' WHERE id = ?", (job_id,))
            elif resolve.classify(destination).category == "aggregator":
                # Pasting the listing back is not a destination; it would only hide
                # the hand-off behind a link that still has no form.
                return redirect(url_for("job", job_id=job_id, destination="rejected"))
            else:
                db.set_resolved_url(connection, job_id, destination)
        return redirect(url_for("job", job_id=job_id))

    @app.post("/jobs/<int:job_id>/resolve-browser")
    def resolve_in_browser(job_id: int):
        """Open the listing in the real browser and capture the employer tab."""
        with _connect(store) as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            abort(404)
        run = runs.start_resolve(store, home, job_id, db.effective_url(row))
        return redirect(url_for("job", job_id=job_id, run=run.id))

    @app.post("/jobs/<int:job_id>/closed")
    def toggle_closed(job_id: int):
        closed = request.form.get("closed") == "1"
        with _connect(store) as connection:
            row = connection.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                abort(404)
            db.mark_closed(connection, job_id, closed)
        return redirect(request.form.get("next") or url_for("job", job_id=job_id))

    @app.get("/coverage")
    def coverage():
        """Every apply job, with what it needs next and what last happened."""
        days = request.args.get("days", "14")
        if days not in ("7", "14", "30", "all"):
            days = "14"
        cutoff = _cutoff_date(days)
        sql = "SELECT * FROM jobs WHERE decision = 'apply'"
        params: list = []
        if cutoff:
            sql += (
                " AND COALESCE(listed_date(posted_at, discovered_at),"
                " substr(discovered_at, 1, 10)) >= ?"
            )
            params.append(cutoff)
        sql += (
            " ORDER BY COALESCE(listed_date(posted_at, discovered_at),"
            " substr(discovered_at, 1, 10)) DESC, coverage DESC NULLS LAST, id DESC"
        )

        with _connect(store) as connection:
            rows = connection.execute(sql, params).fetchall()
            applied = {
                row["job_id"] for row in connection.execute("SELECT job_id FROM applications")
            }

        latest_runs = runs.latest_by_job(store)
        groups: dict[str, list[dict]] = {
            "can-fill-now": [],
            "needs-account": [],
            "aggregator-only": [],
            "closed": [],
            "unknown": [],
        }
        for row in rows:
            classified, bucket = _classify_job(row)
            groups.setdefault(bucket, []).append(
                {
                    "job": row,
                    "classification": classified,
                    "run": latest_runs.get(int(row["id"])),
                    "applied": int(row["id"]) in applied,
                }
            )

        return render_template(
            "coverage.html",
            groups=groups,
            days=days,
            total=len(rows),
            sessions_status=sessions.status_all(home),
            active_sessions=[run for run in runs.recent(20) if run.kind == "session"],
        )

    @app.post("/sessions/<site>/login")
    def start_session_login(site: str):
        """Open a headed browser so the human can sign in and save cookies."""
        if site not in sessions.SITES:
            abort(404)
        run = runs.start_session_login(site, home, store=store)
        target = request.form.get("next") or url_for("coverage")
        separator = "&" if "?" in target else "?"
        return redirect(f"{target}{separator}session_run={run.id}")

    @app.post("/discover")
    def start_discovery():
        """Re-read every board, in the background, so the page can watch."""
        from . import runs

        firms_path = Path(
            config.get("search", {}).get("firms_path", "")
            or Path(__file__).resolve().parents[2] / "firms.toml"
        )
        run = runs.start_discovery(
            store,
            config,
            firms_path,
            only=request.form.get("only", "").strip(),
            ats=request.form.get("ats", "").strip(),
        )
        return redirect(url_for("jobs", run=run.id))

    @app.get("/runs/<run_id>.json")
    def run_status(run_id: str):
        from . import runs

        run = runs.get(run_id, store=store)
        if run is None:
            abort(404)
        return jsonify(run.as_dict())

    @app.post("/runs/<run_id>/release")
    def run_release(run_id: str):
        """The human is finished with the open browser; let the run close it."""
        from . import runs

        run = runs.get(run_id, store=store)
        if run is None:
            abort(404)
        run.release.set()
        if run.status == "waiting":
            run.status = "running"
            run.message = "saving and closing the browser"
            runs.save_run(store, run)
        return jsonify(run.as_dict())

    @app.get("/runs/<run_id>/screenshot")
    def run_screenshot(run_id: str):
        from . import runs

        run = runs.get(run_id, store=store)
        if run is None or not run.screenshot:
            abort(404)
        return send_file(run.screenshot)

    # --- applications -----------------------------------------------------

    @app.post("/jobs/<int:job_id>/apply")
    def create_application(job_id: int):
        variant = request.form.get("variant", "")
        country = request.form.get("country", "")
        with _connect(store) as connection:
            existing = connection.execute(
                "SELECT id FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
            ).fetchone()
            if existing:
                return redirect(url_for("application", application_id=existing["id"]))
            db.record_application(
                connection,
                job_id=job_id,
                status="draft",
                approval="pending",
                stage="draft",
                variant=variant,
                country=country,
                note=request.form.get("note", ""),
            )
            connection.commit()
        return redirect(url_for("applications"))

    @app.get("/applications")
    def applications():
        stage = request.args.get("stage", "")
        sql = """
            SELECT ap.*, j.company, j.title, j.location, j.url, j.country AS job_country, j.decision
            FROM applications ap JOIN jobs j ON j.id = ap.job_id
        """
        params: list = []
        if stage:
            sql += " WHERE ap.stage = ?"
            params.append(stage)
        sql += " ORDER BY ap.updated_at DESC, ap.id DESC"
        with _connect(store) as connection:
            rows = connection.execute(sql, params).fetchall()
        return render_template("applications.html", applications=rows, stage=stage)

    @app.get("/applications/<int:application_id>")
    def application(application_id: int):
        with _connect(store) as connection:
            row = connection.execute(
                """
                SELECT ap.*, j.company, j.title, j.location, j.url, j.decision, j.coverage,
                       j.country AS job_country, j.description
                FROM applications ap JOIN jobs j ON j.id = ap.job_id
                WHERE ap.id = ?
                """,
                (application_id,),
            ).fetchone()
            if row is None:
                abort(404)
            assessments = connection.execute(
                "SELECT * FROM assessments WHERE application_id = ? ORDER BY COALESCE(due_at, '9999')",
                (application_id,),
            ).fetchall()
            interviews = connection.execute(
                "SELECT * FROM interviews WHERE application_id = ? ORDER BY COALESCE(scheduled_at, '9999')",
                (application_id,),
            ).fetchall()
            messages = connection.execute(
                "SELECT o.*, c.email, c.name FROM outreach o LEFT JOIN contacts c ON c.id = o.contact_id "
                "WHERE o.job_id = ? ORDER BY o.sent_at DESC",
                (row["job_id"],),
            ).fetchall()
            variants = connection.execute("SELECT * FROM cv_versions ORDER BY label, market").fetchall()
        return render_template(
            "application.html",
            application=row,
            assessments=assessments,
            interviews=interviews,
            messages=messages,
            variants=variants,
        )

    @app.post("/applications/<int:application_id>/stage")
    def set_stage(application_id: int):
        stage = request.form.get("stage", "")
        if stage not in STAGES:
            abort(400)
        with _connect(store) as connection:
            db.set_application_stage(connection, application_id, stage)
        return redirect(url_for("application", application_id=application_id))

    @app.post("/applications/<int:application_id>/details")
    def set_details(application_id: int):
        with _connect(store) as connection:
            connection.execute(
                "UPDATE applications SET variant = ?, deadline = ?, note = ?, updated_at = ? WHERE id = ?",
                (
                    request.form.get("variant", ""),
                    request.form.get("deadline") or None,
                    request.form.get("note", "")[:4000],
                    db.now(),
                    application_id,
                ),
            )
        return redirect(url_for("application", application_id=application_id))

    @app.post("/applications/<int:application_id>/assessment")
    def add_assessment(application_id: int):
        with _connect(store) as connection:
            db.add_assessment(
                connection,
                application_id=application_id,
                kind=request.form.get("kind", "online"),
                due_at=request.form.get("due_at") or None,
                note=request.form.get("note", ""),
            )
            connection.execute(
                "UPDATE applications SET stage = 'assessment', updated_at = ? WHERE id = ? AND stage IN ('draft','applied')",
                (db.now(), application_id),
            )
        return redirect(url_for("application", application_id=application_id))

    @app.post("/applications/<int:application_id>/interview")
    def add_interview(application_id: int):
        with _connect(store) as connection:
            db.add_interview(
                connection,
                application_id=application_id,
                round=request.form.get("round", "first"),
                scheduled_at=request.form.get("scheduled_at") or None,
                mode=request.form.get("mode", ""),
                note=request.form.get("note", ""),
            )
            connection.execute(
                "UPDATE applications SET stage = 'interview', updated_at = ? WHERE id = ? AND stage IN ('draft','applied','assessment')",
                (db.now(), application_id),
            )
        return redirect(url_for("application", application_id=application_id))

    @app.post("/assessments/<int:assessment_id>/status")
    def assessment_status(assessment_id: int):
        status = request.form.get("status", "pending")
        with _connect(store) as connection:
            connection.execute("UPDATE assessments SET status = ? WHERE id = ?", (status, assessment_id))
            row = connection.execute(
                "SELECT application_id FROM assessments WHERE id = ?", (assessment_id,)
            ).fetchone()
        return redirect(url_for("application", application_id=row["application_id"]))

    @app.post("/interviews/<int:interview_id>/status")
    def interview_status(interview_id: int):
        status = request.form.get("status", "scheduled")
        with _connect(store) as connection:
            connection.execute("UPDATE interviews SET status = ? WHERE id = ?", (status, interview_id))
            row = connection.execute(
                "SELECT application_id FROM interviews WHERE id = ?", (interview_id,)
            ).fetchone()
        return redirect(url_for("application", application_id=row["application_id"]))

    # --- outreach ---------------------------------------------------------

    @app.get("/outreach")
    def outreach():
        with _connect(store) as connection:
            contacts = connection.execute(
                "SELECT * FROM contacts ORDER BY verified DESC, company, email"
            ).fetchall()
            messages = connection.execute(
                """
                SELECT o.*, c.email, c.name, c.company, j.title AS job_title
                FROM outreach o
                LEFT JOIN contacts c ON c.id = o.contact_id
                LEFT JOIN jobs j ON j.id = o.job_id
                ORDER BY o.sent_at DESC LIMIT 100
                """
            ).fetchall()
            per_domain = connection.execute(
                """
                SELECT lower(substr(c.email, instr(c.email, '@') + 1)) AS domain, COUNT(*) n
                FROM outreach o JOIN contacts c ON c.id = o.contact_id
                WHERE o.dry_run = 0 AND substr(o.sent_at, 1, 10) = substr(?, 1, 10)
                GROUP BY domain ORDER BY n DESC
                """,
                (db.now(),),
            ).fetchall()
        return render_template(
            "outreach.html", contacts=contacts, messages=messages, per_domain=per_domain
        )

    # --- CV library -------------------------------------------------------

    @app.get("/cvs")
    def cvs_page():
        with _connect(store) as connection:
            rows = connection.execute(
                "SELECT * FROM cv_versions ORDER BY label, market"
            ).fetchall()
        with _connect(store) as connection:
            used = {
                row["variant"]: row["n"]
                for row in connection.execute(
                    "SELECT variant, COUNT(*) n FROM applications WHERE variant <> '' GROUP BY variant"
                )
            }
        return render_template("cvs.html", cvs=rows, used=used)

    @app.post("/cvs/scan")
    def scan_cvs():
        """Re-read the built PDFs so page count and parse score are not stale."""
        out_dir = Path(config.get("profile", {}).get("cv", "")).parent
        terms = tuple(config.get("search", {}).get("terms", []))
        with _connect(store) as connection:
            for pdf in sorted(out_dir.glob("*.pdf")):
                result = cv.audit(pdf, terms)
                stem = pdf.stem  # "Jed Dahlke CV Risk (AU)"
                market = "au" if stem.endswith("(AU)") else "uk"
                label = stem.replace("(AU)", "").replace("Jed Dahlke CV", "").strip() or "Asset Management"
                pages = result.pages or 0
                db.record_cv(
                    connection,
                    label=label,
                    market=market,
                    path=str(pdf),
                    pages=pages,
                    parse_score=result.confidence,
                )
            connection.commit()
        return redirect(url_for("cvs_page"))

    # --- mail -------------------------------------------------------------

    @app.get("/mail")
    def mail_settings():
        from . import mailbox

        secret = credentials.load(mailbox.SCOPE, mailbox.SLUG)
        check = request.args.get("check", "")
        return render_template(
            "mail.html",
            address=mailbox.address(config),
            host=mailbox.host(config),
            stored=secret is not None,
            check=check,
            alerts_enabled=_alerts_enabled(Path(__file__).resolve().parents[2] / "firms.toml"),
        )

    @app.post("/mail")
    def save_mail():
        from . import mailbox

        if request.form.get("csrf") != _CSRF:
            abort(400)
        address = request.form.get("address", "").strip() or mailbox.address(config)
        app_password = request.form.get("app_password", "").strip()
        if not app_password:
            return redirect(url_for("mail_settings"))
        problem = mailbox.verify(config, mail_address=address, app_password=app_password)
        if problem:
            # A wrong app password is not stored: it would only make the next
            # sign-in attempt fail more confusingly than this message.
            return redirect(url_for("mail_settings", check=f"not saved: {problem}"[:300]))
        mailbox.store_password(address, app_password)
        return redirect(url_for("mail_settings", check="saved and verified"))

    # --- employer accounts ------------------------------------------------

    @app.get("/employers")
    def employers():
        """Who has an account, whether the password is stored, whether a session is.

        The page is the write path for the registry that the fillers read: an
        employer added here is signed in automatically the next time a run at
        that tenant needs it.
        """
        rows = []
        for account in accounts.load(store.parent):
            rows.append(
                {
                    "firm": account.firm,
                    "ats": account.ats,
                    "tenant": account.tenant,
                    "email": account.email,
                    "has_password": accounts.has_password(account),
                    "has_session": accounts.session_path(store.parent, account).is_file(),
                }
            )
        return render_template(
            "employers.html",
            employers=rows,
            email=config.get("profile", {}).get("email", ""),
            added=request.args.get("added", ""),
        )

    @app.post("/employers")
    def add_employer():
        if request.form.get("csrf") != _CSRF:
            abort(400)
        firm = request.form.get("firm", "").strip()
        if not firm:
            abort(400)
        ats = request.form.get("ats", "workday").strip() or "workday"
        tenant = request.form.get("tenant", "").strip()
        careers = request.form.get("url", "").strip()
        if not tenant and careers:
            tenant = accounts.tenant_from_url(careers)
        password = request.form.get("password", "")
        if not password:
            password = accounts.generate_password()
        email = (
            config.get("profile", {}).get("email", "")
            or config.get("answers", {}).get("email", "")
        )
        accounts.add(store.parent, firm, email, ats=ats, password=password, tenant=tenant)
        # Nothing about the password is echoed back, not even its length.
        return redirect(url_for("employers", added=firm))

    return app


def serve(store: Path, config_path: Path, host: str = "127.0.0.1", port: int = 8765) -> int:
    app = create_app(store, config_path)
    print(f"dashboard: http://{host}:{port}  (ctr-c to stop)")
    app.run(host=host, port=port, debug=False, use_reloader=False)
    return 0

