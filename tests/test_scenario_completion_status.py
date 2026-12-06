"""Scenario completion must not depend on opening the dashboard list.

Regression: when the federation reached its last round, the scenario stayed
``running`` while the live view kept polling ``/scenarios/running`` and
``/scenarios/check``. ``get_running_scenario`` and ``get_scenario_by_name`` now
refresh the status themselves and ``scenario_set_status_to_completed`` records
``end_time``. Stale nodes that never progress no longer block completion.
"""

from __future__ import annotations

import sqlite3

import pytest

from nebula.controller import database as db


def _make_db(path, ddl, rows):
    conn = sqlite3.connect(path)
    conn.execute(ddl)
    conn.executemany(rows[0], rows[1])
    conn.commit()
    conn.close()


@pytest.fixture()
def two_dbs(tmp_path, monkeypatch):
    scenarios = tmp_path / "scenarios.db"
    nodes = tmp_path / "nodes.db"
    _make_db(
        scenarios,
        "CREATE TABLE scenarios (name TEXT PRIMARY KEY, rounds TEXT, status TEXT, end_time TEXT);",
        (
            "INSERT INTO scenarios (name, rounds, status, end_time) VALUES (?, ?, ?, ?);",
            [
                ("done", "10", "running", ""),
                ("partial", "10", "running", ""),
            ],
        ),
    )
    _make_db(
        nodes,
        "CREATE TABLE nodes (idx TEXT, scenario TEXT, round TEXT);",
        (
            "INSERT INTO nodes (idx, scenario, round) VALUES (?, ?, ?);",
            [
                ("0", "done", "10"),
                ("1", "done", "10"),
                ("0", "partial", "6"),
                ("1", "partial", "7"),
            ],
        ),
    )
    monkeypatch.setattr(db, "scenario_db_file_location", str(scenarios))
    monkeypatch.setattr(db, "node_db_file_location", str(nodes))
    return scenarios


def test_running_scenario_refresh_marks_completed(two_dbs):
    running = db.get_running_scenario(get_all=True)

    assert [row["name"] for row in running] == ["partial"]

    conn = sqlite3.connect(two_dbs)
    status, end_time = conn.execute("SELECT status, end_time FROM scenarios WHERE name = 'done';").fetchone()
    conn.close()
    assert status == "completed"
    assert end_time


def test_running_scenario_refresh_is_noop_without_rounds(two_dbs):
    running = db.get_running_scenario(get_all=True)

    assert [row["name"] for row in running] == ["partial"]
    conn = sqlite3.connect(two_dbs)
    status = conn.execute("SELECT status FROM scenarios WHERE name = 'partial';").fetchone()[0]
    conn.close()
    assert status == "running"


def test_completion_is_idempotent_and_respects_terminal_states(tmp_path, monkeypatch):
    """Repeated round updates must not rewrite end_time nor reopen finished runs."""
    scenarios = tmp_path / "scenarios.db"
    _make_db(
        scenarios,
        "CREATE TABLE scenarios (name TEXT PRIMARY KEY, rounds TEXT, status TEXT, end_time TEXT);",
        (
            "INSERT INTO scenarios (name, rounds, status, end_time) VALUES (?, ?, ?, ?);",
            [
                ("closed", "3", "completed", "01/01/2026 10:00:00"),
                ("stopped", "3", "finished", "02/01/2026 11:00:00"),
            ],
        ),
    )
    monkeypatch.setattr(db, "scenario_db_file_location", str(scenarios))

    db.scenario_set_status_to_completed("closed")
    db.scenario_set_status_to_completed("stopped")

    conn = sqlite3.connect(scenarios)
    rows = dict(conn.execute("SELECT name, status || '|' || end_time FROM scenarios;").fetchall())
    conn.close()
    assert rows["closed"] == "completed|01/01/2026 10:00:00"
    assert rows["stopped"] == "finished|02/01/2026 11:00:00"


def test_node_round_update_marks_completed_without_done_report(tmp_path, monkeypatch):
    """The last round update alone must close the scenario, no /done needed."""
    import asyncio

    scenarios = tmp_path / "scenarios.db"
    nodes = tmp_path / "nodes.db"
    _make_db(
        scenarios,
        "CREATE TABLE scenarios (name TEXT PRIMARY KEY, rounds TEXT, status TEXT, end_time TEXT);",
        (
            "INSERT INTO scenarios (name, rounds, status, end_time) VALUES (?, ?, ?, ?);",
            [("live", "3", "running", "")],
        ),
    )
    _make_db(
        nodes,
        "CREATE TABLE nodes (uid TEXT, idx TEXT, ip TEXT, port TEXT, role TEXT, neighbors TEXT, "
        "latitude TEXT, longitude TEXT, timestamp TEXT, federation TEXT, round TEXT, scenario TEXT, "
        "hash TEXT, malicious TEXT);",
        ("INSERT INTO nodes (uid) VALUES (?);", []),
    )
    monkeypatch.setattr(db, "scenario_db_file_location", str(scenarios))
    monkeypatch.setattr(db, "node_db_file_location", str(nodes))

    def _update(uid, rnd):
        return db.update_node_record(
            uid, uid, "127.0.0.1", "5000", "trainer", "", "0", "0", "now", "CFL", rnd, "live", "h", "0",
        )

    async def run():
        db._node_lock = asyncio.Lock()
        await _update("0", "0")
        await _update("1", "0")
        await _update("0", "3")
        await _update("1", "3")

    asyncio.run(run())

    conn = sqlite3.connect(scenarios)
    status, end_time = conn.execute("SELECT status, end_time FROM scenarios WHERE name = 'live';").fetchone()
    conn.close()
    assert status == "completed"
    assert end_time


