"""Sprint 8: la conversación del operador continúa entre simulaciones.

Criterios:
- Cada intercambio (pregunta + respuesta) queda persistido por usuario.
- Al abrir una simulación nueva, el snapshot del LLM lleva el hilo anterior
  (`conversation.messages` + `conversation.carried`).
- El arrastre usa **solo el linaje** (ancestros): una simulación derivada
  continúa la conversación de su padre; una simulación sin linaje tiene su
  propia conversación (no hereda el hilo de ninguna otra).
- El hilo de un usuario no se mezcla con el de otro.
- El snapshot encogido (anti-413) mantiene el hilo recortado.
"""
import copy
import json
import os
import sqlite3
import tempfile

from nebula.frontend.conversation import (
    append_exchange,
    build_conversation_context,
    load_conversation,
)
from nebula.frontend.smac_chat import shrink_snapshot_for_llm


def _ask(log_dir, user, scenario, question, answer, actions=None):
    assert append_exchange(log_dir, user, scenario, question, answer, actions)


def _seed_scenarios_db(tmp, names):
    """Minimal ``scenarios.db`` so the metrics digest (and the lineage) resolve."""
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
                (name, "admin", name, "running", "01/01/2026 10:00:00", "", "cnn", "mnist", 10, "FedAvg", 2)
                for name in names
            ],
        )
        conn.commit()


def _write_scenario_json(tmp, scenario, payload):
    folder = os.path.join(tmp, scenario)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "scenario.json"), "w") as f:
        json.dump(payload, f)


def test_exchange_is_persisted_per_user():
    with tempfile.TemporaryDirectory() as tmp:
        _ask(tmp, "admin", "alpha", "¿cómo va?", "Todo bien")
        entries = load_conversation(tmp, "admin")
        assert [e["role"] for e in entries] == ["user", "agent"]
        assert entries[0]["text"] == "¿cómo va?"
        assert entries[1]["text"] == "Todo bien"
        assert entries[0]["scenario"] == "alpha"
        # Otro usuario no ve el hilo ajeno.
        assert load_conversation(tmp, "otro") == []


def test_persisted_file_lives_in_conversations_dir():
    with tempfile.TemporaryDirectory() as tmp:
        _ask(tmp, "Admin", "alpha", "hola", "hola")
        assert os.path.isfile(os.path.join(tmp, "_conversations", "admin.json"))


def test_unrelated_scenario_does_not_carry_previous_thread():
    """Sin linaje, cada escenario tiene su propia conversación."""
    with tempfile.TemporaryDirectory() as tmp:
        _ask(tmp, "admin", "alpha", "propón 20 rondas", "uso 20 rondas")
        _ask(tmp, "admin", "alpha", "¿y el agregador?", "Krum")
        # Simulación nueva sin linaje: no hereda el hilo de alpha.
        ctx = build_conversation_context(tmp, "admin", "beta")
        assert ctx["messages"] == []
        assert ctx["carried"] == []
        assert ctx["carried_from"] is None
        assert ctx["thread"] == []
        # Al hablar en beta, el hilo nuevo es solo el suyo.
        _ask(tmp, "admin", "beta", "aplicado, ¿y ahora?", "sí")
        ctx2 = build_conversation_context(tmp, "admin", "beta")
        assert [m["text"] for m in ctx2["messages"]] == ["aplicado, ¿y ahora?", "sí"]
        assert ctx2["carried"] == []
        assert ctx2["carried_from"] is None
        assert [m["text"] for m in ctx2["thread"]] == ["aplicado, ¿y ahora?", "sí"]
        # Alpha no secontamination con beta.
        ctx3 = build_conversation_context(tmp, "admin", "alpha")
        assert [m["text"] for m in ctx3["messages"]] == [
            "propón 20 rondas", "uso 20 rondas", "¿y el agregador?", "Krum",
        ]


def test_lineage_ancestors_drive_the_carry_over():
    with tempfile.TemporaryDirectory() as tmp:
        _ask(tmp, "admin", "alpha", "resumen de alpha", "ok alpha")
        _ask(tmp, "admin", "beta", "resumen de beta", "ok beta")
        chain = [{"scenario": "beta", "parent": "alpha", "checkpoint_round": 4}]
        ctx = build_conversation_context(tmp, "admin", "beta", chain=chain)
        # El linaje manda: lo arrastrado es el ancestro, no el más reciente.
        assert ctx["carried_from"] == "alpha"
        assert [m["text"] for m in ctx["carried"]] == ["resumen de alpha", "ok alpha"]
        assert [m["text"] for m in ctx["messages"]] == ["resumen de beta", "ok beta"]
        # El hilo ordena primero lo arrastrado y luego lo del escenario actual.
        assert [m["text"] for m in ctx["thread"]] == [
            "resumen de alpha", "ok alpha", "resumen de beta", "ok beta",
        ]


