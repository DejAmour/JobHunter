"""Reading a verification code out of your own inbox.

Creating a Workday account sends a one-time code. Typing it is the last manual
step in an otherwise unattended application, so this reads it instead: IMAP into
your mailbox, newest matching message first, pull the code out, hand it back.

It is deliberately narrow. It reads only what it needs for the code — headers and
the first text part — and it never leaves a message read. The password is a Gmail
*app password*, stored in the Credential Manager like every other secret here, not
your account password.

Untested against your mailbox until you run `jobhunter mail setup`. Until then no
code is fetched and the browser asks you to type one.
"""

from __future__ import annotations

import email
import imaplib
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import credentials

DEFAULT_HOST = "imap.gmail.com"
SCOPE = "mail"
SLUG = "imap"


@dataclass(frozen=True)
class Code:
    value: str
    subject: str = ""
    sender: str = ""

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class Link:
    url: str
    subject: str = ""
    sender: str = ""

    def __str__(self) -> str:
        return self.url


def address(config: dict) -> str:
    return str(
        (config.get("mail") or {}).get("address", "")
        or (config.get("profile") or {}).get("email", "")
    )


def host(config: dict) -> str:
    return str((config.get("mail") or {}).get("imap", DEFAULT_HOST))


def available(config: dict) -> bool:
    return bool(address(config)) and credentials.load(SCOPE, SLUG) is not None


def store_password(mail_address: str, app_password: str) -> None:
    credentials.store(SCOPE, SLUG, credentials.Secret(username=mail_address, password=app_password))


def forget_password() -> bool:
    return credentials.forget(SCOPE, SLUG)


def _password(config: dict) -> str:
    secret = credentials.load(SCOPE, SLUG)
    return secret.password if secret else ""


def connect(config: dict) -> imaplib.IMAP4_SSL:
    connection = imaplib.IMAP4_SSL(host(config), 993)
    connection.login(address(config), _password(config))
    return connection


def verify(config: dict, *, mail_address: str = "", app_password: str = "") -> str:
    """Try the credentials; return '' on success or the server's complaint."""
    try:
        connection = imaplib.IMAP4_SSL(host(config), 993)
        connection.login(mail_address or address(config), app_password or _password(config))
        connection.logout()
        return ""
    except imaplib.IMAP4.error as error:
        return str(error)
    except OSError as error:
        return f"could not reach {host(config)}: {error}"


CODE_WORDS = re.compile(r"\b(verification|verify|code|passcode|one[- ]time|otp|confirm)\b", re.I)
TOKEN = re.compile(r"\b([A-Z0-9]{5,8})\b")


