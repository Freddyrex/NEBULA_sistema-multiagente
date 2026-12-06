"""The scenario queue must advance when the training reaches its last round.

Regression: ``run_scenarios`` only waited for the "done" report of every node.
If that report was lost, the queue stayed blocked forever even though the
controller had already closed the scenario. The controller closes a scenario as
soon as the federation reaches its configured rounds, so the queue also watches
that status.
"""

from __future__ import annotations

import asyncio

import pytest

from nebula.frontend import app as frontend_app


@pytest.fixture()
def queue_env(monkeypatch):
    """Prepare a user with one queued scenario and stub the slow waits."""
    monkeypatch.setattr(frontend_app._frontend_defaults, "FINISH_POLL_S", 0.01)
    monkeypatch.setattr(frontend_app._frontend_defaults, "CONTROLLER_RETRY_S", 0.01)

    async def _no_resources_needed():
        return True

    monkeypatch.setattr(frontend_app, "check_enough_resources", _no_resources_needed)

    user_data = frontend_app.UserData()
    user_data.scenarios_list = [{"scenario_title": "queued"}]
    user_data.scenarios_list_length = 1
    frontend_app.user_data_store["tester"] = user_data
    try:
        yield user_data
    finally:
        frontend_app.user_data_store.pop("tester", None)


def test_queue_releases_when_controller_reports_completion(queue_env, monkeypatch):
    async def _run_scenario(_scenario_data, _role, _user):
        return "scenario-under-test"

    async def _terminal(_scenario_name):
        return True

    monkeypatch.setattr(frontend_app, "run_scenario", _run_scenario)
    monkeypatch.setattr(frontend_app, "scenario_reached_terminal_status", _terminal)

    asyncio.run(frontend_app.run_scenarios("admin", "tester"))

    assert queue_env.scenarios_finished == 1
    assert queue_env.finish_scenario_event.is_set()


def test_queue_still_waits_while_scenario_is_running(queue_env, monkeypatch):
    """Without a terminal status the queue keeps waiting (no premature release)."""
    checks = []

    async def _run_scenario(_scenario_data, _role, _user):
        return "scenario-under-test"

    async def _running(_scenario_name):
        checks.append(_scenario_name)
        if len(checks) > 2:
            queue_env.finish_scenario_event.set()
        return False

    monkeypatch.setattr(frontend_app, "run_scenario", _run_scenario)
    monkeypatch.setattr(frontend_app, "scenario_reached_terminal_status", _running)

    asyncio.run(frontend_app.run_scenarios("admin", "tester"))

    assert checks and set(checks) == {"scenario-under-test"}
    assert queue_env.scenarios_finished == 1
