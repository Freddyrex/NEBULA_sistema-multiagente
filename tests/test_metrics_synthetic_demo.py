"""Capa demo de métricas sintéticas (NEBULA_DEMO_DATA).

Criterios:
- Apagada por defecto: sin la variable no existe ningún escenario demo.
- Con la variable activa, ``summary``/``series`` funcionan sobre ids ``demo_*``
  y devuelven la etiqueta y la advertencia de datos sintéticos.
- Nunca escribe NEBULA_final_report.md ni se mezcla con runs reales.
"""

import os

import pytest

from nebula.frontend.metrics import MetricsService, synthetic


def _svc(tmp_path):
    return MetricsService(
        log_dir=str(tmp_path / "logs"),
        databases_dir=None,
        config_dir=None,
    )


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("NEBULA_DEMO_DATA", raising=False)
    assert synthetic.is_enabled() is False
    assert synthetic.dashboard_rows() == []
    assert synthetic.is_synthetic("demo_fashionmnist_sdfl") is False


def test_enabled_marks_only_demo_ids(monkeypatch):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    assert synthetic.is_synthetic("demo_cifar10_dfl") is True
    assert synthetic.is_synthetic("mi_run_real") is False
    assert synthetic.is_synthetic("demo_no_existe") is False


def test_rows_shape_preserves_six_node_metric_series(monkeypatch):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    rows = synthetic.rows("demo_cifar10_sdfl")
    acc = [r for r in rows if r["metric"] == "accuracy"]
    assert len(acc) == 12 * 6  # 12 rondas x 6 nodos
    per_round = {}
    for r in acc:
        per_round.setdefault(r["round"], []).append(r["value"])
    final = sum(per_round[12]) / len(per_round[12])
    assert final == pytest.approx(0.505, abs=1e-9)


def test_summary_is_labeled_and_writes_no_report(monkeypatch, tmp_path):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    svc = _svc(tmp_path)
    payload, _info = svc.summary("demo_fashionmnist_sdfl")

    meta = payload["scenario"]
    assert meta["synthetic"] is True
    assert meta["measured"] is False
    assert meta["rounds_completed"] == 12
    assert payload["metrics"]["accuracy"]["final"] == pytest.approx(0.874, abs=1e-4)
    assert any("sintétic" in w.lower() for w in payload["warnings"])
    assert not (tmp_path / "logs" / "demo_fashionmnist_sdfl" / "NEBULA_final_report.md").exists()


def test_series_exposes_global_line(monkeypatch, tmp_path):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    svc = _svc(tmp_path)
    rows, info = svc.series("demo_cifar10_dfl", "f1_macro")
    global_rows = [r for r in rows if r["scope"] == "global"]
    assert len(global_rows) == 12
    assert global_rows[-1]["value"] == pytest.approx(0.635, abs=1e-6)
    assert any("sintétic" in w.lower() for w in info["warnings"])


def test_disabled_service_does_not_serve_demo(monkeypatch, tmp_path):
    monkeypatch.delenv("NEBULA_DEMO_DATA", raising=False)
    svc = _svc(tmp_path)
    with pytest.raises(LookupError):
        svc.summary("demo_fashionmnist_sdfl")


def test_monitor_config_and_chat_shapes(monkeypatch):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    nodes = synthetic.monitor_nodes("demo_cifar10_sdfl")
    assert [n["idx"] for n in nodes] == [0, 1, 2, 3, 4, 5]
    assert all(n["scenario_name"] == "demo_cifar10_sdfl" for n in nodes)
    cfg = synthetic.config("demo_cifar10_sdfl")
    assert cfg["n_nodes"] == 6 and cfg["agg_algorithm"] == "SDFL"
    assert cfg["synthetic"] is True

    ctx = synthetic.chat_context("demo_fashionmnist_sdfl")
    assert ctx["synthetic_demo"] is True
    assert ctx["metrics_summary"]["rounds_completed"] == 12
    assert ctx["metrics_summary"]["warnings"]

    reply = synthetic.chat_reply("demo_fashionmnist_sdfl")
    assert "SINTÉTICO" in reply and "87.4%" in reply and "no" in reply.lower()
    assert "sintétic" in synthetic.analysis_text("demo_fashionmnist_sdfl").lower()


def test_chat_context_is_intercepted(monkeypatch):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    from nebula.frontend.smac_chat import build_chat_context, build_panel_state

    ctx = build_chat_context(None, None, None, "demo_cifar10_dfl", "demo", "nebula")
    assert ctx["synthetic_demo"] is True
    state = build_panel_state(None, None, None, "demo_cifar10_dfl", "demo", "nebula")
    assert state["synthetic"] is True
    assert state["status"] == "completed"
    assert len(state["nodes"]) == 6
    assert state["round"] == 12


def test_event_logs_are_marked(monkeypatch, tmp_path):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    written = synthetic.ensure_event_logs(str(tmp_path))
    assert written, "debería escribir event files de TensorBoard"
    for path in written:
        assert os.path.basename(os.path.dirname(os.path.dirname(path))).startswith("demo_")
        assert os.path.isfile(os.path.join(path, ".synthetic_demo"))
        assert any(name.startswith("events.out.tfevents") for name in os.listdir(path))
    # Idempotente: la segunda pasada no reescribe.
    assert synthetic.ensure_event_logs(str(tmp_path)) == []


def test_event_logs_are_removed_when_demo_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("NEBULA_DEMO_DATA", "1")
    written = synthetic.ensure_event_logs(str(tmp_path))
    assert written
    # Un run real (sin marca) nunca se toca.
    real_dir = tmp_path / "nebula_DFL_real" / "metrics" / "participant_0"
    real_dir.mkdir(parents=True)
    (real_dir / "events.out.tfevents.fake").write_text("x")

    monkeypatch.delenv("NEBULA_DEMO_DATA")
    removed = synthetic.cleanup_event_logs(str(tmp_path))
    assert len(removed) == len(written)
    assert all(not os.path.exists(path) for path in written)
    assert real_dir.is_dir()
    # Sin la demo activa, ensure no reescribe nada.
    assert synthetic.ensure_event_logs(str(tmp_path)) == []
