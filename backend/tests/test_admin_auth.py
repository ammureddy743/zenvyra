"""Admin endpoints must require the secret key, and deny when it is unset.

The repository is public, so a literal default key in config.py would be a
published credential. These tests pin both halves of that: an unset key
denies everyone, and a stated email is never proof of identity.
"""
import pytest

from app.routers import health


@pytest.fixture
def admin_settings(monkeypatch):
    """Set the admin key and allow-list for one test."""
    def _apply(key: str, emails: str = ""):
        monkeypatch.setattr(health.settings, "admin_access_key", key)
        monkeypatch.setattr(health.settings, "admin_emails", emails)
    return _apply


def test_unset_key_denies_everyone(admin_settings):
    admin_settings("")
    assert health._is_authorized_admin("anything", "admin@example.com") is False
    assert health._is_authorized_admin(None, None) is False


def test_unset_key_is_not_matched_by_an_empty_key(admin_settings):
    """The dangerous case: empty == empty must not authorise."""
    admin_settings("")
    assert health._is_authorized_admin("", "") is False


def test_correct_key_is_accepted(admin_settings):
    admin_settings("s3cret-key")
    assert health._is_authorized_admin("s3cret-key", None) is True


def test_wrong_key_is_rejected(admin_settings):
    admin_settings("s3cret-key")
    assert health._is_authorized_admin("guess", None) is False


def test_key_is_whitespace_tolerant(admin_settings):
    admin_settings("s3cret-key")
    assert health._is_authorized_admin("  s3cret-key  ", None) is True


def test_email_alone_never_grants_access(admin_settings):
    """A stated email is chosen by the caller, so it cannot be proof of identity."""
    admin_settings("s3cret-key", "admin@example.com")
    assert health._is_authorized_admin(None, "admin@example.com") is False
    assert health._is_authorized_admin("", "admin@example.com") is False


def test_allow_list_narrows_a_valid_key(admin_settings):
    admin_settings("s3cret-key", "admin@example.com")
    assert health._is_authorized_admin("s3cret-key", "admin@example.com") is True
    assert health._is_authorized_admin("s3cret-key", "someone@else.com") is False


def test_allow_list_requires_an_email_when_configured(admin_settings):
    admin_settings("s3cret-key", "admin@example.com")
    assert health._is_authorized_admin("s3cret-key", None) is False


def test_no_allow_list_means_the_key_alone_is_enough(admin_settings):
    admin_settings("s3cret-key", "")
    assert health._is_authorized_admin("s3cret-key", "anyone@anywhere.com") is True


def test_config_ships_no_default_key():
    """A literal default in a public repo is a published credential."""
    from app.config import Settings
    assert Settings.model_fields["admin_access_key"].default == ""
