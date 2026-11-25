"""Contexto de plataforma: dashboard, catálogo de escenarios y comparación."""
import asyncio
import os
import sqlite3
import tempfile

from nebula.frontend.smac_api import SmacDeps, handle_ask

PAGES = [
    {"id": "dashboard", "path": "/platform/dashboard", "purpose": "Scenario dashboard.", "scenario": False},
    {
        "id": "dashboard_scenario_monitor",
        "path": "/platform/dashboard/{scenario_name}/monitor",
        "purpose": "Monitoring information for a scenario.",
        "scenario": True,
    },
    {
        "id": "dashboard_statistics",
        "path": "/platform/dashboard/statistics/",
        "purpose": "TensorBoard statistics page for all experiments.",
        "scenario": False,
    },
    {
        "id": "dashboard_scenario_statistics",
        "path": "/platform/dashboard/{scenario_name}/statistics/",
        "purpose": "TensorBoard statistics page for one scenario.",
        "scenario": True,
    },
    {"id": "dashboard_deployment", "path": "/platform/dashboard/deployment/", "purpose": "Deployment.", "scenario": False},
]


def _deps(tmp):
    return SmacDeps(
        config_dir=tmp,
        log_dir=tmp,
        databases_dir=tmp,
        controller_host="h",
        controller_port=1,
        controller_name="c",
        api_key="",
        pages=list(PAGES),
    )


def _seed_scenarios(tmp):
    db = os.path.join(tmp, "scenarios.db")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE scenarios ("
            "name TEXT, username TEXT, title TEXT, status TEXT, start_time TEXT, "
            "end_time TEXT, model TEXT, dataset TEXT, rounds INTEGER, "
            "agg_algorithm TEXT, n_nodes INTEGER)"
        )
        conn.executemany(
            "INSERT INTO scenarios VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("demo", "op", "Demo", "running", "01/01/2026 10:00:00", "", "cnn", "mnist", 10, "FedAvg", 3),
                ("other", "op", "Other", "completed", "02/01/2026 10:00:00", "", "mlp", "cifar", 20, "Krum", 4),
            ],
        )
        conn.commit()


def _ask(message, scenario="", page="", answer=None):
    from nebula.frontend import smac_api, smac_chat

    captured = {}
    real = smac_api.ask_gemini

    async def fake_ask(_message, context, *a, **k):
        captured.update(context)
        return answer

    smac_api.ask_gemini = fake_ask
    smac_chat._pending_actions.clear()
    smac_chat._RATE_BUCKETS.clear()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            _seed_scenarios(tmp)
            status, out = asyncio.run(
                handle_ask(
                    _deps(tmp),
                    {"user": "op", "role": "admin"},
                    message,
                    scenario,
                    page=page,
                )
            )
    finally:
        smac_api.ask_gemini = real
        smac_chat._pending_actions.clear()
        smac_chat._RATE_BUCKETS.clear()
    return status, out, captured


def test_dashboard_context_has_scenarios_and_no_chat_history():
    status, out, context = _ask(
        "¿dónde están los escenarios?",
        page="/platform/dashboard",
        answer={
            "reply": "Aquí tienes el panel.",
            "actions": [
                {
                    "kind": "navigate",
                    "params": {"target": "dashboard"},
                    "description": "Abrir escenarios",
                }
            ],
            "sources": [],
        },
    )
    assert status == 200
    assert context["scope"] == "dashboard"
    assert context["page"]["id"] == "dashboard"
    assert [s["name"] for s in context["scenarios"]] == ["other", "demo"]
    assert "conversation" not in context
    navs = [a for a in out["actions"] if a.get("kind") == "navigate"]
    assert len(navs) == 1
    assert navs[0]["params"]["url"] == "/platform/dashboard"


def test_dashboard_can_open_a_named_scenario_page():
    status, out, _ = _ask(
        "abre el monitor de demo",
        page="/platform/dashboard",
        answer={
            "reply": "Abro demo.",
            "actions": [
                {
                    "kind": "navigate",
                    "params": {"target": "dashboard_scenario_monitor", "scenario": "demo"},
                    "description": "Monitor de demo",
                }
            ],
            "sources": [],
        },
    )
    assert status == 200
    navs = [a for a in out["actions"] if a.get("kind") == "navigate"]
    assert len(navs) == 1
    assert navs[0]["params"]["url"] == "/platform/dashboard/demo/monitor"


def test_dashboard_rejects_an_unauthorized_scenario_target():
    status, out, _ = _ask(
        "abre el monitor de secret",
        page="/platform/dashboard",
        answer={
            "reply": "Vale.",
            "actions": [
                {
                    "kind": "navigate",
                    "params": {"target": "dashboard_scenario_monitor", "scenario": "secret"},
                    "description": "Monitor",
                }
            ],
            "sources": [],
        },
    )
    assert status == 200
    assert all(a.get("kind") != "navigate" for a in out["actions"])


def test_comparison_page_gets_all_scenarios():
    status, _, context = _ask(
        "compara demo con other",
        scenario="demo",
        page="/platform/dashboard/statistics/",
        answer={"reply": "Comparo.", "actions": [], "sources": []},
    )
    assert status == 200
    assert context["scope"] == "comparison"
    assert context["page"]["id"] == "dashboard_statistics"
    assert [s["name"] for s in context["scenarios"]] == ["other", "demo"]


def test_no_scenario_dashboard_intent_has_deterministic_navigation():
    status, out, _ = _ask("¿dónde están los escenarios?", page="/platform/dashboard", answer=None)
    assert status == 200
    assert out["degraded"] is True
    navs = [a for a in out["actions"] if a.get("kind") == "navigate"]
    assert len(navs) == 1
    assert navs[0]["params"]["url"] == "/platform/dashboard"
