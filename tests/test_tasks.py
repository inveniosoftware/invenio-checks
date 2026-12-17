# SPDX-FileCopyrightText: 2026 CERN.
# SPDX-License-Identifier: MIT

"""Tests for the CheckPending retry path in run_check_async."""

import uuid
from dataclasses import dataclass

import pytest
from invenio_db import db

from invenio_checks.base import Check, CheckPending, CheckResult, CheckTarget
from invenio_checks.models import CheckConfig, CheckRun, CheckRunStatus, Severity
from invenio_checks.proxies import current_checks_registry, current_targets_registry
from invenio_checks.tasks import run_check_async


@dataclass
class FakeRecord:
    """Minimal record-like object."""

    id: str
    revision_id: int = 1


class FakeTarget(CheckTarget):
    """Resolves a check run's record id to a FakeRecord."""

    id = "pending"

    def resolve(self, check_run):
        """Resolve the target."""
        return FakeRecord(id=check_run.record_id)


class PendingCheck(Check):
    """A check that stays pending for a few attempts, then succeeds."""

    id = "pending_check"
    title = "Pending check"
    description = "Temporarily pending check"
    sync = False
    target_type = "pending"

    #: Number of attempts that raise CheckPending before succeeding.
    pending_attempts = 2

    def run(self, record, config, state=None, **kwargs):
        """Run the check, resuming from `state` across attempts."""
        state = state or {}
        attempt = state.get("_attempt", 0) + 1
        if attempt <= self.pending_attempts:
            raise CheckPending(state={"_attempt": attempt}, retry_after=0)
        result = CheckResult(id=self.id, title=self.title, description=self.description)
        return result, {"done": True}


@pytest.fixture
def fake_checks(app):
    """Register the fake checks/target used by these tests."""
    current_checks_registry.register(PendingCheck)
    current_targets_registry.register(FakeTarget)
    yield
    current_checks_registry._checks.pop(PendingCheck.id, None)
    current_targets_registry._targets.pop(FakeTarget.id, None)


def _create_check_run(check_cls):
    """Create a PENDING CheckRun for the given check class."""
    config = CheckConfig(
        check_id=check_cls.id,
        target_type=check_cls.target_type,
        params={},
        severity=Severity.WARN,
        enabled=True,
    )
    db.session.add(config)
    db.session.flush()

    check_run = CheckRun(
        config=config,
        record_id=uuid.uuid4(),
        is_draft=False,
        status=CheckRunStatus.PENDING,
        state={},
        result={},
    )
    db.session.add(check_run)
    db.session.commit()
    return check_run


def test_run_check_async_resumes_through_pending_retries(app, db, fake_checks):
    """A CheckPending retry carries state forward and finishes once resolved."""
    check_run = _create_check_run(PendingCheck)

    result = run_check_async.apply(args=(str(check_run.id),))

    assert result.state == "SUCCESS"
    db.session.refresh(check_run)
    assert check_run.status == CheckRunStatus.COMPLETED
    assert check_run.state == {"done": True}


def test_run_check_async_fails_after_max_pending_retries(
    app, db, fake_checks, monkeypatch
):
    """Exceeding CHECKS_PENDING_MAX_RETRIES fails the run instead of retrying forever."""
    monkeypatch.setitem(app.config, "CHECKS_PENDING_MAX_RETRIES", 1)
    check_run = _create_check_run(PendingCheck)

    result = run_check_async.apply(args=(str(check_run.id),))

    assert result.state == "SUCCESS"  # the task returns None, it doesn't raise
    db.session.refresh(check_run)
    assert check_run.status == CheckRunStatus.ERROR
    assert check_run.state == {
        "error": "Check timed out waiting on an external process"
    }
