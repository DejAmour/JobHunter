"""Follow an aggregator's "Apply" link to the form that actually has to be filled.

A saved job often points at Adzuna or Reed, which is a listing and not a form.
Filling used to stop there with "no filler for this site", which is true and
useless. This opens the listing, follows the hand-off, and comes back with one
of three facts: the listing has closed, the application happens on a site we can
name, or we could not find the link.

Only used for hosts known to be aggregators. An employer's own page is opened
directly by the filler; nothing here second-guesses it.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

#: Hosts whose listing is a hand-off rather than an application form.
AGGREGATORS = (
    "adzuna.",
    "reed.co.uk",
    "indeed.",
    "jooble.",
    "jobijoba.",
    "totaljobs.com",
    "cv-library.co.uk",
    "glassdoor.",
    "efinancialcareers.",
    "linkedin.com/jobs",
)

#: What a closed listing looks like, in the site's own words.
CLOSED = re.compile(
    r"no longer available|no longer accepting|job (?:has )?expired|"
    r"this (?:job|position|vacancy) (?:is )?closed|position has been filled",
    re.I,
)

#: The control that hands off to the application.
APPLY = re.compile(
    r"^(?:apply(?: now)?|apply for (?:this )?(?:job|position|role)|"
    r"i'?m interested|view (?:the )?job|continue to application)$",
    re.I,
)


@dataclass
class Resolution:
    url: str = ""
    final_url: str = ""
    closed: bool = False
    note: str = ""
    title: str = ""

    @property
    def host(self) -> str:
        return urlsplit(self.final_url).netloc.lower()

    @property
    def moved(self) -> bool:
        """Did the Apply control actually go somewhere else?"""
        return bool(self.final_url) and self.final_url != self.url


#: Boards whose Apply button opens their own account-gated application rather
#: than the employer's form. Naming the reason is more useful than "no filler".
ACCOUNT_BOARDS = {
    "reed.co.uk": "Reed runs applications behind a Reed account",
    "indeed.": "Indeed applies through an Indeed account",
    "linkedin.com": "LinkedIn applies through your LinkedIn profile",
    "totaljobs.com": "Totaljobs runs applications behind its own account",
    "seek.com.au": "SEEK applies through a SEEK account",
    "efinancialcareers.": "eFinancialCareers applies through an eFinancialCareers account",
    "viewjobs.com.au": "ViewJobs keeps its apply form behind a ViewJobs sign-in",
}

#: Map host markers to short board slugs matching ``sessions.SITES``.
BOARD_HOSTS: tuple[tuple[str, str], ...] = (
    ("reed", "reed.co.uk"),
    ("indeed", "indeed."),
    ("linkedin", "linkedin.com"),
    ("totaljobs", "totaljobs.com"),
    ("seek", "seek.com.au"),
    ("efinancialcareers", "efinancialcareers."),
    ("viewjobs", "viewjobs.com.au"),
)

#: Known ATS hosts that are detected even when no automated filler exists yet.
EXTRA_ATS_HOSTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("oracle", ("oraclecloud.com",)),
)

#: Automated fillers that are actually implemented and ready to run.
SUPPORTED_FILLERS = frozenset({"greenhouse", "lever", "workable", "ashby", "workday"})

#: Known ATSs that require an account per employer tenant.
ACCOUNT_ATS = frozenset({"workday"})

#: Honest one-sentence notes for known ATSs that do not have a filler yet.
UNSUPPORTED_ATS_NOTES = {
    "oracle": (
        "Oracle HCM has no automated filler yet.",
        "Open the posting and apply manually using the prepared pack.",
    ),
    "smartrecruiters": (
        "SmartRecruiters sits behind a DataDome challenge and has no automated filler yet.",
        "Open the posting in your browser and apply manually using the prepared pack.",
    ),
}


@dataclass(frozen=True)
class Classification:
    """Pre-run verdict for a job URL so Fill never yields an unclassified error."""

    category: str  # known_ats | account_board | aggregator | closed | unknown
    url: str
    host: str = ""
    ats: str = ""
    board: str = ""
    can_fill: bool = False
    needs_account: bool = False
    reason: str = ""
    next_action: str = ""


def board_for_host(host: str) -> str:
    lowered = (host or "").lower()
    for board, marker in BOARD_HOSTS:
        if marker in lowered:
            return board
    return ""


def account_board_note(host: str) -> str:
    for marker, note in ACCOUNT_BOARDS.items():
        if marker in (host or ""):
            return note
    return ""


def looks_like_aggregator(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in AGGREGATORS)


def _detect_any_ats(url: str) -> str:
    from . import fill as form_fill

    detected = form_fill.detect_ats(url)
    if detected:
        return detected
    lowered = (url or "").lower()
    for name, hosts in EXTRA_ATS_HOSTS:
        if any(host in lowered for host in hosts):
            return name
    return ""


def classify(
    url: str,
    *,
    resolved_url: str = "",
    closed: bool = False,
    ats_override: str = "",
) -> Classification:
    """Classify a job URL before any browser run starts.

    Uses ``resolved_url`` when the human has already pasted the real employer
    destination for an aggregator listing, while leaving the original ``url``
    untouched for deduplication.
    """
    target = (resolved_url or "").strip() or (url or "").strip()
    host = urlsplit(target).netloc.lower()

    if closed:
        return Classification(
            category="closed",
            url=target,
            host=host,
            reason="This posting is marked closed.",
            next_action="Exclude it or look for a newer listing on the employer's board.",
        )

    if not target.startswith("http"):
        return Classification(
            category="unknown",
            url=target,
            host=host,
            reason="This posting has no web address to open.",
            next_action="Find the role on the employer's site and paste its URL below.",
        )

    ats = (ats_override or "").strip().lower() or _detect_any_ats(target)
    if ats:
        if ats in SUPPORTED_FILLERS:
            needs_account = ats in ACCOUNT_ATS
            reason = (
                f"{ats.title()} form — requires a per-employer account."
                if needs_account
                else f"Supported {ats.title()} form."
            )
            return Classification(
                category="known_ats",
                url=target,
                host=host,
                ats=ats,
                can_fill=True,
                needs_account=needs_account,
                reason=reason,
                next_action="Fill the form and review in the held browser.",
            )
        reason, next_action = UNSUPPORTED_ATS_NOTES.get(
            ats,
            (
                f"{ats.title()} has no automated filler yet.",
                "Apply manually with the prepared pack, or try the generic filler.",
            ),
        )
        return Classification(
            category="known_ats",
            url=target,
            host=host,
            ats=ats,
            can_fill=False,
            needs_account=False,
            reason=reason,
            next_action=next_action,
        )

    board = board_for_host(host)
    if board:
        note = account_board_note(host) or f"{board.title()} requires signing in."
        return Classification(
            category="account_board",
            url=target,
            host=host,
            board=board,
            can_fill=False,
            needs_account=True,
            reason=f"{note}.",
            next_action=f"Sign in to {board.title()} or open the listing in your browser; paste the employer URL if it redirects out.",
        )

    if looks_like_aggregator(target):
        return Classification(
            category="aggregator",
            url=target,
            host=host,
            can_fill=False,
            needs_account=False,
            reason=f"{host or 'This site'} is an aggregator listing, not the employer's application form (and often blocks automated browsers).",
            next_action="Open the listing in your browser, click Apply, and paste the employer URL below.",
        )

    return Classification(
        category="unknown",
        url=target,
        host=host,
        can_fill=False,
        needs_account=False,
        reason=f"Direct portal at {host or 'an unknown host'} with no dedicated filler.",
        next_action="Apply manually using the prepared pack, or try the generic filler in a held browser.",
    )


def coverage_bucket(
    classification: Classification,
    *,
    has_account: bool = False,
    has_session: bool = False,
) -> str:
    """Map a URL classification to one of the five Coverage Report buckets."""
    if classification.category == "closed":
        return "closed"
    if classification.category == "aggregator":
        return "aggregator-only"
    if classification.category == "account_board":
        return "needs-account"
    if classification.category == "known_ats":
        if not classification.can_fill:
            return "unknown"
        if classification.needs_account and not (has_account or has_session):
            return "needs-account"
        return "can-fill-now"
    return "unknown"


def resolve(url: str, *, headless: bool = True, timeout_ms: int = 45_000, wait_ms: int = 2_000) -> Resolution:
    """Open a listing and follow its Apply control. Never raises."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - environment dependent
        return Resolution(url=url, note="playwright is not installed")

    outcome = Resolution(url=url)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=headless)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1440, "height": 1100},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(wait_ms)
            outcome.title = page.title()

            text = ""
            try:
                text = page.inner_text("body") or ""
            except Exception:  # noqa: BLE001
                pass
            if CLOSED.search(text):
                outcome.closed = True
                outcome.note = "the listing says the job is no longer available"
                context.close()
                browser.close()
                return outcome

            control = _apply_control(page)
            if control is None:
                outcome.note = "no Apply control on the listing"
                outcome.final_url = page.url
                context.close()
                browser.close()
                return outcome

            before = set(context.pages)
            try:
                control.click(timeout=5_000)
            except Exception:  # noqa: BLE001 - an overlay may swallow it
                href = control.get_attribute("href") or ""
                if href:
                    page.goto(
                        page.evaluate("(href) => new URL(href, location.href).href", href),
                        wait_until="domcontentloaded",
                        timeout=timeout_ms,
                    )
            page.wait_for_timeout(wait_ms)

            # A hand-off often opens a new tab; the application is in whichever
            # page is now showing it.
            opened = [candidate for candidate in context.pages if candidate not in before]
            if opened:
                page = opened[-1]
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(1_000)

            outcome.final_url = page.url
            try:
                outcome.title = page.title()
            except Exception:  # noqa: BLE001
                pass
            if outcome.final_url == url:
                outcome.note = "the Apply control did not lead anywhere"
            elif CLOSED.search(_body_text(page)):
                outcome.closed = True
                outcome.note = "the destination says the job is no longer available"
            else:
                outcome.note = f"followed Apply to {outcome.host or 'the next page'}"
            context.close()
            browser.close()
    except Exception as error:  # noqa: BLE001 - resolution is best effort
        outcome.note = f"{type(error).__name__}: {error}"[:200]
    return outcome


def landing(url: str, *, headless: bool = True, timeout_ms: int = 45_000) -> str:
    """Where a URL ends up, without clicking anything.

    Short links (``grnh.se``, appcast, tracking domains) hide which board they
    belong to; the board is only visible after the redirect.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - environment dependent
        return url
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=headless)
            page = browser.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            final = page.url
            browser.close()
            return final
    except Exception:  # noqa: BLE001 - a link we cannot follow is not an error here
        return url


def _apply_control(page):
    """The most likely hand-off control: a link before a button, first visible."""
    for selector in ("a", "button", "[role='button']", "input[type='submit']"):
        try:
            candidates = page.query_selector_all(selector)
        except Exception:  # noqa: BLE001
            continue
        for element in candidates:
            try:
                text = (element.inner_text() or element.get_attribute("value") or "").strip()
                if not APPLY.match(text):
                    continue
                box = element.bounding_box()
                if box is None or box["width"] == 0:
                    continue
            except Exception:  # noqa: BLE001
                continue
            return element
    return None


def _body_text(page) -> str:
    try:
        return page.inner_text("body") or ""
    except Exception:  # noqa: BLE001
        return ""
