"""The Employers page is a list of remembered logins, written by runs.

It has no add form on purpose: an employer is remembered when a run signs in to
it, not when someone types it into a page. The page can only forget.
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


def client(store, config_path):
    return web.create_app(store, config_path).test_client()


def test_the_page_starts_empty_and_offers_no_form(store, config_path):
    body = client(store, config_path).get("/employers").get_data(as_text=True)
    assert "Nothing remembered yet" in body
    assert "<form method=\"post\" action=\"/employers\"" not in body
    assert "Save the account" not in body


def test_a_remembered_login_is_listed_without_its_password(store, config_path):
    accounts.add(store.parent, FIRM, "test@example.com", ats="workday", password="Sup3r-secret!x9", tenant="acme.wd3")
    try:
        body = client(store, config_path).get("/employers").get_data(as_text=True)
        assert FIRM in body
        assert "acme.wd3" in body
        assert "stored" in body
        assert "Sup3r-secret!x9" not in body
    finally:
        accounts.remove(store.parent, FIRM)


def test_forget_removes_the_row_and_needs_the_token(store, config_path):
    accounts.add(store.parent, FIRM, "test@example.com", ats="workday", password="x", tenant="acme.wd3")
    http = client(store, config_path)

    refused = http.post(f"/employers/{FIRM}/forget")
    assert refused.status_code == 400
    assert accounts.find(store.parent, FIRM) is not None

    done = http.post(f"/employers/{FIRM}/forget", data={"csrf": web._CSRF})
    assert done.status_code == 302
    assert accounts.find(store.parent, FIRM) is None
