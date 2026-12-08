"""Escenarios de demostración con series sintéticas calibradas con runs reales.

Estas demos reutilizan algunos valores globales de corridas reales de referencia.
La continuación de las curvas y el reparto por participante son sintéticos para
previsualizar métricas sin lanzar otro entrenamiento. Por eso:

- Solo se activan con ``NEBULA_DEMO_DATA=1`` (opt-in explícito).
- Todos los ids empiezan por ``demo_`` y su meta lleva ``synthetic: true``.
- No entran en el listado que consume el agente SMAC ni generan informes.
- ``summary``/``series`` devuelven la advertencia ``SYNTHETIC_WARNING`` y la
  UI identifica la demo como sintética e indica qué parte procede de referencias.

Las referencias de calibración quedan documentadas junto a las series en
``_FASHION_*`` y ``_CIFAR_*``. Las curvas se perturban o extienden; nunca deben
presentarse como resultados experimentales ni como una corrida real.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import shutil

SYNTHETIC_LABEL = "SINTÉTICO · no medido"
SYNTHETIC_WARNING = (
    "demo basada parcialmente en métricas reales de referencia; "
    "nodos y continuación de curvas sintéticos, no es una corrida real"
)
SYNTHETIC_NOTE = (
    "FashionMNIST reutiliza las rondas 1–6 y CIFAR10/SDFL las rondas 1–8 "
    "de curvas globales de corridas reales de esta instancia. CIFAR10/DFL "
    "usa una variación sintética de esa referencia. Las rondas restantes y "
    "la distribución entre seis nodos son sintéticas. La demo no representa "
    "una ejecución de los escenarios reales de referencia."
)

_ENV_VAR = "NEBULA_DEMO_DATA"
_TRUTHY = {"1", "true", "yes", "on", "si", "sí"}

#: Desviaciones por nodo (la media se conserva exactamente). Las demos
#: representan seis participantes, igual que las corridas reales de referencia.
_NODE_DELTAS: dict[str, tuple[float, ...]] = {
    "accuracy": (-0.012, -0.008, -0.004, 0.004, 0.008, 0.012),
    "f1_macro": (-0.020, -0.012, -0.004, 0.004, 0.012, 0.020),
    "loss": (0.060, 0.036, 0.012, -0.012, -0.036, -0.060),
}

# The first six FashionMNIST points are copied from rounds 1-6 of the real
# FashionMNIST/CNN run nebula_CFL_2026_12_07_12_33_04. CIFAR10/SDFL copies its
# eight available rounds from nebula_SDFL_2026_12_07_08_47_08; CIFAR10/DFL is
# a small variation of that trace. Remaining points and six-node spreads are
# synthetic. The UI keeps the demo/source distinction visible.
_FASHION_ACC = (
    0.737580, 0.772782, 0.778452, 0.795934, 0.788443, 0.819488,
    0.825, 0.838, 0.849, 0.861, 0.868, 0.874,
)
_FASHION_F1 = (
    0.6357, 0.7882, 0.7882, 0.7532, 0.7532, 0.8116,
    0.842, 0.804, 0.838, 0.847, 0.862, 0.829,
)
_FASHION_LOSS = (
    0.328897, 0.291368, 0.291870, 0.273891, 0.274882, 0.232241,
    0.241, 0.235, 0.224, 0.218, 0.205, 0.198,
)

_CIFAR_DFL_ACC = (
    0.2886, 0.3315, 0.3650, 0.3780, 0.4036, 0.4210,
    0.450, 0.465, 0.480, 0.495, 0.510, 0.523,
)
_CIFAR_DFL_F1 = (
    0.2640, 0.3530, 0.4182, 0.4968, 0.5043, 0.5372,
    0.550, 0.570, 0.588, 0.605, 0.620, 0.635,
)
_CIFAR_DFL_LOSS = (
    1.2210, 1.1045, 1.0288, 0.9790, 0.9237, 0.8851,
    0.860, 0.830, 0.800, 0.775, 0.750, 0.730,
)

_CIFAR_SDFL_ACC = (
    0.2836, 0.3235, 0.3530, 0.3680, 0.3886, 0.4070,
    0.4342, 0.4391, 0.462, 0.477, 0.491, 0.505,
)
_CIFAR_SDFL_F1 = (
    0.2540, 0.3450, 0.4062, 0.4908, 0.4903, 0.5222,
    0.5288, 0.5629, 0.579, 0.595, 0.609, 0.622,
)
_CIFAR_SDFL_LOSS = (
    1.2410, 1.1295, 1.0588, 1.0040, 0.9537, 0.9151,
    0.8855, 0.8527, 0.827, 0.801, 0.777, 0.753,
)

#: Escenarios demo. ``baseline`` apunta al escenario local-only sintético que
#: la página de estadísticas dibuja como línea discontinua de comparación.
_SCENARIOS: dict[str, dict] = {
    "demo_fashionmnist_sdfl": {
        "dataset": "FashionMNIST",
        "aggregator": "SDFL",
        "model": "CNN",
        "title": "FashionMNIST · SDFL · CNN",
        "started_at": "2026-11-20T09:00:00Z",
        "baseline": "demo_fashionmnist_local",
        "series": {
            "accuracy": _FASHION_ACC,
            "f1_macro": _FASHION_F1,
            "loss": _FASHION_LOSS,
        },
    },
    "demo_fashionmnist_local": {
        "dataset": "FashionMNIST",
        "aggregator": "local-only",
        "model": "CNN",
        "title": "FashionMNIST · local-only · CNN (base sintética)",
        "started_at": "2026-11-19T09:00:00Z",
        "series": {
            "accuracy": (0.658, 0.693, 0.699, 0.716, 0.708, 0.739,
                         0.747, 0.759, 0.772, 0.783, 0.793, 0.803),
            "f1_macro": (0.536, 0.688, 0.688, 0.653, 0.653, 0.712,
                         0.721, 0.734, 0.748, 0.758, 0.772, 0.778),
        },
    },
    "demo_cifar10_dfl": {
        "dataset": "CIFAR10",
        "aggregator": "DFL",
        "model": "CNN",
        "title": "CIFAR10 · DFL · CNN",
        "started_at": "2026-11-21T09:00:00Z",
        "baseline": "demo_cifar10_local",
        "series": {
            "accuracy": _CIFAR_DFL_ACC,
            "f1_macro": _CIFAR_DFL_F1,
            "loss": _CIFAR_DFL_LOSS,
        },
    },
    "demo_cifar10_sdfl": {
        "dataset": "CIFAR10",
        "aggregator": "SDFL",
        "model": "CNN",
        "title": "CIFAR10 · SDFL · CNN",
        "started_at": "2026-11-22T09:00:00Z",
        "baseline": "demo_cifar10_local",
        "series": {
            "accuracy": _CIFAR_SDFL_ACC,
            "f1_macro": _CIFAR_SDFL_F1,
            "loss": _CIFAR_SDFL_LOSS,
        },
    },
    # Baseline local-only sintética compartida por DFL y SDFL de CIFAR10.
    "demo_cifar10_local": {
        "dataset": "CIFAR10",
        "aggregator": "local-only",
        "model": "CNN",
        "title": "CIFAR10 · local-only · CNN (base sintética)",
        "started_at": "2026-11-18T09:00:00Z",
        "series": {
            "accuracy": (0.201, 0.263, 0.304, 0.333, 0.359, 0.378,
                         0.398, 0.419, 0.438, 0.451, 0.466, 0.480),
            "f1_macro": (0.031, 0.218, 0.302, 0.359, 0.421, 0.451,
                         0.478, 0.501, 0.521, 0.539, 0.551, 0.563),
        },
    },
}


def is_enabled() -> bool:
    """¿Está activada la capa demo? Solo con ``NEBULA_DEMO_DATA=1``."""
    return os.environ.get(_ENV_VAR, "").strip().lower() in _TRUTHY


def is_synthetic(scenario: str) -> bool:
    """True si ``scenario`` es un demo habilitado (y no un run real)."""
    return is_enabled() and str(scenario) in _SCENARIOS


def scenario_ids() -> list[str]:
    """Ids demo disponibles (vacío si la capa está apagada)."""
    return list(_SCENARIOS) if is_enabled() else []


def rounds_of(scenario: str) -> int:
    series = _SCENARIOS[scenario]["series"]
    return len(next(iter(series.values())))


def rows(scenario: str) -> list[dict]:
    """Filas canónicas ``SERIES_COLUMNS`` (seis nodos por métrica)."""
    spec = _SCENARIOS[scenario]
    out: list[dict] = []
    for metric, values in spec["series"].items():
        deltas = _NODE_DELTAS.get(metric, (0.0,))
        for rnd, value in enumerate(values, start=1):
            ts = f"2026-11-20T10:{rnd:02d}:00Z"
            for node_id, delta in enumerate(deltas):
                out.append({
                    "metric": metric,
                    "scope": "node",
                    "node_id": node_id,
                    "round": rnd,
                    "value": round(float(value) + float(delta), 6),
                    "ts": ts,
                })
    return out


def ensure_database(databases_dir: str | None) -> int:
    """Persist demo series in the existing scenarios DB, idempotently.

    Values are stored separately from measured runs and carry explicit
    ``synthetic=1`` / ``measured=0`` markers. This keeps demo metrics durable
    and queryable through the same service without presenting them as runs.
    Returns the number of rows upserted.
    """
    if not is_enabled() or not databases_dir or not os.path.isdir(databases_dir):
        return 0
    db_path = os.path.join(databases_dir, "scenarios.db")
    if not os.path.isfile(db_path):
        return 0
    values = []
    for scenario in _SCENARIOS:
        for row in rows(scenario):
            values.append((
                scenario, row["metric"], row["scope"], row["node_id"],
                row["round"], row["value"], 1, 0,
            ))
    with sqlite3.connect(db_path, timeout=5) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS demo_metric_values (
                scenario TEXT NOT NULL,
                metric TEXT NOT NULL,
                scope TEXT NOT NULL,
                node_id INTEGER NOT NULL,
                round INTEGER NOT NULL,
                value REAL NOT NULL,
                synthetic INTEGER NOT NULL CHECK (synthetic = 1),
                measured INTEGER NOT NULL CHECK (measured = 0),
                PRIMARY KEY (scenario, metric, scope, node_id, round)
            )
        """)
        conn.executemany("""
            INSERT INTO demo_metric_values
                (scenario, metric, scope, node_id, round, value, synthetic, measured)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (scenario, metric, scope, node_id, round) DO UPDATE SET
                value = excluded.value,
                synthetic = excluded.synthetic,
                measured = excluded.measured
        """, values)
    return len(values)