def extract_code(text: str) -> str:
    """The most code-shaped token in a message, or ''.

    Codes vary by tenant: six digits at some, eight alphanumeric at others. So
    prefer a token on a line that talks about verification, require a digit so a
    stray word cannot pass as a code, and fall back to a bare six-digit number.
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for line in lines:
        if not CODE_WORDS.search(line):
            continue
        for token in TOKEN.findall(line.upper()):
            if any(character.isdigit() for character in token):
                return token
    for line in lines:
        match = re.search(r"\b(\d{6})\b", line)
        if match:
            return match.group(1)
    return ""


def _body_text(message: email.message.Message, limit: int = 4000, *, keep_links: bool = False) -> str:
    """The readable text of a message.

    With ``keep_links`` the hrefs survive: an HTML mail that says "Reset your
    password" hides the only useful part in the anchor, and stripping tags
    throws it away.
    """
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8", "replace")[:limit]
        for part in message.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True) or b""
                html = payload.decode(part.get_content_charset() or "utf-8", "replace")[:limit]
                return _html_text(html, keep_links=keep_links)
        return ""
    payload = message.get_payload(decode=True) or b""
    text = payload.decode(message.get_content_charset() or "utf-8", "replace")[:limit]
    if keep_links and message.get_content_type() == "text/html":
        return _html_text(text, keep_links=True)
    return text


def _html_text(html: str, *, keep_links: bool = False) -> str:
    if keep_links:
        html = re.sub(
            r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            lambda match: f"{re.sub(r'<[^>]+>', ' ', match.group(2))} {match.group(1)}",
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
    return re.sub(r"<[^>]+>", " ", html)


LINK = re.compile(r"https?://[^\s<>\"')\]]+")

RESET_WORDS = ("reset", "password", "activate", "verify", "verification", "set-password", "token")


def extract_links(text: str, *, tenant: str = "") -> list[str]:
    """Links in a message, the ones that look like account mail first.

    Workday's reset mail names the tenant in the URL, and the useful link is the
    only one that says so; a footer full of social links must not win.
    """
    seen: list[str] = []
    for match in LINK.findall(text or ""):
        url = match.rstrip(".,;:)]")
        if url not in seen:
            seen.append(url)

    def rank(url: str) -> tuple[int, int]:
        lowered = url.lower()
        score = 0
        if tenant and tenant.lower() in lowered:
            score += 3
        if "myworkday" in lowered or "workday" in lowered:
            score += 2
        if any(word in lowered for word in RESET_WORDS):
            score += 1
        return (-score, len(url))

    return sorted(seen, key=rank)


def latest_link(
    config: dict,
    *,
    since: datetime | None = None,
    hints: tuple[str, ...] = ("workday",),
    tenant: str = "",
    wait_seconds: float = 0,
    interval: float = 6.0,
) -> Link | None:
    """Newest message carrying a link worth clicking, optionally waiting for it."""
    if not available(config):
        return None

    since = since or datetime.now() - timedelta(minutes=15)
    cutoff = (since - timedelta(days=1)).strftime("%d-%b-%Y")

    def extract(subject: str, sender: str, body: str) -> Link | None:
        links = extract_links(f"{subject}\n{body}", tenant=tenant)
        return Link(url=links[0], subject=subject, sender=sender) if links else None

    return _newest(config, cutoff, hints, extract, wait_seconds, interval)


@dataclass
class Alert:
    """One job out of a job-alert email."""

    title: str
    company: str
    location: str
    url: str
    subject: str = ""
    sender: str = ""


#: Lines in an alert email that are never a job: the footer, the settings link.
_NOT_A_JOB = re.compile(
    r"unsubscribe|manage (?:your )?(?:alerts|preferences|settings)|view (?:all|more) jobs|"
    r"privacy|terms|copyright|you are receiving|update your (?:profile|preferences)|"
    r"see all jobs|email settings|this email was intended|learn why we included",
    re.I,
)

#: Filler between the jobs in a LinkedIn alert: a greeting, a sentence, a badge.
_NOISE = re.compile(
    r"job alert|new jobs? match|matches your|preferences|^hi [a-z]+|is hiring for|"
    r"based on your alert|actively hiring|^\d+ connections?$|^view job|^easy apply|"
    r"^featured$|^this company|^apply with|^be an early applicant",
    re.I,
)

#: "Investment Analyst - Acme Capital - London" / "Investment Analyst at Acme".
_JOB_LINE = re.compile(r"^(?P<title>[^-|–]{4,90}?)\s*(?:[-–|]|\bat\b)\s*(?P<rest>.{2,90})$")

#: A job link carries a posting id; a tracking or unsubscribe link does not.
_JOB_LINK = re.compile(
    r"linkedin\.com/(?:comm/)?jobs/view/|indeed\.(?:com|co\.uk)/rc/clk|"
    r"/jobs/view/|jk=[0-9a-z]{6,}|/job/\d{5,}",
    re.I,
)


def extract_alert(subject: str, text: str) -> list[Alert]:
    """Jobs named in a job-alert email, in the order they appear.

    LinkedIn writes one block per job, then the link:

        Quantitative Systematic Trader - Graduate: 2027
        Susquehanna International Group
        London
        This company is actively hiring
        View job: https://www.linkedin.com/comm/jobs/view/4438409729/...

    Indeed often writes "Title at Company - Location" on one line instead.
    Both are handled: the lines before a job link are the job, and the first
    three are read as title, company and location (one line is split on its
    separators). Only lines with a job-looking link become a posting, so the
    alert's footer cannot.
    """
    alerts: list[Alert] = []
    buffer: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line or set(line) <= {"-", "–", " "}:
            continue
        link = LINK.search(line)
        if link:
            url = link.group(0).rstrip(".,")
            if _JOB_LINK.search(url) and not _NOT_A_JOB.search(line):
                alert = _alert_from(buffer, url, subject)
                if alert is not None and alert.url not in seen:
                    seen.add(alert.url)
                    alerts.append(alert)
            buffer = []
            continue
        if _NOT_A_JOB.search(line) or _NOISE.search(line) or line.endswith("."):
            continue
        buffer.append(line)
        del buffer[:-4]
    return alerts


def _alert_from(lines: list[str], url: str, subject: str) -> Alert | None:
    """Title, company and location from the lines just above a job link."""
    if not lines:
        return None
    title, company, location = lines[0], "", ""
    match = _JOB_LINE.match(lines[0])
    if len(lines) == 1 and match:
        title = match.group("title").strip()
        parts = [p.strip() for p in re.split(r"\s*[-–|]\s*", match.group("rest")) if p.strip()]
        company = parts[0] if parts else ""
        location = ", ".join(parts[1:]) if len(parts) > 1 else ""
    else:
        company = lines[1] if len(lines) > 1 else ""
        location = lines[2] if len(lines) > 2 else ""
    if company.lower().startswith("at "):
        company = company[3:]
    return Alert(title=title, company=company, location=location, url=url, subject=subject)


def alert_postings(
    config: dict,
    *,
    hints: tuple[str, ...] = ("linkedin", "indeed"),
    since_days: int = 7,
) -> list[tuple[str, str, str, str, str]]:
    """Jobs from job-alert emails in the inbox, newest first.

    Returns ``(company, title, location, url, source)`` tuples ready for the
    discovery filters. Read-only: messages are fetched with BODY.PEEK and the
    mailbox is never modified.
    """
    if not available(config):
        return []
    cutoff = (datetime.now() - timedelta(days=since_days)).strftime("%d-%b-%Y")
    found: list[tuple[str, str, str, str, str]] = []
    try:
        connection = connect(config)
    except (imaplib.IMAP4.error, OSError):
        return []
    try:
        connection.select("INBOX", readonly=True)
        status, data = connection.search(None, f'(SINCE "{cutoff}")')
        if status != "OK":
            return []
        numbers = (data[0] or b"").split()
        for number in reversed(numbers[-40:]):
            status, parts = connection.fetch(number, "(BODY.PEEK[])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            message = email.message_from_bytes(parts[0][1])
            subject = str(message.get("Subject", ""))
            sender = str(message.get("From", ""))
            haystack = f"{subject} {sender}".lower()
            if not any(hint in haystack for hint in hints):
                continue
            if "alert" not in haystack and "job" not in haystack:
                continue
            board = "linkedin" if "linkedin" in haystack else "indeed"
            for alert in extract_alert(subject, _body_text(message, keep_links=True)):
                found.append((alert.company, alert.title, alert.location, alert.url, f"{board}:alert"))
    finally:
        try:
            connection.logout()
        except Exception:  # noqa: BLE001
            pass
    return found


def latest_code(
    config: dict,
    *,
    since: datetime | None = None,
    hints: tuple[str, ...] = ("workday",),
    wait_seconds: float = 0,
    interval: float = 6.0,
) -> Code | None:
    """Newest message with a code in it, optionally waiting for one to arrive."""
    if not available(config):
        return None

    since = since or datetime.now() - timedelta(minutes=10)
    # IMAP's SINCE is date-granular and in the server's language, so go back a day
    # and filter on time locally rather than depend on the server's clock.
    cutoff = (since - timedelta(days=1)).strftime("%d-%b-%Y")

    def extract(subject: str, sender: str, body: str) -> Code | None:
        code = extract_code(f"{subject}\n{body}")
        return Code(value=code, subject=subject, sender=sender) if code else None

    return _newest(config, cutoff, hints, extract, wait_seconds, interval)


def _newest(
    config: dict,
    cutoff: str,
    hints: tuple[str, ...],
    extract,
    wait_seconds: float,
    interval: float,
):
    """Poll until ``extract`` finds something, or the clock runs out."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        found = _scan(config, cutoff, hints, extract)
        if found is not None:
            return found
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval)


def _scan(config: dict, cutoff: str, hints: tuple[str, ...], extract):
    try:
        connection = connect(config)
    except (imaplib.IMAP4.error, OSError):
        return None
    try:
        connection.select("INBOX", readonly=True)
        status, data = connection.search(None, f'(SINCE "{cutoff}")')
        if status != "OK":
            return None
        numbers = (data[0] or b"").split()
        for number in reversed(numbers[-20:]):
            status, parts = connection.fetch(number, "(BODY.PEEK[])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            message = email.message_from_bytes(parts[0][1])
            subject = str(message.get("Subject", ""))
            sender = str(message.get("From", ""))
            haystack = f"{subject} {sender}".lower()
            if hints and not any(hint.lower() in haystack for hint in hints):
                continue
            found = extract(subject, sender, _body_text(message, keep_links=True))
            if found:
                return found
        return None
    finally:
        try:
            connection.logout()
        except Exception:  # noqa: BLE001
            pass