def test_node_round_update_keeps_running_until_last_round(tmp_path, monkeypatch):
    import asyncio

    scenarios = tmp_path / "scenarios.db"
    nodes = tmp_path / "nodes.db"
    _make_db(
        scenarios,
        "CREATE TABLE scenarios (name TEXT PRIMARY KEY, rounds TEXT, status TEXT, end_time TEXT);",
        (
            "INSERT INTO scenarios (name, rounds, status, end_time) VALUES (?, ?, ?, ?);",
            [("live", "3", "running", "")],
        ),
    )
    _make_db(
        nodes,
        "CREATE TABLE nodes (uid TEXT, idx TEXT, ip TEXT, port TEXT, role TEXT, neighbors TEXT, "
        "latitude TEXT, longitude TEXT, timestamp TEXT, federation TEXT, round TEXT, scenario TEXT, "
        "hash TEXT, malicious TEXT);",
        ("INSERT INTO nodes (uid) VALUES (?);", []),
    )
    monkeypatch.setattr(db, "scenario_db_file_location", str(scenarios))
    monkeypatch.setattr(db, "node_db_file_location", str(nodes))

    def _update(uid, rnd):
        return db.update_node_record(
            uid, uid, "127.0.0.1", "5000", "trainer", "", "0", "0", "now", "CFL", rnd, "live", "h", "0",
        )

    async def run():
        db._node_lock = asyncio.Lock()
        await _update("0", "0")
        await _update("1", "0")
        await _update("0", "2")
        await _update("1", "1")

    asyncio.run(run())

    conn = sqlite3.connect(scenarios)
    status = conn.execute("SELECT status FROM scenarios WHERE name = 'live';").fetchone()[0]
    conn.close()
    assert status == "running"


def test_stale_nodes_do_not_block_completion(tmp_path, monkeypatch):
    """The federation round is global: one node reaching the last round ends it.

    Regression: a scenario stayed ``running`` because the driving node reached
    round 10 while the rest of the participants never left round 0.
    """
    scenarios = tmp_path / "scenarios.db"
    nodes = tmp_path / "nodes.db"
    _make_db(
        scenarios,
        "CREATE TABLE scenarios (name TEXT PRIMARY KEY, rounds TEXT, status TEXT, end_time TEXT);",
        (
            "INSERT INTO scenarios (name, rounds, status, end_time) VALUES (?, ?, ?, ?);",
            [("stale", "10", "running", "")],
        ),
    )
    _make_db(
        nodes,
        "CREATE TABLE nodes (idx TEXT, scenario TEXT, round TEXT);",
        (
            "INSERT INTO nodes (idx, scenario, round) VALUES (?, ?, ?);",
            [("0", "stale", "10")] + [(str(i), "stale", "0") for i in range(1, 10)],
        ),
    )
    monkeypatch.setattr(db, "scenario_db_file_location", str(scenarios))
    monkeypatch.setattr(db, "node_db_file_location", str(nodes))

    assert db.check_scenario_federation_completed("stale") is True

    db._complete_scenario_if_all_rounds_reached("stale")
    conn = sqlite3.connect(scenarios)
    status, end_time = conn.execute("SELECT status, end_time FROM scenarios WHERE name = 'stale';").fetchone()
    conn.close()
    assert status == "completed"
    assert end_time


def test_completion_handles_numeric_round_formats(tmp_path, monkeypatch):
    """Rounds stored as ``10.0`` must still match the configured ``10``."""
    scenarios = tmp_path / "scenarios.db"
    nodes = tmp_path / "nodes.db"
    _make_db(
        scenarios,
        "CREATE TABLE scenarios (name TEXT PRIMARY KEY, rounds TEXT, status TEXT, end_time TEXT);",
        (
            "INSERT INTO scenarios (name, rounds, status, end_time) VALUES (?, ?, ?, ?);",
            [("numeric", 10, "running", "")],
        ),
    )
    _make_db(
        nodes,
        "CREATE TABLE nodes (idx TEXT, scenario TEXT, round TEXT);",
        (
            "INSERT INTO nodes (idx, scenario, round) VALUES (?, ?, ?);",
            [("0", "numeric", "10.0")],
        ),
    )
    monkeypatch.setattr(db, "scenario_db_file_location", str(scenarios))
    monkeypatch.setattr(db, "node_db_file_location", str(nodes))

    assert db.check_scenario_federation_completed("numeric") is True
