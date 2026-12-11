import pytest

import access_policy


@pytest.fixture(autouse=True)
def _no_operator_guardrails(monkeypatch):
    """Keep guardrail env vars from the developer's shell out of every test.

    Tests that exercise a guardrail set the variable themselves.
    """
    for name in (
        access_policy.ALLOWED_JIDS_ENV,
        access_policy.SEND_PREFIX_ENV,
        access_policy.ENABLED_TOOLS_ENV,
        access_policy.DRY_RUN_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
