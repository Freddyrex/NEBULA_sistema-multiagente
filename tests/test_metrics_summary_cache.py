"""Regresión: ``rounds_completed`` sobrevive a la caché del digest.

El digest se cachea por (mtime, flags). En un cache hit el ``scenario_meta``
recién construido trae ``rounds_completed=None``; sin restaurarlo desde el
digest cacheado, la UI y el agente pierden las rondas completadas.
"""
import pandas as pd
import pytest

from nebula.frontend.metrics import service as service_mod
from nebula.frontend.metrics.providers import ProviderResult
from nebula.frontend.metrics.service import SERIES_COLUMNS, MetricsService


def _frame(rounds=3):
    rows = [
        {
            "metric": "accuracy",
            "scope": "node",
            "node_id": 0,
            "round": r,
            "value": 0.5 + 0.1 * r,
            "ts": f"2026-01-01T00:0{r}:00Z",
        }
        for r in range(rounds)
    ]
    return pd.DataFrame(rows, columns=SERIES_COLUMNS)


@pytest.fixture()
def service(monkeypatch):
    scenario = "nebula_TEST_cache_rounds"
    svc = MetricsService(log_dir=None, databases_dir=None, config_dir=None)

    monkeypatch.setattr(
        svc,
        "scenario_meta",
        lambda name: {
            "id": scenario,
            "status": "completed",
            "rounds_total": 3,
            "rounds_completed": None,
            "nodes": [],
        },
    )
    monkeypatch.setattr(svc.provider, "mtime", lambda name: 123.0)
    monkeypatch.setattr(svc, "_frames", lambda name: (_frame(3), []))
    monkeypatch.setattr(svc, "events", lambda *a, **k: [])
    monkeypatch.setattr(svc, "lineage", lambda name: {"chain": [], "parent": None, "depth": 0})
    monkeypatch.setattr(svc, "ensure_final_report", lambda *a, **k: None)
    service_mod._DIGEST_CACHE.pop(scenario, None)
    yield svc, scenario
    service_mod._DIGEST_CACHE.pop(scenario, None)


def test_rounds_completed_on_cache_hit(service):
    svc, scenario = service

    cold, cold_info = svc.summary(scenario)
    warm, warm_info = svc.summary(scenario)

    assert cold_info["cached"] is False
    assert warm_info["cached"] is True
    assert cold["scenario"]["rounds_completed"] == 2
    assert warm["scenario"]["rounds_completed"] == 2


def test_frames_cached_across_series_calls(monkeypatch):
    """summary + Nxseries + repeticiones = una sola lectura de disco por mtime."""
    scenario = "nebula_TEST_frames_cache"
    svc = MetricsService(log_dir=None, databases_dir=None, config_dir=None)
    calls = {"n": 0}

    rows = [
        {"metric": m, "scope": "node", "node_id": 0, "round": r,
         "value": 0.5 + 0.01 * r, "ts": f"2026-01-01T00:0{r}:00Z"}
        for m in ("accuracy", "loss")
        for r in range(3)
    ]

    def fake_load(name):
        calls["n"] += 1
        return ProviderResult(rows=list(rows), warnings=[], participants=[0])

    monkeypatch.setattr(svc.provider, "mtime", lambda name: 42.0)
    monkeypatch.setattr(svc.provider, "scenario_dir", lambda name: "/data/" + name)
    monkeypatch.setattr(svc.provider, "load", fake_load)
    monkeypatch.setattr(svc, "lineage", lambda name: {"chain": [], "parent": None, "depth": 0})
    service_mod._FRAMES_CACHE.clear()
    try:
        svc.series(scenario, "accuracy")
        svc.series(scenario, "loss")
        svc.series(scenario, "accuracy")
        svc.available_metrics(scenario)
        assert calls["n"] == 1

        # Si cambia el mtime del escenario, se vuelve a leer una vez.
        monkeypatch.setattr(svc.provider, "mtime", lambda name: 43.0)
        svc.series(scenario, "accuracy")
        assert calls["n"] == 2
    finally:
        service_mod._FRAMES_CACHE.clear()
