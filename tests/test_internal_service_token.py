"""Internal service-token wiring between the frontend, controller and participants."""

import os
import secrets
from types import SimpleNamespace

from app.deployer import Deployer
from nebula.addons.reporter import Reporter
from nebula.utils import EnvUtils


class _FakeDockerApi:
    def __init__(self):
        self.containers = []

    def create_host_config(self, **kwargs):
        return kwargs

    def create_networking_config(self, *args, **kwargs):
        return kwargs

    def create_endpoint_config(self, **kwargs):
        return kwargs

    def create_container(self, **kwargs):
        self.containers.append(kwargs)
        return "container-id"

    def start(self, container_id):
        return None


class _FakeDockerClient:
    def __init__(self):
        self.api = _FakeDockerApi()


def _deployer(env_path):
    deployer = object.__new__(Deployer)
    deployer.env_path = str(env_path)
    deployer.production = False
    deployer.advanced_analytics = False
    deployer.root_path = "/nebula"
    deployer.host_platform = "unix"
    deployer.controller_port = 5050
    deployer.frontend_port = 8080
    deployer.statistics_port = 8081
    deployer.grafana_port = 6040
    deployer.loki_port = 3100
    deployer.waf_port = 6000
    deployer.controller_host = "test_nebula-controller"
    deployer.databases_dir = "/nebula/app/databases"
    deployer.gpu_available = False
    deployer.admin_user = "admin"
    deployer.admin_password = secrets.token_hex(8)
    return deployer


def test_persist_values_replaces_keys_without_duplicates(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("SECRET_KEY=abc\nNEBULA_CONTROLLER_TOKEN=old\nOTHER=1\n")

    assert EnvUtils.persist_values(env_path, {"NEBULA_CONTROLLER_TOKEN": "new"})

    content = env_path.read_text()
    assert content.count("NEBULA_CONTROLLER_TOKEN=") == 1
    assert "NEBULA_CONTROLLER_TOKEN=new" in content
    assert "SECRET_KEY=abc" in content
    assert "OTHER=1" in content


def test_resolve_controller_token_generates_and_reuses_a_persistent_value(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text("SECRET_KEY=abc\n")
    monkeypatch.setenv("NEBULA_CONTROLLER_TOKEN", "")
    deployer = _deployer(env_path)

    token = deployer._resolve_controller_token()

    assert len(token) == 64
    assert EnvUtils.read_env_file(env_path)["NEBULA_CONTROLLER_TOKEN"] == token

    monkeypatch.delenv("NEBULA_CONTROLLER_TOKEN", raising=False)
    assert deployer._resolve_controller_token() == token


def test_deployer_injects_the_same_token_into_frontend_and_controller(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text("SECRET_KEY=abc\n")
    monkeypatch.setenv("NEBULA_CONTROLLER_TOKEN", "")
    monkeypatch.setenv("NEBULA_CONTROLLER_NAME", "test")
    monkeypatch.setattr("app.deployer.DockerUtils.create_docker_network", lambda _name: "192.168.50")
    monkeypatch.setattr("app.deployer.subprocess.check_call", lambda _command: None)

    client = _FakeDockerClient()
    monkeypatch.setattr("app.deployer.docker.from_env", lambda: client)
    deployer = _deployer(env_path)

    deployer.run_frontend()
    deployer.run_controller()

    assert len(client.api.containers) == 2
    frontend_environment = client.api.containers[0]["environment"]
    controller_environment = client.api.containers[1]["environment"]
    assert frontend_environment["NEBULA_CONTROLLER_TOKEN"]
    assert frontend_environment["NEBULA_CONTROLLER_TOKEN"] == controller_environment["NEBULA_CONTROLLER_TOKEN"]


def test_controller_forwards_the_service_token_to_the_frontend(monkeypatch):
    from nebula.controller import controller as controller_module

    token = secrets.token_hex(16)
    monkeypatch.setenv("NEBULA_CONTROLLER_TOKEN", token)

    assert controller_module._frontend_service_headers() == {"X-NEBULA-Token": token}


def test_reporter_sends_the_controller_token(monkeypatch):
    config = SimpleNamespace(
        participant={
            "device_args": {"idx": 1},
            "reporter_args": {"report_frequency": 1, "grace_time_reporter": 0},
            "scenario_args": {"controller": "controller:5050", "name": "scenario"},
        }
    )
    reporter = Reporter(config, trainer=None)

    service_token = secrets.token_hex(16)
    monkeypatch.setenv("NEBULA_CONTROLLER_TOKEN", service_token)
    assert reporter._controller_headers()["X-NEBULA-Token"] == service_token

    monkeypatch.delenv("NEBULA_CONTROLLER_TOKEN", raising=False)
    config_token = secrets.token_hex(16)
    config.participant["scenario_args"]["controller_token"] = config_token
    assert reporter._controller_headers()["X-NEBULA-Token"] == config_token


def test_reporter_omits_the_token_when_none_is_configured(monkeypatch):
    config = SimpleNamespace(
        participant={
            "device_args": {"idx": 1},
            "reporter_args": {"report_frequency": 1, "grace_time_reporter": 0},
            "scenario_args": {"controller": "controller:5050", "name": "scenario"},
        }
    )
    reporter = Reporter(config, trainer=None)
    monkeypatch.setenv("NEBULA_CONTROLLER_TOKEN", "")

    assert "X-NEBULA-Token" not in reporter._controller_headers()
    assert not os.environ.get("NEBULA_CONTROLLER_TOKEN")
