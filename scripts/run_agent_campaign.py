#!/usr/bin/env python3
"""Run the bounded 3-dataset × 3-federation NEBULA agent campaign.

Credentials are read from NEBULA_CAMPAIGN_USER / NEBULA_CAMPAIGN_PASSWORD or
from app/.env at runtime. They are never written to the campaign log.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN = [(ds, fed) for ds in ("MNIST", "FASHIONMNIST", "CIFAR10")
            for fed in ("DFL", "CFL", "SDFL")]
# The benchmark is fixed to 12 rounds with six benign participants. Only a
# compatible in-run aggregator switch is safe to auto-confirm. Stop, exclude,
# rollback, and architecture actions would invalidate or shorten the run.
SAFE_AGENT_ACTIONS = {"select_aggregator"}


def _dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip().strip("\"'")
            values[key.strip()] = value
    except OSError:
        pass
    return values


class Nebula:
    def __init__(self, base: str, username: str, password: str):
        self.base = base.rstrip("/")
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.username = username
        self._login(password)

    def request(self, path: str, method: str = "GET", body: Any = None) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=30) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise RuntimeError(f"HTTP 401 en {path}; revisa el acceso de la sesión") from None
            detail = ""
            try:
                detail = json.loads(exc.read()).get("detail", "")
            except Exception:
                pass
            raise RuntimeError(f"HTTP {exc.code} en {path}: {detail or 'solicitud rechazada'}") from None
        if not payload:
            return None
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return payload.decode(errors="replace")

    def _login(self, password: str) -> None:
        form = urllib.parse.urlencode({"user": self.username, "password": password}).encode()
        req = urllib.request.Request(self.base + "/platform/login", data=form,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with self.opener.open(req, timeout=20) as response:
                payload = json.loads(response.read() or b"{}")
        except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
            raise RuntimeError("No fue posible iniciar sesión; verifica las credenciales locales") from None
        if not list(self.cookies):
            raise RuntimeError(str(payload.get("message", "Login de NEBULA no confirmado")))


def scenario_payload(dataset: str, federation: str, index: int) -> dict[str, Any]:
    topology = "Star" if federation == "CFL" else "Fully"
    node_count = 6
    nodes: dict[str, dict[str, Any]] = {}
    nodes_graph: dict[str, dict[str, Any]] = {}
    matrix = [[0 for _ in range(node_count)] for _ in range(node_count)]
    for i in range(node_count):
        role = "server" if federation == "CFL" and i == 0 else "trainer"
        neighbors = [str(j) for j in range(node_count) if j != i and
                     (federation != "CFL" or i == 0 or j == 0)]
        links = [{"source": i, "target": int(j)} for j in neighbors if i < int(j)]
        nodes[str(i)] = {
            "id": str(i), "ip": "127.0.0.1", "port": str(45000 + i), "role": role,
            "malicious": False, "proxy": False, "start": i == 0,
            "neighbors": neighbors, "links": links,
        }
        nodes_graph[str(i)] = {"id": str(i), "role": role, "malicious": False,
                               "proxy": False, "start": i == 0}
        for neighbor in neighbors:
            matrix[i][int(neighbor)] = 1
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return {
        "scenario_title": f"agent_campaign_{index:02d}_{dataset}_{federation}_{stamp}",
        "scenario_description": "Campaña controlada del agente: 12 rondas, sin nodos anómalos.",
        "deployment": "docker", "federation": federation, "topology": topology,
        "nodes": nodes, "nodes_graph": nodes_graph, "n_nodes": node_count, "matrix": matrix,
        "dataset": dataset, "iid": False, "partition_selection": "dirichlet",
        "partition_parameter": 0.5, "model": "MLP", "agg_algorithm": "FedAvg",
        "rounds": 12, "epochs": 1, "batch_size": 32, "accelerator": "cpu", "gpu_id": [],
        "attack_params": {"attacks": "No Attack"}, "mobility": False,
        "network_simulation": False, "report_status_data_queue": True,
        "adaptive_agent": {
            "multi_agent": True, "exec_interpreter": True,
            "aggregator_suggestions": True, "architecture_suggestions": False,
            "pause_on_suggestion": False, "aggregator_auto": False,
        },
    }


def _scenario_rows(client: Nebula) -> list[dict[str, Any]]:
    data = client.request("/platform/api/scenarios") or {}
    rows = data.get("scenarios", []) if isinstance(data, dict) else data
    return rows if isinstance(rows, list) else []


def _scenario_name(row: dict[str, Any]) -> str:
    return str(row.get("name") or row.get("scenario_name") or row.get("id") or "")


def _find_run(client: Nebula, title: str, old_names: set[str]) -> str | None:
    rows = _scenario_rows(client)
    for row in rows:
        if str(row.get("title") or row.get("scenario_title") or "") == title:
            return _scenario_name(row) or None
    fresh = [row for row in rows if _scenario_name(row) and _scenario_name(row) not in old_names]
    for row in fresh:
        if title.lower().replace("_", " ") in str(row).lower().replace("_", " "):
            return _scenario_name(row)
    return None


def _find_campaign_index(client: Nebula, index: int) -> tuple[str, str] | None:
    prefix = f"agent_campaign_{index:02d}_"
    for row in _scenario_rows(client):
        title = str(row.get("title") or row.get("scenario_title") or "")
        name = _scenario_name(row)
        if title.startswith(prefix) and name:
            return title, name
    return None


def _run_state(client: Nebula, name: str) -> dict[str, Any]:
    try:
        data = client.request("/platform/api/scenarios/" + urllib.parse.quote(name, safe="") + "/summary")
        if isinstance(data, dict):
            return data
    except RuntimeError:
        pass
    data = client.request("/platform/smac/state?scenario=" + urllib.parse.quote(name, safe=""))
    return data if isinstance(data, dict) else {}


def _status_round(state: dict[str, Any]) -> tuple[str, int]:
    sc = state.get("scenario") if isinstance(state.get("scenario"), dict) else state
    status = str(sc.get("status") or state.get("status") or "unknown").lower()
    round_ = sc.get("rounds_completed", sc.get("round", state.get("round", 0)))
    try:
        return status, int(round_ or 0)
    except (TypeError, ValueError):
        return status, 0


def _accept_actions(client: Nebula, scenario: str, actions: list[dict[str, Any]], log) -> list[str]:
    redirects: list[str] = []
    for action in actions:
        action_id = action.get("id")
        kind = str(action.get("kind") or "")
        if not action_id or kind not in SAFE_AGENT_ACTIONS:
            continue
        result = client.request("/platform/smac/chat/confirm", "POST", {
            "id": action_id, "confirm": True, "confirm_name": scenario,
        })
        ok = bool((result or {}).get("ok")) if isinstance(result, dict) else False
        log({"event": "agent_action", "scenario": scenario, "kind": kind,
             "accepted": ok, "detail": (result or {}).get("detail", "") if isinstance(result, dict) else ""})
        if isinstance(result, dict) and result.get("redirect"):
            redirects.append(str(result["redirect"]))
    return redirects


def run_campaign(base: str, username: str, password: str, log_path: Path, poll_s: int,
                 timeout_s: int, dry_run: bool, resume_existing: bool = False,
                 retry_first: bool = False, retry_second: bool = False) -> int:
    plan = [scenario_payload(ds, fed, i + 1) for i, (ds, fed) in enumerate(CAMPAIGN)]
    if retry_first:
        plan.append(scenario_payload("MNIST", "DFL", len(plan) + 1))
    if retry_second:
        plan.append(scenario_payload("MNIST", "CFL", len(plan) + 1))
    if dry_run:
        print(json.dumps(plan, indent=2))
        return 0

    log_path.parent.mkdir(parents=True, exist_ok=True)
    def log(event: dict[str, Any]) -> None:
        event["time"] = datetime.now().astimezone().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        print(json.dumps(event, ensure_ascii=False), flush=True)

    client = Nebula(base, username, password)
    old_names = {_scenario_name(row) for row in _scenario_rows(client)}
    if resume_existing:
        log({"event": "campaign_monitor_resumed", "count": len(plan)})
        retry_items = []
        if retry_first and not _find_campaign_index(client, 10):
            retry_items.append(plan[9])
        if retry_second and not _find_campaign_index(client, 11):
            retry_items.append(plan[10])
        if retry_items:
            client.request("/platform/dashboard/deployment/run", "POST", retry_items)
            log({"event": "retry_queued", "titles": [item["scenario_title"] for item in retry_items]})
    else:
        client.request("/platform/dashboard/deployment/run", "POST", plan)
        log({"event": "campaign_queued", "count": len(plan)})
    titles = {item["scenario_title"]: item for item in plan}
    for index, title in enumerate(titles, start=1):
        deadline = time.monotonic() + timeout_s
        name = None
        while name is None:
            if resume_existing:
                found = _find_campaign_index(client, index)
                if found:
                    title, name = found
            else:
                name = _find_run(client, title, old_names)
            if name:
                break
            if time.monotonic() > deadline:
                log({"event": "timeout_waiting_to_start", "title": title})
                return 2
            time.sleep(poll_s)
        old_names.add(name)
        log({"event": "scenario_started", "title": title, "scenario": name})
        last_agent_round = -1
        while True:
            if time.monotonic() > deadline:
                log({"event": "timeout", "scenario": name})
                return 2
            state = _run_state(client, name)
            status, round_ = _status_round(state)
            # Ask the multi-agent operator at each pair of completed rounds.
            if round_ >= 2 and round_ % 2 == 0 and last_agent_round != round_:
                last_agent_round = round_
                answer = client.request("/platform/smac/chat/", "POST", {
                    "scenario": name,
                    "message": (f"Analiza la corrida en la ronda {round_} de 12. "
                                "Usa métricas y evidencia. Si recomiendas un cambio útil y compatible, "
                                "propónlo para confirmación; si no hay evidencia, indica que no cambiarías nada."),
                    "page": "/platform/dashboard/" + name + "/statistics/",
                })
                actions = answer.get("actions", []) if isinstance(answer, dict) else []
                redirects = _accept_actions(client, name, actions, log)
                log({"event": "agent_review", "scenario": name, "round": round_,
                     "suggestions": len(actions), "accepted": sum(bool(a.get("id")) for a in actions)})
                # Accepted structural recommendations are saved as drafts by NEBULA.
                for redirect in redirects:
                    log({"event": "accepted_draft", "scenario": name, "redirect": redirect})
            if status in {"completed", "finished"} and round_ < 12:
                log({"event": "scenario_ended_early", "scenario": name, "status": status,
                     "rounds_completed": round_})
                break
            if status in {"completed", "finished"} or (round_ >= 12 and status not in {"running", "active"}):
                log({"event": "scenario_finished", "scenario": name, "status": status,
                     "rounds_completed": round_})
                break
            if status in {"failed", "error", "stopped", "cancelled"}:
                log({"event": "scenario_ended_early", "scenario": name, "status": status,
                     "rounds_completed": round_})
                break
            time.sleep(poll_s)
    log({"event": "campaign_finished", "count": len(plan)})
    return 0


def monitor_existing_campaign(base: str, username: str, password: str, log_path: Path,
                              poll_s: int, timeout_s: int, title_prefix: str,
                              count: int) -> int:
    """Monitor a queue created in the deployment UI and confirm agent actions."""
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(event: dict[str, Any]) -> None:
        event["time"] = datetime.now().astimezone().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        print(json.dumps(event, ensure_ascii=False), flush=True)

    client = Nebula(base, username, password)
    log({"event": "ui_campaign_monitor_started", "prefix": title_prefix, "count": count})
    for index in range(1, count + 1):
        title = f"{title_prefix}{index:02d}_"
        deadline = time.monotonic() + timeout_s
        scenario = None
        while scenario is None:
            for row in _scenario_rows(client):
                row_title = str(row.get("title") or row.get("scenario_title") or "")
                name = _scenario_name(row)
                if row_title.startswith(title) and name:
                    scenario = name
                    title = row_title
                    break
            if scenario:
                break
            if time.monotonic() > deadline:
                log({"event": "timeout_waiting_to_start", "title_prefix": title})
                return 2
            time.sleep(poll_s)

        log({"event": "scenario_started", "title": title, "scenario": scenario})
        last_agent_round = -1
        while True:
            if time.monotonic() > deadline:
                log({"event": "timeout", "scenario": scenario})
                return 2
            state = _run_state(client, scenario)
            status, round_ = _status_round(state)
            if round_ >= 2 and round_ % 2 == 0 and last_agent_round != round_:
                last_agent_round = round_
                answer = client.request("/platform/smac/chat/", "POST", {
                    "scenario": scenario,
                    "message": (f"Analiza esta corrida en la ronda {round_} de 12. "
                                "Muestra tu evaluación en el chat. Si hay evidencia y propones "
                                "un cambio útil y compatible, propónlo para confirmación; "
                                "si no hay beneficio verificable, indica que no cambiarías nada."),
                    "page": "/platform/dashboard/" + scenario + "/statistics/",
                })
                actions = answer.get("actions", []) if isinstance(answer, dict) else []
                redirects = _accept_actions(client, scenario, actions, log)
                log({"event": "agent_review", "scenario": scenario, "round": round_,
                     "suggestions": len(actions),
                     "accepted": sum(bool(a.get("id")) for a in actions)})
                for redirect in redirects:
                    log({"event": "accepted_draft", "scenario": scenario, "redirect": redirect})

            if status in {"completed", "finished"} and round_ < 12:
                log({"event": "scenario_ended_early", "scenario": scenario,
                     "status": status, "rounds_completed": round_})
                break
            if status in {"completed", "finished"} or (round_ >= 12 and status not in {"running", "active"}):
                log({"event": "scenario_finished", "scenario": scenario,
                     "status": status, "rounds_completed": round_})
                break
            if status in {"failed", "error", "stopped", "cancelled"}:
                log({"event": "scenario_ended_early", "scenario": scenario,
                     "status": status, "rounds_completed": round_})
                break
            time.sleep(poll_s)

    log({"event": "ui_campaign_finished", "count": count})
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("NEBULA_CAMPAIGN_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--poll-seconds", type=int, default=10)
    parser.add_argument("--timeout-hours", type=float, default=6)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--preflight", action="store_true", help="login y comprobar acceso, sin crear simulaciones")
    parser.add_argument("--resume-existing", action="store_true",
                        help="retomar el monitoreo de una campaña ya encolada, sin duplicarla")
    parser.add_argument("--retry-first", action="store_true",
                        help="añadir una repetición de MNIST+DFL al final al reanudar")
    parser.add_argument("--retry-second", action="store_true",
                        help="añadir una repetición de MNIST+CFL al final al reanudar")
    parser.add_argument("--monitor-prefix", type=str,
                        help="vigilar una cola ya creada desde la interfaz; no crea simulaciones")
    parser.add_argument("--monitor-count", type=int, default=9,
                        help="cantidad de escenarios que debe vigilar con --monitor-prefix")
    parser.add_argument("--log", type=Path, default=Path("/tmp/nebula-agent-campaign.jsonl"))
    args = parser.parse_args()
    values = _dotenv(ROOT / "app" / ".env")
    username = os.environ.get("NEBULA_CAMPAIGN_USER", values.get("NEBULA_DEFAULT_USER", ""))
    password = os.environ.get("NEBULA_CAMPAIGN_PASSWORD", values.get("NEBULA_DEFAULT_PASSWORD", ""))
    if not (args.dry_run or username and password):
        print("Faltan credenciales locales (NEBULA_CAMPAIGN_USER / NEBULA_CAMPAIGN_PASSWORD).", file=sys.stderr)
        return 2
    try:
        if args.preflight:
            client = Nebula(args.base_url, username, password)
            rows = _scenario_rows(client)
            client.request("/platform/dashboard/deployment/")
            print(f"Preflight correcto; acceso de despliegue disponible; escenarios visibles: {len(rows)}")
            return 0
        if args.monitor_prefix:
            return monitor_existing_campaign(
                args.base_url, username, password, args.log,
                max(3, args.poll_seconds), int(args.timeout_hours * 3600),
                args.monitor_prefix, max(1, args.monitor_count),
            )
        return run_campaign(args.base_url, username, password, args.log,
                            max(3, args.poll_seconds), int(args.timeout_hours * 3600),
                            args.dry_run, args.resume_existing, args.retry_first, args.retry_second)
    except Exception as exc:
        # Exception messages from HTTP are sanitized; credentials are never included.
        print(f"Campaña no iniciada o interrumpida: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
