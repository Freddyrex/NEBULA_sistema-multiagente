"""Linaje de escenarios: el chat solo hereda el hilo de sus ancestros.

Cubre el helper ``scenario_ancestors`` (backend) y el endpoint
``GET /platform/smac/lineage`` que consume el chat flotante.
"""
import asyncio
import json
import os
import pathlib
import sys
import tempfile

import pytest
from fastapi import HTTPException

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "nebula" / "frontend"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="nebula-chat-lineage-")
_ENV_KEYS = ("SECRET_KEY", "NEBULA_FRONTEND_LOG", "NEBULA_ENV_PATH")
_PREVIOUS_ENV = {key: os.environ.get(key) for key in _ENV_KEYS}

os.environ.update({"SECRET_KEY": "chat-lineage-tests"})
os.environ["NEBULA_FRONTEND_LOG"] = os.path.join(_TMP_DIR, "frontend.log")
os.environ["NEBULA_ENV_PATH"] = os.path.join(_TMP_DIR, "frontend.env")
os.environ.setdefault("NEBULA_CONTROLLER_HOST", "127.0.0.1")

_PREVIOUS_CWD = os.getcwd()
os.chdir(FRONTEND_DIR)
try:
    from nebula.frontend import app as frontend_app
finally:
    os.chdir(_PREVIOUS_CWD)
    for key, value in _PREVIOUS_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

from nebula.frontend.smac_api import SmacDeps, scenario_ancestors  # noqa: E402


class _Request:
    """Minimal request stub: only ``query_params`` is used by the endpoint."""

    def __init__(self, scenario=None):
        self.query_params = {} if scenario is None else {"scenario": scenario}


def _deps(tmp):
    return SmacDeps(
        config_dir=tmp,
        log_dir=tmp,
        databases_dir=None,
        controller_host="h",
        controller_port=1,
        controller_name="c",
        api_key="",
    )


def _write_scenario(tmp, scenario, payload):
    folder = os.path.join(tmp, scenario)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "scenario.json"), "w") as f:
        json.dump(payload, f)


def test_ancestors_follow_the_parent_chain():
    with tempfile.TemporaryDirectory() as tmp:
        _write_scenario(tmp, "child", {"parent_scenario": "parent"})
        _write_scenario(tmp, "parent", {"resume_from": {"scenario": "grandparent", "checkpoint_round": 3}})
        out = scenario_ancestors(_deps(tmp), "child")
        # Del más antiguo al más cercano.
        assert out["ancestors"] == ["grandparent", "parent"]
        assert out["parent"] == "parent"
        assert out["scenario"] == "child"


def test_ancestors_are_empty_without_lineage():
    with tempfile.TemporaryDirectory() as tmp:
        _write_scenario(tmp, "solo", {"rounds": 3})
        out = scenario_ancestors(_deps(tmp), "solo")
        assert out["ancestors"] == []
        assert out["parent"] is None


def test_ancestors_of_an_unknown_scenario_are_empty():
    with tempfile.TemporaryDirectory() as tmp:
        out = scenario_ancestors(_deps(tmp), "no_existe")
        assert out["ancestors"] == []
        assert out["parent"] is None


def test_endpoint_requires_a_session():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(frontend_app.smac_lineage(_Request("child"), {}))
    assert exc.value.status_code == 401


def test_endpoint_requires_the_scenario_param():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(frontend_app.smac_lineage(_Request(), {"user": "admin"}))
    assert exc.value.status_code == 400


def test_endpoint_returns_the_ancestors(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        _write_scenario(tmp, "child", {"parent_scenario": "parent"})
        monkeypatch.setattr(frontend_app.settings, "config_dir", tmp)
        monkeypatch.setattr(frontend_app.settings, "log_dir", tmp)
        out = asyncio.run(frontend_app.smac_lineage(_Request("child"), {"user": "admin"}))
        assert out["scenario"] == "child"
        assert out["ancestors"] == ["parent"]
        assert out["parent"] == "parent"
