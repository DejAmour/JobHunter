"""The Mail page: enter the Gmail app password without a terminal.

The password must go to the credential store and nowhere else - not into the
page, not into a redirect, not into the store's SQLite file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jobhunter import credentials, db, mailbox, web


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


def test_the_page_shows_the_state_without_any_secret(store, config_path):
    body = client(store, config_path).get("/mail").get_data(as_text=True)
    assert "test@example.com" in body
    assert "imap.gmail.com" in body
    assert "missing" in body


def test_a_post_without_the_token_is_refused(store, config_path):
    response = client(store, config_path).post(
        "/mail", data={"address": "test@example.com", "app_password": "abcdefghijklmnop"}
    )
    assert response.status_code == 400
    assert credentials.load(mailbox.SCOPE, mailbox.SLUG) is None


def test_a_rejected_password_is_not_stored(store, config_path, monkeypatch):
    monkeypatch.setattr(mailbox, "verify", lambda config, **kwargs: "invalid credentials")
    response = client(store, config_path).post(
        "/mail",
        data={"csrf": web._CSRF, "address": "test@example.com", "app_password": "wrong-password"},
    )
    assert response.status_code == 302
    assert "not+saved" in response.headers["Location"] or "not saved" in response.headers["Location"]
    assert credentials.load(mailbox.SCOPE, mailbox.SLUG) is None


def test_a_verified_password_is_stored_and_never_echoed(store, config_path, monkeypatch):
    monkeypatch.setattr(mailbox, "verify", lambda config, **kwargs: "")
    secret = "abcd-efgh-ijkl-mnop"
    http = client(store, config_path)
    response = http.post(
        "/mail", data={"csrf": web._CSRF, "address": "test@example.com", "app_password": secret}
    )

    assert response.status_code == 302
    assert secret not in response.headers["Location"]
    stored = credentials.load(mailbox.SCOPE, mailbox.SLUG)
    assert stored is not None and stored.password == secret

    body = http.get("/mail").get_data(as_text=True)
    assert secret not in body
    assert "stored" in body

    # Leave no test credential behind.
    mailbox.forget_password()
