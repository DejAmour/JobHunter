"""Drive the user's real Chrome or Edge, because some sites refuse Playwright's.

Reed's sign-in page answers the bundled Chromium with a Cloudflare 403, and
Google's identity check tells it "this browser or app may not be secure". Those
checks are doing their job: a fresh automation profile is not a browser the
account owner has ever used.

So for the parts that need the account owner — signing in, and following an
aggregator's Apply link — this launches the real browser the human already has,
against a dedicated profile under ``~/.jobhunter/browser-profile``, and attaches
to it over the Chrome DevTools Protocol. The cookies live in that profile; the
tool never types a password.

Attaching is not a workaround for a challenge: it is the difference between
"pretend to be a browser" and "use the browser".
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

PORT = 9223

#: Where Chrome and Edge actually install on Windows, then PATH.
CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)


class BrowserUnavailable(RuntimeError):
    """No real browser could be started or attached to."""


def executable() -> Path | None:
    for candidate in CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            return path
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        for relative in (
            r"Google\Chrome\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
        ):
            path = Path(local) / relative
            if path.is_file():
                return path
    import shutil

    for name in ("chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def profile(home: Path) -> Path:
    return home / "browser-profile"


def endpoint(port: int = PORT) -> str:
    return f"http://127.0.0.1:{port}"


def running(port: int = PORT) -> bool:
    try:
        with urllib.request.urlopen(f"{endpoint(port)}/json/version", timeout=1.5) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001 - not running is the normal answer
        return False


def wait_for_cdp(port: int = PORT, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running(port):
            return True
        time.sleep(0.4)
    return False


def launch(home: Path, url: str = "", port: int = PORT, timeout: float = 30.0) -> bool:
    """Start the real browser on the job-hunting profile and wait for the CDP port."""
    if running(port):
        return True
    exe = executable()
    if exe is None:
        raise BrowserUnavailable(
            "no Chrome or Edge found; install one, or run `jobhunter login --site <board>` "
            "in your own browser and export cookies"
        )
    profile(home).mkdir(parents=True, exist_ok=True)
    arguments = [
        str(exe),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile(home)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        url or "about:blank",
    ]
    try:
        subprocess.Popen(
            arguments,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as error:
        raise BrowserUnavailable(f"could not start {exe.name}: {error}") from error
    return wait_for_cdp(port, timeout)


def attach(playwright, port: int = PORT):
    """Connect Playwright to the running real browser, or None."""
    if not running(port):
        return None
    return playwright.chromium.connect_over_cdp(endpoint(port), timeout=60_000)


def open_page(browser, url: str = ""):
    """A tab for this job, without stealing one the human is already using."""
    context = browser.contexts[0] if browser.contexts else browser.new_context()
    if url:
        for page in context.pages:
            if page.url.split("#")[0] == url:
                return context, page
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        return context, page
    page = context.pages[0] if context.pages else context.new_page()
    return context, page


def root_domain(host: str) -> str:
    """The registrable part of a host, good enough for cookie matching."""
    parts = [part for part in (host or "").lower().split(".") if part]
    if len(parts) <= 2:
        return ".".join(parts)
    # co.uk, com.au and friends: keep three labels.
    if parts[-2] in ("co", "com", "org", "net", "gov", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def site_cookies(context, host: str) -> list[dict]:
    """Only the board's own cookies, never the whole everyday browser."""
    wanted = root_domain(host)
    out = []
    for cookie in context.cookies():
        domain = (cookie.get("domain") or "").lstrip(".").lower()
        if domain == wanted or domain.endswith("." + wanted) or wanted.endswith("." + domain):
            out.append(cookie)
    return out


def save_site_state(context, path: Path, host: str) -> int:
    """Write a Playwright storage state containing this board's cookies only."""
    cookies = site_cookies(context, host)
    path.write_text(
        json.dumps({"cookies": cookies, "origins": []}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    return len(cookies)
