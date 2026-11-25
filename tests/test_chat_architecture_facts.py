"""Arquitectura del escenario en el contexto del chat.

El agente no debe inferir DFL/SDFL como "centralizado" a partir del rol
``aggregator``, del algoritmo FedAvg ni de una topología en estrella, ni
tampoco suponer "descentralizado" por defecto. El tipo de federación se lee tal
cual del registro del escenario (``scenarios.db``, la misma fuente que lista el
dashboard) y se expone como ``architecture_facts`` (hechos citables) junto al
snapshot.
"""
import json
import sqlite3

import pytest

from nebula.frontend import smac_chat


def _record(code="SDFL", topology="Fully", aggregation="FedAvg", n_nodes=3):
    return {
        "federation": code,
        "topology": topology,
        "agg_algorithm": aggregation,
        "n_nodes": n_nodes,
    }


@pytest.mark.parametrize("code", ["DFL", "CFL", "SDFL"])
def test_scenario_architecture_copies_the_declared_federation(code):
    facts = smac_chat.scenario_architecture(None, _record(code))
    assert facts == {
        "federation": code,
        "topology": "Fully",
        "aggregation": "FedAvg",
        "n_nodes": 3,
        "source": "scenarios.db",
        "known": True,
    }


def test_scenario_architecture_database_wins_over_config_file():
    facts = smac_chat.scenario_architecture(
        {"federation": "SDFL", "topology": "Ring", "aggregation": "Krum"},
        _record("CFL", topology="Star", aggregation="FedAvg"),
    )
    assert facts["federation"] == "CFL"
    assert facts["topology"] == "Star"
    assert facts["aggregation"] == "FedAvg"
    assert facts["source"] == "scenarios.db"


def test_scenario_architecture_falls_back_to_scenario_json():
    facts = smac_chat.scenario_architecture(
        {"federation": "DFL", "topology": "Fully", "aggregation": "FedAvg"},
        None,
    )
    assert facts["federation"] == "DFL"
    assert facts["source"] == "scenario.json"
    assert facts["known"] is True


@pytest.mark.parametrize(
    "config,record",
    [
        (None, None),
        ({}, {}),
        ({"federation": ""}, {"federation": ""}),
        ({"federation": "  "}, None),
    ],
)
def test_scenario_architecture_unknown_is_not_defaulted(config, record):
    facts = smac_chat.scenario_architecture(config, record)
    assert facts["known"] is False
    assert facts["federation"] is None
    assert facts["source"] is None


def test_scenario_architecture_passes_an_unrecognized_code_verbatim():
    facts = smac_chat.scenario_architecture({"federation": "XXX"}, None)
    assert facts["federation"] == "XXX"
    assert facts["known"] is True


def _patch_context(monkeypatch):
    monkeypatch.setattr(smac_chat, "_container_states", lambda *a, **k: [])
    monkeypatch.setattr(smac_chat, "_recent_decisions", lambda *a, **k: [])
    monkeypatch.setattr(smac_chat, "_metrics_summary", lambda *a, **k: {"metrics": {}, "findings": []})
    monkeypatch.setattr(smac_chat, "build_conversation_context", lambda *a, **k: {"messages": []})
    monkeypatch.setattr(smac_chat, "get_decision_memory_summary", lambda *a, **k: {})


def _write_databases(tmp_path, name, federation, topology="Star", agg="FedAvg"):
    conn = sqlite3.connect(tmp_path / "scenarios.db")
    conn.execute(
        "CREATE TABLE scenarios (name TEXT, status TEXT, start_time TEXT, end_time TEXT, "
        "rounds INTEGER, agg_algorithm TEXT, federation TEXT, topology TEXT, n_nodes INTEGER)"
    )
    conn.execute(
        "INSERT INTO scenarios VALUES (?, 'running', '2026-01-01', NULL, 10, ?, ?, ?, 3)",
        (name, agg, federation, topology),
    )
    conn.commit()
    conn.close()
    conn = sqlite3.connect(tmp_path / "nodes.db")
    conn.execute(
        "CREATE TABLE nodes (scenario TEXT, idx TEXT, role TEXT, neighbors TEXT, round INTEGER, "
        "malicious TEXT, timestamp REAL, ip TEXT, port INTEGER)"
    )
    conn.commit()
    conn.close()


