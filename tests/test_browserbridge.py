"""The real-browser bridge: cookie scoping, tab choice, and the destination rule.

The bundled Chromium is refused by some sign-in pages (Reed answers a Cloudflare
403 and Google says the browser may not be secure). The fix is to attach to the
browser the account owner actually uses. These tests cover the parts that can be
proven without opening a window.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobhunter import browserbridge


def test_root_domain_handles_two_and_three_label_suffixes():
    assert browserbridge.root_domain("www.reed.co.uk") == "reed.co.uk"
    assert browserbridge.root_domain("uk.indeed.com") == "indeed.com"
    assert browserbridge.root_domain("www.adzuna.com.au") == "adzuna.com.au"
    assert browserbridge.root_domain("localhost") == "localhost"


class FakeContext:
    def __init__(self, cookies):
        self._cookies = cookies

    def cookies(self):
        return self._cookies


def test_only_the_board_cookies_are_saved(tmp_path: Path):
    context = FakeContext(
        [
            {"name": "reed_session", "value": "x", "domain": ".reed.co.uk"},
            {"name": "indeed", "value": "y", "domain": ".indeed.com"},
            {"name": "bank", "value": "secret", "domain": ".hsbc.co.uk"},
            {"name": "gmail", "value": "secret", "domain": ".google.com"},
        ]
    )
    target = tmp_path / "reed.json"
    count = browserbridge.save_site_state(context, target, "www.reed.co.uk")

    assert count == 1
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert [cookie["name"] for cookie in saved["cookies"]] == ["reed_session"]
    assert saved["origins"] == []


def test_a_three_label_site_does_not_capture_the_neighbouring_domain(tmp_path: Path):
    context = FakeContext(
        [
            {"name": "adzuna", "value": "x", "domain": ".adzuna.com.au"},
            {"name": "other", "value": "y", "domain": ".adzuna.com"},
        ]
    )
    target = tmp_path / "adzuna.json"
    assert browserbridge.save_site_state(context, target, "www.adzuna.com.au") == 1


def test_a_real_browser_is_available_on_this_machine():
    executable = browserbridge.executable()
    if executable is None:
        pytest.skip("no Chrome or Edge installed here")
    assert executable.is_file()
    assert executable.name.lower() in ("chrome.exe", "msedge.exe", "chrome", "msedge")