def database_rows(databases_dir: str | None, scenario: str) -> list[dict] | None:
    """Read persisted demo metrics; ``None`` means no demo table is available."""
    if not databases_dir:
        return None
    db_path = os.path.join(databases_dir, "scenarios.db")
    if not os.path.isfile(db_path):
        return None
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as conn:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='demo_metric_values'"
            ).fetchone()
            if not found:
                return None
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT metric, scope, node_id, round, value FROM demo_metric_values "
                "WHERE scenario = ? AND synthetic = 1 AND measured = 0 "
                "ORDER BY round, node_id, metric",
                (scenario,),
            )]
    except sqlite3.Error as exc:
        logging.warning("synthetic | cannot read persisted metrics for %s: %s", scenario, exc)
        return None


def meta(scenario: str) -> dict:
    """Meta del escenario en el mismo formato que ``MetricsService.scenario_meta``."""
    spec = _SCENARIOS[scenario]
    total = rounds_of(scenario)
    baseline = spec.get("baseline")
    return {
        "id": scenario,
        "name": scenario,
        "title": spec["title"],
        "status": "completed",
        "started_at": spec["started_at"],
        "finished_at": f"2026-11-23T10:{total:02d}:00Z",
        "rounds_total": total,
        "rounds_completed": total,
        "aggregator": spec["aggregator"],
        "dataset": spec["dataset"],
        "model": spec["model"],
        "owner": "demo",
        "nodes": [
            {"id": i, "role": "trainer", "final_state": "finished"}
            for i in range(len(_NODE_DELTAS.get(next(iter(spec["series"])), (0.0,))))
        ],
        "parent_scenario": baseline,
        "derived_from": {"scenario": baseline} if baseline else None,
        "resume_from": None,
        # Marcadores de honestidad que consume la UI/agente.
        "synthetic": True,
        "measured": False,
        "synthetic_label": SYNTHETIC_LABEL,
        "synthetic_note": SYNTHETIC_NOTE,
    }