def test_chat_context_reads_architecture_from_the_database(tmp_path, monkeypatch):
    scenario = "nebula_CFL_demo"
    _write_databases(tmp_path, scenario, "CFL")
    _patch_context(monkeypatch)

    ctx = smac_chat.build_chat_context(str(tmp_path / "missing-config"), None, str(tmp_path), scenario, "u", "")

    facts = ctx["architecture_facts"]
    assert facts["federation"] == "CFL"
    assert facts["topology"] == "Star"
    assert facts["source"] == "scenarios.db"
    assert facts["known"] is True
    assert ctx["config"]["federation"] == "CFL"


def test_chat_context_without_any_recorddoes_not_default_to_decentralized(tmp_path, monkeypatch):
    _patch_context(monkeypatch)

    ctx = smac_chat.build_chat_context(str(tmp_path), None, None, "nebula_unknown", "u", "")

    facts = ctx["architecture_facts"]
    assert facts["known"] is False
    assert facts["federation"] is None


def test_snapshots_keep_architecture_facts():
    state = {
        "scenario": "s",
        "architecture_facts": {"federation": "CFL", "known": True},
        "metrics_summary": {"metrics": {}},
    }
    assert smac_chat.shrink_snapshot_for_llm(state)["architecture_facts"]["federation"] == "CFL"
    assert smac_chat._minimal_snapshot_for_llm(state)["architecture_facts"]["federation"] == "CFL"


def test_system_prompts_forbid_inferring_and_defaulting_architecture():
    for prompt in (smac_chat.CHAT_SYSTEM_PROMPT, smac_chat.ANALYZE_SYSTEM_PROMPT):
        assert "architecture_facts" in prompt
        assert "never" in prompt.lower()
    assert "Never answer 'descentralizada' by default." in smac_chat.CHAT_SYSTEM_PROMPT
    assert "central server" in smac_chat.CHAT_SYSTEM_PROMPT


def test_scenario_json_is_still_used_when_the_database_has_no_federation(tmp_path, monkeypatch):
    scenario = "nebula_SDFL_demo"
    cfg_dir = tmp_path / scenario
    cfg_dir.mkdir()
    (cfg_dir / "scenario.json").write_text(
        json.dumps({"federation": "SDFL", "topology": "Fully", "agg_algorithm": "FedAvg", "n_nodes": 3})
    )
    _write_databases(tmp_path, scenario, "")
    _patch_context(monkeypatch)

    ctx = smac_chat.build_chat_context(str(tmp_path), None, str(tmp_path), scenario, "u", "")

    assert ctx["architecture_facts"]["federation"] == "SDFL"
    assert ctx["architecture_facts"]["source"] == "scenario.json"


def test_deterministic_reply_states_the_declared_federation_verbatim():
    state = {
        "scenario": "nebula_CFL_demo",
        "status": "running",
        "config": {"aggregation": "FedAvg", "federation": "CFL"},
        "architecture_facts": {"federation": "CFL", "topology": "Star", "known": True},
        "nodes": [],
    }
    reply = smac_chat.deterministic_reply(state, "¿qué arquitectura tiene?")["reply"]
    assert "CFL" in reply
    assert "descentralizada" not in reply.lower()


def test_deterministic_reply_does_not_default_when_federation_is_undeclared():
    state = {
        "scenario": "nebula_demo",
        "status": "running",
        "config": {"aggregation": "FedAvg"},
        "architecture_facts": {"federation": None, "known": False},
        "nodes": [],
    }
    reply = smac_chat.deterministic_reply(state, "¿qué arquitectura tiene?")["reply"]
    assert "no declara federación" in reply.lower()
    assert "descentralizada" not in reply.lower()
