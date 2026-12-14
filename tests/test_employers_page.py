"""The Employers page: the write path for the logins the fillers read.

It renders an email, a password state and a session state. The password itself
must never come back out of it - not in the page, not in a redirect.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jobhunter import accounts, db, web

FIRM = "Test Employer Page"


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "jobs.db"
    db.init(path)
    return path


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[profile]\nname = "Jed Dahlke"\nemail = "test@example.com"\ncv = ""\n', encoding="utf-8"
    )
    return path


@pytest.fixture(autouse=True)
def forget_after():
    """Each test removes the account it added; nothing may outlive a run."""
    yield


def client(store, config_path):
    return web.create_app(store, config_path).test_client()


def test_the_page_starts_empty(store, config_path):
    body = client(store, config_path).get("/employers").get_data(as_text=True)
    assert "Employer accounts" in body
    assert "No employer accounts yet" in body


def test_a_post_without_the_token_is_refused(store, config_path):
    response = client(store, config_path).post("/employers", data={"firm": FIRM})
    assert response.status_code == 400
    assert accounts.find(store.parent, FIRM) is None


def test_an_account_is_stored_and_the_password_is_never_echoed(store, config_path):
    http = client(store, config_path)
    secret = "Sup3r-secret!x9"
    response = http.post(
        "/employers",
        data={
            "csrf": web._CSRF,
            "firm": FIRM,
            "ats": "workday",
            "tenant": "acme.wd3",
            "password": secret,
        },
    )

    assert response.status_code == 302
    assert secret not in (response.headers.get("Location") or "")

    saved = accounts.find(store.parent, FIRM, ats="workday")
    assert saved is not None
    assert saved.tenant == "acme.wd3"
    assert saved.email == "test@example.com"
    assert accounts.has_password(saved)

    body = http.get("/employers").get_data(as_text=True)
    assert FIRM in body
    assert secret not in body
    assert "acme.wd3" in body

    accounts.remove(store.parent, FIRM)  # never leave a test credential behind


def test_a_blank_password_is_generated(store, config_path):
    http = client(store, config_path)
    response = http.post(
        "/employers", data={"csrf": web._CSRF, "firm": FIRM, "ats": "greenhouse"}
    )

    assert response.status_code == 302
    saved = accounts.find(store.parent, FIRM, ats="greenhouse")
    assert saved is not None
    assert accounts.has_password(saved)

    body = http.get("/employers").get_data(as_text=True)
    assert "stored" in body

    accounts.remove(store.parent, FIRM)


def test_a_careers_url_supplies_the_tenant(store, config_path):
    http = client(store, config_path)
    http.post(
        "/employers",
        data={
            "csrf": web._CSRF,
            "firm": FIRM,
            "ats": "workday",
            "url": "https://spgi.wd5.myworkdayjobs.com/en-US/SPGI_Careers/job/London/x",
        },
    )

    saved = accounts.find(store.parent, FIRM, ats="workday")
    assert saved is not None
    assert saved.tenant == "spgi.wd5"

    accounts.remove(store.parent, FIRM)