def config(scenario: str) -> dict:
    """Config estilo ``scenario.json`` para las vistas de config/monitor/chat."""
    spec = _SCENARIOS[scenario]
    total = rounds_of(scenario)
    n_nodes = len(_NODE_DELTAS.get(next(iter(spec["series"])), (0.0,)))
    return {
        "title": spec["title"],
        "description": SYNTHETIC_NOTE,
        "federation": "Decentralized",
        "topology": "fully_connected",
        "rounds": total,
        "epochs": 1,
        "model": spec["model"],
        "dataset": spec["dataset"],
        "agg_algorithm": spec["aggregator"],
        "n_nodes": n_nodes,
        "iid": True,
        "synthetic": True,
        "measured": False,
        "synthetic_label": SYNTHETIC_LABEL,
    }


def _node_deltas_for(scenario: str) -> tuple[float, ...]:
    return _NODE_DELTAS.get(next(iter(_SCENARIOS[scenario]["series"])), (0.0,))


def monitor_nodes(scenario: str) -> list[dict]:
    """Nodos para la API de monitor (mismo shape que ``nodes.db`` formateado)."""
    spec = _SCENARIOS[scenario]
    total = rounds_of(scenario)
    n = len(_node_deltas_for(scenario))
    out: list[dict] = []
    for i in range(n):
        out.append({
            "uid": f"demo-{scenario}-{i}",
            "idx": i,
            "ip": f"192.168.50.{50 + i}",
            "port": 45001 + i,
            "role": "trainer",
            "neighbors": "[" + ", ".join(str(j) for j in range(n) if j != i) + "]",
            "latitude": 38.0235 + 0.001 * i,
            "longitude": -1.1744 + 0.001 * i,
            "timestamp": "2026-11-23 10:00:00.000000",
            "federation": spec["aggregator"],
            "round": str(total),
            "scenario_name": scenario,
            "hash": f"demo{i}",
            "malicious": "False",
            "status": False,
            "synthetic": True,
        })
    return out


