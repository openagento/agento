"""The requester -> user rule (framework/access/identity.py), pure parts."""
from __future__ import annotations

import pytest

from agento.framework.access.accounts import AccessError
from agento.framework.access.identity import decide, valid_key
from agento.framework.job_models import RequesterTrust

ACC, DOM, CLA = RequesterTrust.ACCOUNT, RequesterTrust.DOMAIN, RequesterTrust.CLAIMED


@pytest.mark.parametrize(("key", "email", "trust", "link_on", "panel", "mapped", "by_email", "want"), [
    pytest.param("user:5", None, CLA, False, 5, None, None, 5, id="panel-key-ignores-flag"),
    pytest.param("user:5", None, CLA, True, None, None, None, None, id="panel-key-of-missing-user"),
    pytest.param("jira:a", "a@example.com", ACC, False, None, 3, 7, None, id="flag-off"),
    pytest.param("jira:a", "a@example.com", ACC, True, None, 3, 7, 3, id="mapping-wins-over-email"),
    pytest.param("jira:a", "a@example.com", ACC, True, None, None, 7, 7, id="account-email-links"),
    pytest.param("outlook:email:x", "a@example.com", DOM, True, None, None, 7, 7, id="domain-email-links"),
    pytest.param("x:1", "a@example.com", CLA, True, None, None, 7, None, id="claimed-email-never-links"),
    pytest.param("jira:a", None, ACC, True, None, None, None, None, id="nothing-matches"),
    pytest.param("jira:a", "a@example.com", "account", True, None, None, 7, 7, id="trust-as-stored-string"),
    pytest.param("jira:a", "a@example.com", "claimed", True, None, None, 7, None, id="claimed-as-stored-string"),
])
def test_decide(key, email, trust, link_on, panel, mapped, by_email, want):
    assert decide(key, email, trust, link_on=link_on, panel_user_id=panel, mapped_user_id=mapped,
                  email_user_id=by_email) == want


@pytest.mark.parametrize("key", ["", "   ", "x" * 256, "jira:a\nb", "jira:\x7f", 5, None, "user:5"])
def test_valid_key_refuses(key):
    with pytest.raises(AccessError) as err:
        valid_key(key)
    assert err.value.code == "REQUESTER_KEY_INVALID"


def test_valid_key_strips():
    assert valid_key("  jira:abc ") == "jira:abc"
