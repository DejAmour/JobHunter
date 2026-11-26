"""A held browser can end in a confirmation the human produced, and the generic filler's limits.

Rule 4 says "submitted" means the page moved. With a held browser the click is
the human's, so the only honest evidence is the receipt text the employer's page
shows afterwards — not the fact that a button was pressed.
"""

from __future__ import annotations

import pytest

from jobhunter import fill

playwright = pytest.importorskip("playwright.sync_api")


class FakePage:
    def __init__(self, url: str = "https://apply.example.test/form", body: str = "") -> None:
        self.url = url
        self._body = body

    def inner_text(self, selector: str) -> str:
        assert selector == "body"
        return self._body


def test_a_confirmation_page_after_review_counts_as_submitted():
    assert fill._confirmation(FakePage(body="Thank you for applying to Man Group."))
    assert fill._confirmation(FakePage(body="Your application has been received."))
    assert fill._confirmation(FakePage(body="Application submitted successfully"))


def test_a_form_that_merely_mentions_submitting_is_not_a_receipt():
    assert not fill._confirmation(FakePage(body="Press submit when you are ready to apply."))
    assert not fill._confirmation(FakePage(body=""))
    assert not fill._confirmation(FakePage(body="Apply for this job"))


def test_generic_filler_fills_identity_fields_by_label_and_never_invents_experience():
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(
            """
            <form>
              <label>First name <input id="fn"></label>
              <label>Last name <input id="ln"></label>
              <label>Email address <input id="em" type="email"></label>
              <label>Mobile <input id="ph"></label>
              <label>Current employer <input id="org"></label>
              <label>Password <input id="pw" type="password"></label>
            </form>
            """
        )
        values = fill.values_from(
            {
                "profile": {"name": "Jed Dahlke", "email": "jed@example.test"},
                "answers": {"phone": "07000 000000", "location": "Exeter"},
            },
            cv_path="",
        )
        report = fill.FillReport(url=page.url, ats="generic")
        fill.Generic().fill_form(page, values, None, report)

        assert page.input_value("#fn") == "Jed"
        assert page.input_value("#ln") == "Dahlke"
        assert page.input_value("#em") == "jed@example.test"
        assert page.input_value("#ph") == "07000 000000"
        # The posting's company is not the candidate's employer.
        assert page.input_value("#org") == ""
        assert page.input_value("#pw") == ""
        assert "generic filler" in report.notes[0]
        browser.close()