def monitor_scenario(scenario: str) -> dict:
    """Dict de escenario para la plantilla de monitor."""
    spec = _SCENARIOS[scenario]
    return {
        "name": scenario,
        "title": spec["title"],
        "description": SYNTHETIC_NOTE,
        "status": "completed",
        "synthetic": True,
        "synthetic_label": SYNTHETIC_LABEL,
        "measured": False,
    }


def _series_final(scenario: str, metric: str) -> float | None:
    values = _SCENARIOS[scenario]["series"].get(metric)
    return float(values[-1]) if values else None


def chat_context(scenario: str, username: str = "demo") -> dict:
    """Contexto mínimo para ``build_panel_state`` (topología + métricas demo)."""
    cfg = config(scenario)
    total = rounds_of(scenario)
    metrics = {}
    for metric in _SCENARIOS[scenario]["series"]:
        values = _SCENARIOS[scenario]["series"][metric]
        metrics[metric] = {
            "first": float(values[0]),
            "final": float(values[-1]),
            "delta": float(values[-1]) - float(values[0]),
            "best": {"round": total, "value": float(max(values) if metric != "loss" else min(values))},
        }
    nodes = [
        {
            "idx": n["idx"],
            "role": n["role"],
            "neighbors": n["neighbors"],
            "round": total,
            "malicious": "False",
            "timestamp": n["timestamp"],
            "ip": n["ip"],
            "port": n["port"],
        }
        for n in monitor_nodes(scenario)
    ]
    return {
        "scenario": scenario,
        "config": cfg,
        "scenario_json": cfg,
        "scenario_status": {"status": "completed", "rounds": total},
        "nodes": nodes,
        "containers": [],
        "recent_decisions": [],
        "metrics_summary": {
            "metrics": metrics,
            "available": sorted(metrics),
            "warnings": [SYNTHETIC_WARNING],
            "nodes": {},
            "events": {},
            "rounds_completed": total,
            "rounds_total": total,
            "findings": [],
            "series": {},
            "lineage": {"chain": [], "parent": None, "depth": 0},
            "cached": False,
        },
        "findings": [],
        "lineage": {"chain": [], "parent": None, "depth": 0},
        "conversation": {"messages": [], "carried": [], "carried_from": None, "scenarios": []},
        "decision_memory": {"accepted": [], "rejected": [], "outcomes": []},
        "adaptive_agent": {
            "exec_interpreter": False,
            "aggregator_suggestions": False,
            "architecture_suggestions": False,
            "aggregator_auto": False,
        },
        "suggestions": [],
        "aggregator_policy": {
            "current": cfg["agg_algorithm"],
            "source": "declared",
            "cooldown": {"in_cooldown": False, "remaining_rounds": 0},
            "auto": False,
            "enabled": False,
        },
        "architecture": {"suggestions": [], "rejected": [], "enabled": False},
        "verifications": {"pending": [], "completed": []},
        "architecture_facts": {
            "federation": cfg["federation"],
            "aggregation": cfg["agg_algorithm"],
            "dataset": cfg["dataset"],
            "model": cfg["model"],
            "n_nodes": cfg["n_nodes"],
        },
        "synthetic_demo": True,
        "synthetic_label": SYNTHETIC_LABEL,
        "username": username,
    }


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def chat_reply(scenario: str) -> str:
    """Respuesta determinista del chat para un escenario demo (sin LLM)."""
    spec = _SCENARIOS[scenario]
    total = rounds_of(scenario)
    lines = [
        f"**{spec['title']}** — escenario de demostración.",
        f"⚠️ {SYNTHETIC_LABEL}: las curvas se basan en valores globales de "
        "corridas reales de referencia (CIFAR10/DFL es una variación); la "
        "continuación y los seis nodos son sintéticos.",
        "",
        f"Rondas: 1-{total} · {spec['dataset']} · {spec['model']} · {spec['aggregator']}",
    ]
    for metric, label in (("accuracy", "Exactitud"), ("f1_macro", "F1 macro"), ("loss", "Pérdida")):
        final = _series_final(scenario, metric)
        if final is None:
            continue
        shown = f"{final:.3f}" if metric == "loss" else _fmt_pct(final)
        lines.append(f"- {label} final (demo): {shown}")
    baseline = spec.get("baseline")
    if baseline:
        b_acc = _series_final(baseline, "accuracy")
        b_f1 = _series_final(baseline, "f1_macro")
        lines.append(
            f"- Baseline local-only sintético: exactitud {_fmt_pct(b_acc)}, F1 {_fmt_pct(b_f1)}"
        )
    lines.append("")
    lines.append(
        "Este escenario no existe en el controlador ni tiene contenedores: "
        "solo sirve para previsualizar el panel. No propongo acciones sobre él."
    )
    return "\n".join(lines)