def test_lineage_ignores_scenarios_outside_the_ancestry():
    """Un escenario hermano (mismo padre, otro hijo) no se arrastra."""
    with tempfile.TemporaryDirectory() as tmp:
        _ask(tmp, "admin", "alpha", "resumen de alpha", "ok alpha")
        _ask(tmp, "admin", "gamma", "resumen de gamma", "ok gamma")
        chain = [{"scenario": "beta", "parent": "alpha", "checkpoint_round": 4}]
        ctx = build_conversation_context(tmp, "admin", "beta", chain=chain)
        assert [m["text"] for m in ctx["carried"]] == ["resumen de alpha", "ok alpha"]
        assert ctx["messages"] == []


def test_general_thread_belongs_to_the_general_section():
    with tempfile.TemporaryDirectory() as tmp:
        _ask(tmp, "admin", "", "crea un escenario nuevo", "listo")
        # El hilo general es el de la sección sin escenario…
        ctx = build_conversation_context(tmp, "admin", "")
        assert [m["text"] for m in ctx["messages"]] == ["crea un escenario nuevo", "listo"]
        # …y no se arrastra a un escenario sin linaje.
        ctx2 = build_conversation_context(tmp, "admin", "gamma")
        assert ctx2["carried"] == []
        assert ctx2["carried_from"] is None


def test_conversation_is_capped_and_shrunk():
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(40):
            _ask(tmp, "admin", "alpha", f"pregunta {i}", f"respuesta {i}")
        ctx = build_conversation_context(tmp, "admin", "alpha")
        assert len(ctx["messages"]) <= 20
        slim = shrink_snapshot_for_llm({"conversation": ctx})
        assert len(slim["conversation"]["messages"]) <= 8
        assert len(slim["conversation"]["carried"]) <= 6
        assert len(slim["conversation"]["thread"]) <= 12


def test_missing_log_dir_is_safe():
    ctx = build_conversation_context(None, "admin", "alpha")
    assert ctx == {
        "messages": [],
        "carried": [],
        "thread": [],
        "carried_from": None,
        "scenarios": [],
    }


def test_handle_ask_persists_and_carries_the_thread():
    """El intercambio se guarda; el hijo (por linaje) lo recibe como arrastrado."""
    import asyncio

    from nebula.frontend import smac_api, smac_chat
    from nebula.frontend.smac_api import SmacDeps, handle_ask

    seen: list[dict] = []

    async def fake_ask(message, context, api_key, **kwargs):
        # Copia: el snapshot cacheado se refresca in-place tras persistir el
        # intercambio, así que hay que fijarlo en el momento de la llamada.
        seen.append(copy.deepcopy(context.get("conversation") or {}))
        return {"reply": "Propongo 20 rondas.", "actions": [], "sources": []}

    real = smac_api.ask_gemini
    smac_api.ask_gemini = fake_ask
    smac_chat._RATE_BUCKETS.clear()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            _seed_scenarios_db(tmp, ["alpha_ln", "beta_ln", "gamma_ln"])
            # beta_ln deriva de alpha_ln; gamma_ln no tiene linaje.
            _write_scenario_json(tmp, "beta_ln", {"parent_scenario": "alpha_ln"})
            deps = SmacDeps(
                config_dir=tmp, log_dir=tmp, databases_dir=tmp,
                controller_host="h", controller_port=1, controller_name="c", api_key="",
            )
            session = {"user": "admin", "role": "admin"}
            status, out = asyncio.run(handle_ask(deps, session, "¿cuántas rondas?", "alpha_ln"))
            assert status == 200 and out["reply"]
            # El hilo quedó persistido…
            entries = load_conversation(tmp, "admin")
            assert [e["text"] for e in entries] == ["¿cuántas rondas?", "Propongo 20 rondas."]

            # …y la simulación derivada (linaje) lo recibe como contexto arrastrado.
            status2, _ = asyncio.run(handle_ask(deps, session, "aplicado", "beta_ln"))
            assert status2 == 200
            conv = seen[-1]
            assert conv["carried_from"] == "alpha_ln"
            assert [m["text"] for m in conv["carried"]] == [
                "¿cuántas rondas?", "Propongo 20 rondas.",
            ]
            # El mensaje en curso va aparte (no forma parte del contexto).
            assert conv["messages"] == []

            # Un escenario sin linaje no recibe el hilo de otro.
            status3, _ = asyncio.run(handle_ask(deps, session, "hola", "gamma_ln"))
            assert status3 == 200
            conv2 = seen[-1]
            assert conv2["carried"] == []
            assert conv2["carried_from"] is None

            # Segunda pregunta en beta_ln: ya se ve el hilo de beta_ln.
            status4, _ = asyncio.run(handle_ask(deps, session, "¿y ahora?", "beta_ln"))
            assert status4 == 200
            assert [m["text"] for m in seen[-1]["messages"]] == [
                "aplicado", "Propongo 20 rondas.",
            ]
    finally:
        smac_api.ask_gemini = real
        smac_chat._RATE_BUCKETS.clear()
