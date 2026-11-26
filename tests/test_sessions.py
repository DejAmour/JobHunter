"""Locked is not the same failure as wrong, and the difference costs an account.

Workday locks an account after repeated failed sign-ins. A tool that treats
"locked" as "try the other door" turns a five-minute reset into a support ticket,
so the distinction is tested rather than assumed.
"""

from __future__ import annotations

from jobhunter import sessions


def test_a_locked_page_is_recognised():
    assert sessions.locked_text("Your account is locked. Contact support.")
    assert sessions.locked_text("This account has been temporarily locked.")
    assert sessions.locked_text("ACCOUNT LOCKED")


def test_a_wrong_password_is_not_a_lock():
    assert not sessions.locked_text("The username or password you entered is incorrect.")
    assert not sessions.locked_text("")


def test_the_reset_hint_names_the_recovery_command():
    """The console message is the only thing standing between a user and a retry loop."""
    import inspect

    source = inspect.getsource(sessions.login_workday)
    assert "account recover" in source
    assert "not retrying" in source


def test_saving_a_sign_in_page_is_not_the_same_as_saving_a_session():
    assert sessions.looks_signed_in("My account · Sign out · My applications")
    assert sessions.looks_signed_in("Signed in as jed@example.test")
    assert not sessions.looks_signed_in("Sign in with email | Continue with Google")
    assert not sessions.looks_signed_in("")


def test_every_dashboard_board_has_a_sign_in_url():
    for site, url in sessions.SITES.items():
        assert url.startswith("https://"), site
    assert {"reed", "indeed", "linkedin", "totaljobs", "seek", "efinancialcareers"} <= set(sessions.SITES)