def analysis_text(scenario: str) -> str:
    """Análisis determinista (sin LLM) para un escenario demo."""
    return (
        f"**Estado (sintético):** {_SCENARIOS[scenario]['title']} mostrado en "
        f"{rounds_of(scenario)} rondas de demostración.\n\n"
        f"**Origen de datos:** {SYNTHETIC_NOTE}\n\n"
        "**Siguientes acciones:** ninguna. Para obtener cifras defendibles hay que "
        "lanzar la simulación real."
    )


def ensure_event_logs(log_dir: str | None) -> list[str]:
    """Escribe event files de TensorBoard (etiquetados ``demo_*``) si faltan.

    Solo se invoca con la capa demo activa y un ``log_dir`` escribible. Los
    runs llevan el prefijo ``demo_`` y el mismo layout que un escenario real
    (``<scenario>/metrics/participant_N``), así TensorBoard los pinta sin
    cambios. Devuelve las rutas escritas (vacío si no había nada que hacer).
    """
    if not is_enabled() or not log_dir:
        return []
    written: list[str] = []
    try:
        from torch.utils.tensorboard import SummaryWriter

        from .providers import TAG_MAP
    except Exception:
        return []
    tag_for = {metric: tag for tag, (metric, _strategy) in TAG_MAP.items()}
    node_count = len(_NODE_DELTAS["accuracy"])
    for sid in _SCENARIOS:
        spec = _SCENARIOS[sid]
        for node in range(node_count):
            run_dir = os.path.join(log_dir, sid, "metrics", f"participant_{node}")
            marker = os.path.join(run_dir, ".synthetic_demo")
            if os.path.isfile(marker):
                continue
            try:
                os.makedirs(run_dir, exist_ok=True)
                writer = SummaryWriter(log_dir=run_dir)
                for metric, values in spec["series"].items():
                    tag = tag_for.get(metric)
                    if not tag:
                        continue
                    deltas = _NODE_DELTAS.get(metric, (0.0,) * node_count)
                    delta = deltas[node] if node < len(deltas) else 0.0
                    for rnd, value in enumerate(values, start=1):
                        writer.add_scalar(tag, float(value) + float(delta), rnd)
                writer.close()
                with open(marker, "w") as f:
                    f.write(SYNTHETIC_WARNING + "\n")
                written.append(run_dir)
            except Exception as e:
                logging.warning("synthetic | tensorboard demo write failed (%s): %s", run_dir, e)
                continue
    return written


