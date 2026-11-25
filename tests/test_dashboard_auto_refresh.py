"""El dashboard refleja el estado de la base de datos sin recargar a mano.

Al terminar o eliminar un escenario la fila cambia en ``scenarios.db``; estas
pruebas cubren las dos piezas que hacen que la página lo muestre sola:
respuestas sin caché y el sondeo del listado que recarga cuando cambia.
"""
import os
import pathlib
import secrets
import sys
import tempfile

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "nebula" / "frontend"
STATIC_DIR = FRONTEND_DIR / "static" / "js" / "dashboard"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(scope="module")
def frontend():
    tmp_dir = tempfile.mkdtemp(prefix="nebula-dashboard-refresh-")
    os.environ["SECRET_KEY"] = secrets.token_hex(16)
    os.environ["NEBULA_FRONTEND_LOG"] = os.path.join(tmp_dir, "frontend.log")
    os.environ["NEBULA_ENV_PATH"] = os.path.join(tmp_dir, "frontend.env")
    import nebula.frontend.app as app_module

    return app_module


def test_dashboard_responses_are_not_cached(frontend):
    from fastapi.responses import JSONResponse

    response = frontend._no_store(JSONResponse({"scenarios_status": "not found in database"}))
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["pragma"] == "no-cache"


def test_dashboard_rows_expose_name_and_status_for_the_baseline():
    template = (FRONTEND_DIR / "templates" / "dashboard.html").read_text()
    assert 'data-scenario-name="{{ scenario.name }}"' in template
    assert 'data-scenario-status="{{ scenario.status or \'\' }}"' in template
    assert "js/dashboard/dashboard.js" in template


def test_dashboard_loads_the_auto_refresh_module():
    dashboard_js = (STATIC_DIR / "dashboard.js").read_text()
    assert "import DashboardAutoRefresh" in dashboard_js
    assert "DashboardAutoRefresh.init()" in dashboard_js


def test_auto_refresh_polls_the_api_and_reloads_only_on_change():
    module = (STATIC_DIR / "auto-refresh.js").read_text()
    assert "export default" in module
    assert "window.NebulaApi" in module
    assert "credentials: 'same-origin'" in module
    assert "cache: 'no-store'" in module
    assert "window.location.reload()" in module
    # Never reload while the operator is typing or a modal is open.
    assert ".modal.show" in module
    assert "textarea" in module


def test_dashboard_api_endpoint_is_registered_in_the_shared_config():
    config_js = (FRONTEND_DIR / "static" / "js" / "nebula-config.js").read_text()
    assert 'dashboard: "/platform/api/dashboard"' in config_js
