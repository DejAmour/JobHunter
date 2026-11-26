"""Capture a signed-in browser session, without ever seeing the password.

Some steps need you to be you: Indeed Easy Apply, LinkedIn, Workday accounts.
Rather than take a password, this opens a normal browser window, lets you sign in
yourself, and saves the resulting storage state — cookies and local storage — to
a file only this user can read.

    python -m jobhunter login --site indeed

Nothing here types a credential, and nothing stores one.
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urlsplit

SITES = {
    "indeed": "https://uk.indeed.com",
    "linkedin": "https://www.linkedin.com/login",
    "reed": "https://www.reed.co.uk/account/signin",
    "totaljobs": "https://www.totaljobs.com/account/signin",
    "seek": "https://www.seek.com.au/oauth/login",
    "efinancialcareers": "https://www.efinancialcareers.co.uk/login",
    "viewjobs": "https://www.viewjobs.com.au/login",
}


def status_all(home: Path) -> list[dict]:
    """Whether each known board has a saved browser session and when it was captured."""
    rows = []
    for site, url in SITES.items():
        path = path_for(site, home)
        exists = path.is_file()
        updated = ""
        if exists:
            from datetime import UTC, datetime

            updated = datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime("%Y-%m-%d %H:%M UTC")
        rows.append({"site": site, "url": url, "saved": exists, "updated": updated})
    return rows

# A locked account is not a wrong password. Retrying turns a five-minute reset
# into a support ticket, so the first time the page says one of these, stop.
LOCK_WORDS = (
    "account locked",
    "account has been locked",
    "account is locked",
    "account disabled",
    "account has been disabled",
    "account suspended",
    "temporarily locked",
)


def locked_text(text: str) -> bool:
    """Does this page text say the account is locked rather than wrong?"""
    lowered = (text or "").lower()
    return any(word in lowered for word in LOCK_WORDS)


#: What a signed-in board page says. Used after a session capture so "saved"
#: cannot quietly mean "saved the sign-in page's cookies".
SIGNED_IN_WORDS = (
    "sign out",
    "log out",
    "my account",
    "my reed",
    "my profile",
    "signed in as",
    "your applications",
)


def looks_signed_in(text: str) -> bool:
    lowered = (text or "").lower()
    return any(word in lowered for word in SIGNED_IN_WORDS)


def page_text(page) -> str:
    try:
        return page.inner_text("body") or ""
    except Exception:  # noqa: BLE001
        return ""


def path_for(site: str, home: Path) -> Path:
    return home / "sessions" / f"{site}.json"


def login(site: str, home: Path) -> int:
    if site not in SITES:
        print(f"unknown site {site!r}; choose from {', '.join(SITES)}")
        return 2

    from . import browserbridge

    target = path_for(site, home)
    target.parent.mkdir(parents=True, exist_ok=True)

    print(f"opening {SITES[site]} in your real Chrome/Edge")
    print("sign in there — the password never passes through this tool.")
    print("when you can see your account, come back here and press Enter.\n")

    try:
        browserbridge.launch(home, SITES[site])
        from playwright.sync_api import sync_playwright
    except browserbridge.BrowserUnavailable as error:
        print(error)
        return 2
    except ImportError:
        print("playwright is not installed: pip install playwright && playwright install chromium")
        return 2

    with sync_playwright() as pw:
        browser = browserbridge.attach(pw)
        if browser is None:
            print("could not attach to the browser; close every Chrome/Edge window and retry")
            return 2
        context, page = browserbridge.open_page(browser, SITES[site])
        try:
            input("press Enter once you are signed in: ")
        except (EOFError, KeyboardInterrupt):
            print("\ncancelled")
            return 1
        host = urlsplit(SITES[site]).hostname or ""
        cookies = browserbridge.save_site_state(context, target, host)
        signed_in = looks_signed_in(page_text(page))

    # Best effort: make the file private to this account.
    try:
        import os

        os.chmod(target, 0o600)
    except OSError:
        pass

    print(f"saved {cookies} cookies to {target}")
    if not signed_in:
        print("warning: the page did not look signed in; sign in, then run this again")
    print("discovery and fills will use it when the file exists.")
    return 0


def login_workday(home: Path, config: dict, account, *, url: str = "", create: bool = False) -> int:
    """Sign in to one employer's Workday tenant and keep the cookies.

    The attended version of what ``fill`` does headless: a real window, the
    password from the Credential Manager, and a pause for anything only a human
    can do — a verification code when no mailbox is configured, or a captcha.
    The saved session makes the next application at that employer one page
    shorter.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed: pip install playwright && playwright install chromium")
        return 2

    from . import accounts as accounts_module
    from . import fill as form_fill
    from . import mailbox

    password = accounts_module.password(account)
    if not password:
        print(f"no password stored for {account.firm}")
        print(f'run `jobhunter account add --firm "{account.firm}"` first')
        return 2

    target = accounts_module.session_path(home, account)
    target.parent.mkdir(parents=True, exist_ok=True)

    from . import evidence as evidence_module

    # Same bargain as `fill`: whatever happens, the run leaves a record — and
    # the password is scrubbed out of it before anything is written.
    trace = evidence_module.new_trace(home, f"login-{account.slug}", secrets=(password,))
    trace_path = None
    announce_trace = False
    outcome = "did not finish"

    on_code = None
    if mailbox.available(config):
        from datetime import datetime

        started = datetime.now()

        def on_code():
            found = mailbox.latest_code(config, since=started, wait_seconds=120)
            return found.value if found else ""

    # Sign in by default. An account can exist without a saved session — the
    # person may have registered by hand, or reset the password after a lock —
    # and a second Create Account attempt on an existing email is exactly the
    # kind of thing that gets an application flagged. The retry below creates
    # when there is genuinely no account.
    create = bool(create)

    print(f"{account.firm}: {account.email}")
    print("creating the account" if create else "signing in")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context(
            locale="en-GB",
            viewport={"width": 1280, "height": 900},
            storage_state=str(target) if target.is_file() else None,
        )
        page = context.new_page()
        trace.attach(context, page)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            trace.note("goto", url)
            page.wait_for_timeout(1500)
            workday = form_fill.Workday()
            workday.start(page)
            trace.note("step", workday.step(page) or "no form detected")
            status = workday.sign_in(
                page, email=account.email, password=password, create=create, on_code=on_code
            )
            print(f"  {status}")
            trace.note("sign_in", status)

            # Locked is a different failure from wrong. Stop immediately.
            if locked_text(page_text(page)):
                status = "account locked"
                outcome = status
                announce_trace = True
                print("  the account is locked, not merely wrong: not retrying")
                print(
                    f'  recover it: `jobhunter account recover --firm "{account.firm}"`'
                )
                page.screenshot(path=str(target.with_suffix(".png")), full_page=True)
                return 1

            # An account may already exist from an earlier attempt, or may not
            # exist at all; that is a door problem, not a failure. Try the other
            # door once rather than making a person guess with --create. A wrong
            # password is not a door problem, so it is not retried.
            if status.startswith("failed: an account already exists"):
                status = workday.sign_in(
                    page, email=account.email, password=password, create=False, on_code=on_code
                )
                print(f"  {status}")
            elif status == "bad-password" or status.startswith("failed: no sign-in"):
                pass
            elif status.startswith("failed:") and create is False:
                print("  no such account here; creating it")
                status = workday.sign_in(
                    page, email=account.email, password=password, create=True, on_code=on_code
                )
                print(f"  {status}")
                if status.startswith("failed: an account already exists"):
                    status = workday.sign_in(
                        page, email=account.email, password=password, create=False, on_code=on_code
                    )
                    print(f"  {status}")

            if status == "code-needed":
                print("\nWorkday wants to verify your email — a code, and sometimes a link.")
                print("Finish it in the browser window; this waits until you are through.")
                try:
                    input("press Enter once you are signed in: ")
                except (EOFError, KeyboardInterrupt):
                    print("\ncancelled")
                    return 1
                status = (
                    "signed-in"
                    if workday.step(page) not in ("create-account", "sign-in")
                    else "still on the account form"
                )

            if status not in ("signed-in", "created"):
                outcome = status
                announce_trace = True
                print(f"  did not get through: {status}")
                if status == "bad-password":
                    print(f'  refresh it: `jobhunter account add --firm "{account.firm}"`')
                print(
                    f'  if it is locked rather than wrong: `jobhunter mail link --firm '
                    f'"{account.firm}" --open`, then set a new password with '
                    f'`jobhunter account add --firm "{account.firm}" --generate`'
                )
                page.screenshot(path=str(target.with_suffix(".png")), full_page=True)
                print(f"  screenshot: {target.with_suffix('.png')}")
                return 1

            tenant = accounts_module.tenant_from_url(page.url)
            if tenant:
                accounts_module.upsert_tenant(home, account.firm, tenant)
            context.storage_state(path=str(target))
            outcome = "signed-in"
            print(f"  session saved: {target.name}")
            print("  the next `fill` at this employer skips the sign-in.")
            return 0
        except Exception as error:  # noqa: BLE001
            # A traceback is useless here: the useful part is the screenshot and
            # the one line Playwright complained about.
            first = (str(error).strip().splitlines() or [""])[0][:220]
            outcome = f"{type(error).__name__}: {first}"
            announce_trace = True
            print(f"\nstopped: {type(error).__name__}: {first}")
            try:
                shot = target.with_suffix(".png")
                page.screenshot(path=str(shot), full_page=True)
                print(f"  screenshot: {shot}")
            except Exception:  # noqa: BLE001
                pass
            return 1
        finally:
            try:
                trace_path = trace.save(page, outcome=outcome)
            except Exception:  # noqa: BLE001
                trace_path = None
            context.close()
            browser.close()
            # Printed here, not after the block: every path out of the `try`
            # returns, so anything below it would never run.
            if trace_path is not None:
                print(f"\n  trace: {trace_path}")
                if announce_trace:
                    for line in trace.summary().splitlines():
                        print(f"  {line}")