def cleanup_event_logs(log_dir: str | None) -> list[str]:
    """Borra los event dirs que escribió esta capa cuando la demo está apagada.

    Solo elimina directorios ``demo_*`` que contienen la marca
    ``.synthetic_demo``; nunca toca runs reales. Devuelve las rutas borradas.
    """
    if not log_dir or is_enabled():
        return []
    removed: list[str] = []
    for sid in _SCENARIOS:
        metrics_dir = os.path.join(log_dir, sid, "metrics")
        if not os.path.isdir(metrics_dir):
            continue
        try:
            for name in os.listdir(metrics_dir):
                run_dir = os.path.join(metrics_dir, name)
                if not os.path.isfile(os.path.join(run_dir, ".synthetic_demo")):
                    continue
                shutil.rmtree(run_dir, ignore_errors=True)
                removed.append(run_dir)
            # Limpia los directorios vacíos que deja el borrado.
            with contextlib.suppress(OSError):
                os.rmdir(metrics_dir)
            with contextlib.suppress(OSError):
                os.rmdir(os.path.dirname(metrics_dir))
        except OSError as e:
            logging.warning("synthetic | tensorboard demo cleanup failed (%s): %s", metrics_dir, e)
    return removed


def dashboard_rows() -> list[dict]:
    """Filas para la tabla del dashboard (forma de ``scenarios.db``)."""
    if not is_enabled():
        return []
    rows_out: list[dict] = []
    for sid, spec in _SCENARIOS.items():
        rows_out.append({
            "name": sid,
            "username": "demo",
            "title": spec["title"],
            "start_time": spec["started_at"],
            "end_time": f"2026-11-23T10:{rounds_of(sid):02d}:00Z",
            "status": "completed",
            "rounds": rounds_of(sid),
            "model": spec["model"],
            "dataset": spec["dataset"],
            "synthetic": True,
            "measured": False,
            "synthetic_label": SYNTHETIC_LABEL,
        })
    return rows_out