def recover_workday(
    home: Path,
    config: dict,
    account,
    *,
    url: str = "",
    wait_seconds: float = 180,
) -> int:
    """Walk a locked or forgotten Workday account back to a working sign-in.

    Semi-automatic on purpose, and the stopping point is deliberate.

    What it does: opens the tenant in a real window, presses *Forgot your
    password*, waits for the reset mail, opens that link in the same window, and
    generates a password meeting the rules the form prints. You paste it twice
    and submit. It then proves the password by signing in with it, and stores it
    only if the sign-in succeeds — so the credential store never holds a guess.

    What it does not do yet: fill the reset form itself. Those selectors have to
    be recorded from a real page first. Six commits went on guessing at Workday's
    account wall, and the reset form is the same class of problem.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed: pip install playwright && playwright install chromium")
        return 2

    from datetime import datetime

    from . import accounts as accounts_module
    from . import evidence as evidence_module
    from . import fill as form_fill
    from . import mailbox

    if not url:
        print("no Workday page to start from; pass --url")
        return 2

    password = accounts_module.generate_password()
    target = accounts_module.session_path(home, account)
    target.parent.mkdir(parents=True, exist_ok=True)
    trace = evidence_module.new_trace(home, f"recover-{account.slug}")
    trace_path = None
    outcome = "did not finish"

    print(f"{account.firm}: {account.email}")
    print("1. opening the tenant and pressing 'Forgot your password'")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context(locale="en-GB", viewport={"width": 1280, "height": 900})
        page = context.new_page()
        trace.attach(context, page)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            workday = form_fill.Workday()
            workday.prepare(page)
            trace.note("step", workday.step(page) or "no form detected")

            forgot = workday._clickable(
                page,
                (
                    "[data-automation-id='forgotPasswordLink']",
                    "a[data-automation-id='forgotPasswordLink']",
                    "button[data-automation-id='forgotPasswordLink']",
                ),
            )
            if forgot is None:
                print("   no 'Forgot your password' link found; click it yourself in the window")
            else:
                form_fill._click(page, forgot)
                page.wait_for_timeout(3000)
                print("   pressed it")

            print(f"2. waiting up to {int(wait_seconds)}s for the reset email")
            found = mailbox.latest_link(
                config,
                since=datetime.now(),
                hints=("workday", account.firm.lower()),
                tenant=account.firm,
                wait_seconds=wait_seconds,
            )
            if found is not None:
                print(f"   email: {found.subject}")
                page.goto(found.url, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(2000)
                print("   opened the link in this window")
            else:
                print("   no link found (has `jobhunter mail setup` been run?)")
                print("   open the email yourself in the window, then press Enter on the form")
                try:
                    input("")
                except (EOFError, KeyboardInterrupt):
                    print("cancelled")
                    return 1

            print()
            print("3. set this password. It is generated, meets the printed rules, and")
            print("   avoids lookalike characters so it can be typed by hand:")
            print()
            print(f"   {password}")
            print()
            print("   type it into both boxes in the window and submit the form.")
            try:
                input("press Enter once the reset has been accepted: ")
            except (EOFError, KeyboardInterrupt):
                print("\ncancelled")
                return 1

            print("4. proving the password by signing in with it")
            status = workday.sign_in(page, email=account.email, password=password, create=False)
            print(f"   {status}")

            if status in ("signed-in", "created"):
                accounts_module.add(
                    home, account.firm, account.email, ats=account.ats, password=password
                )
                context.storage_state(path=str(target))
                outcome = "recovered"
                print("   stored, and the session is saved")
                print("   the next `fill` at this employer skips the sign-in")
                return 0

            outcome = status
            print("   the new password did not sign in, so it was NOT stored")
            print("   the trace below shows what the page said")
            return 1
        except Exception as error:  # noqa: BLE001
            first = (str(error).strip().splitlines() or [""])[0][:220]
            outcome = f"{type(error).__name__}: {first}"
            print(f"\nstopped: {type(error).__name__}: {first}")
            return 1
        finally:
            try:
                trace_path = trace.save(page, outcome=outcome)
            except Exception:  # noqa: BLE001
                trace_path = None
            context.close()
            browser.close()
            if trace_path is not None:
                print(f"\n  trace: {trace_path}")
                for line in trace.summary().splitlines():
                    print(f"  {line}")

