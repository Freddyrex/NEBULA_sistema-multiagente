"""SMAC API orchestration (spec §12): ask/analyze/propose/confirm/execute/events/metrics.

Thin, dependency-explicit handlers; the FastAPI routes in ``app.py`` are small
wrappers around them. Every handler takes plain values (no ``Request`` objects)
so the whole flow is unit-testable.

Security model (spec §8):

- All callers must be authenticated (routes enforce the NEBULA session).
- RBAC: ``admin`` may do everything, ``operator`` (role ``user``) everything
  except ``stop_scenario``, ``viewer`` (unknown roles) read-only.
- Write actions never execute directly: the LLM proposes, the backend validates
  against the whitelist, the human confirms with a single-use expiring token, and
  the backend executes + audits. ``stop_scenario`` additionally requires typing
  the scenario name (reinforced confirmation).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from nebula.config.defaults import (
    ACTION_ID_HEX,
    AUDIT_TRUNC_CHARS,
    RATE_LIMIT_PER_MIN,
    S_TO_MS,
    SCENARIO_DONE_STATES,
    SMAC_CHAT_MODEL,
    SMAC_MAX_TOKENS,
    SMAC_REASONING_EFFORT,
    SMAC_SNAPSHOT_TTL_S,
    SMAC_TIMEOUT_S,
    SSE_MAX_WAIT_S,
    SSE_POLL_S,
)
from nebula.frontend.conversation import append_exchange, build_conversation_context
from nebula.frontend.smac_chat import (
    ACTION_KINDS,
    ANALYZE_SYSTEM_PROMPT,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ask_gemini,
    audit_event,
    build_panel_state,
    can_execute_kind,
    check_rate_limit,
    deterministic_reply,
    execute_action,
    list_scenarios,
    peek_pending_action,
    pop_pending_action,
    record_metric,
    register_pending_actions,
    require_role,
    role_of,
)

SNAPSHOT_CACHE_TTL_S = SMAC_SNAPSHOT_TTL_S

_scenario_locks: dict[str, asyncio.Lock] = {}
# (timestamp, state, username): el estado del panel depende del usuario (hilo
# de conversación y contenedores), así que la cache no se comparte entre
# usuarios del mismo escenario.
_snapshot_cache: dict[str, tuple[float, dict, str]] = {}


def _rounds_completed_now(log_dir: str | None, databases_dir: str | None, scenario: str) -> int | None:
    """Best-effort rounds_completed for audit records (Sprint 3).

    Uses the cached MetricsService digest when available; None on any failure
    (audit must never break the propose/confirm flow).
    """
    try:
        from nebula.frontend.metrics import MetricsService

        payload, _ = MetricsService(log_dir=log_dir, databases_dir=databases_dir).summary(scenario)
        rc = (payload.get("scenario") or {}).get("rounds_completed")
        return None if rc is None else int(rc)
    except Exception:
        return None


def _cost_guard_context(deps: SmacDeps, scenario: str) -> tuple[dict | None, dict]:
    """Best-effort (measured, topology) for the Sprint 4 backend guard.

    ``measured`` carries digest finals + rounds_completed (None when no logs);
    ``topology`` carries avg_neighbors/n_nodes from scenario.json (missing →
    network cost stays ``unavailable``, never invented). Never raises.
    """
    measured: dict | None = None
    topology: dict = {}
    try:
        from nebula.frontend.metrics import MetricsService

        payload, _ = MetricsService(log_dir=deps.log_dir, databases_dir=deps.databases_dir).summary(scenario)
        m = payload.get("metrics", {}) or {}
        measured = {"rounds_completed": (payload.get("scenario") or {}).get("rounds_completed")}
        for name in ("round_time_s", "bytes_sent", "bytes_received", "cpu_percent", "ram_percent",
                     "cpu_temp", "cpu_temp_est", "accuracy", "f1_macro", "recall_macro", "precision_macro"):
            entry = m.get(name)
            if isinstance(entry, dict) and entry.get("final") is not None:
                measured[name] = {"final": entry["final"]}
    except Exception:
        measured = None
    try:
        import json as _json
        import os as _os

        with open(_os.path.join(deps.config_dir or "", scenario, "scenario.json")) as f:
            data = _json.load(f) or {}
        raw_nodes = data.get("nodes") or {}
        if isinstance(raw_nodes, dict) and raw_nodes:
            degrees = []
            for raw in raw_nodes.values():
                nb = (raw or {}).get("neighbors") or []
                degrees.append(len(nb) if isinstance(nb, list) else 0)
            if degrees:
                topology["avg_neighbors"] = sum(degrees) / len(degrees)
                topology["n_nodes"] = len(degrees)
        elif data.get("n_nodes"):
            topology["n_nodes"] = int(data["n_nodes"])
    except Exception:
        pass
    return measured, topology


def _guard_architecture_change(deps: SmacDeps, scenario: str, params: dict) -> tuple[bool, str]:
    """Sprint 4 backend guard: cost required + resource limits enforced.

    Recomputes from measured inputs when available and rejects over-limit
    proposals even if the LLM-claimed cost passes. Returns (ok, reason).
    Never raises.
    """
    try:
        change = (params or {}).get("change") or {}
        if change.get("kind") == "rounds":
            try:
                target_rounds = int(change.get("total_rounds"))
            except (TypeError, ValueError):
                return False, "propuesta caducada: el objetivo de rondas no es válido"
            completed = _rounds_completed_now(deps.log_dir, deps.databases_dir, scenario)
            if completed is not None and target_rounds <= int(completed):
                return False, (
                    f"propuesta caducada: el objetivo r{target_rounds} ya fue alcanzado "
                    f"(ronda completada actual: r{int(completed)})"
                )
        from nebula.frontend.cost_model import validate_for_backend
        from nebula.frontend.exec_interpreter import load_thresholds

        try:
            thresholds = load_thresholds()
        except Exception:
            thresholds = None
        measured, topology = _cost_guard_context(deps, scenario)
        ok, reason, _cost = validate_for_backend(params, measured, topology, thresholds)
        return ok, reason
    except Exception as e:
        return False, f"error del guard: {e}"


def _guard_new_simulation(deps: SmacDeps, scenario: str, params: dict) -> tuple[bool, str]:
    """Fase 4 backend guard: structural draft + 5-item cost + measured recompute.

    Reuses ``validate_for_backend`` (whitelist + per-kind structural values +
    model compatibility + resource limits recomputed from measured data) over the
    first structural change, then validates the full draft via
    ``_validate_new_simulation``. Returns (ok, reason). Never raises.
    """
    try:
        from nebula.frontend.cost_model import validate_for_backend
        from nebula.frontend.exec_interpreter import load_thresholds
        from nebula.frontend.smac_chat import _iter_draft_changes

        try:
            thresholds = load_thresholds()
        except Exception:
            thresholds = None
        changes = (params or {}).get("changes") or {}
        # Normalize to the single-change shape validate_for_backend expects.
        first = None
        if isinstance(changes, dict):
            for _kind, change in _iter_draft_changes(changes):
                first = change
                break
        if first is None:
            return False, "rechazado por el backend: changes inválido"
        guard_params = {"change": first, "cost": (params or {}).get("cost")}
        measured, topology = _cost_guard_context(deps, scenario)
        ok, reason, _cost = validate_for_backend(
            guard_params,
            measured,
            topology,
            thresholds,
            allow_unknown_batch_experiment=(first.get("kind") in ("batch", "batch_size")),
        )
        if not ok:
            return False, reason
        # Draft-level validation (parent exists, whitelist, lineage buildable).
        from nebula.frontend.smac_chat import _validate_new_simulation

        ok2, reason2, _draft = _validate_new_simulation(deps.config_dir, params or {})
        if not ok2:
            return False, reason2
        return True, reason
    except Exception as e:
        return False, f"error del guard: {e}"


def _normalize_action_proposal(action: dict, scenario: str) -> dict:
    """Canonicalize model-produced draft actions and route batch rebuilds.

    Batch size cannot be hot-swapped because each node's dataloader is already
    constructed. Turn that suggestion into a new-run draft instead of accepting
    an action that is guaranteed to fail and strand the parent in auto-pause.
    """
    normalized = dict(action) if isinstance(action, dict) else {}
    params = normalized.get("params")
    params = dict(params) if isinstance(params, dict) else {}
    kind = normalized.get("kind")
    change = params.get("change")

    if kind == "propose_architecture_change" and isinstance(change, dict):
        if change.get("kind") in ("batch", "batch_size"):
            change = dict(change)
            change["kind"] = "batch"
            normalized["kind"] = "propose_new_simulation"
            params = {
                "parent": params.get("parent") or scenario,
                "changes": change,
                "cost": params.get("cost"),
                "explanation": params.get("explanation"),
            }
            normalized["description"] = (
                str(normalized.get("description") or "Cambio de batch_size")
                + " (requiere nueva ejecución para reconstruir el dataloader)"
            )

    if normalized.get("kind") == "propose_new_simulation":
        params.setdefault("parent", scenario)
        changes = params.get("changes")
        if not isinstance(changes, dict):
            if isinstance(changes, list):
                entries = [entry for entry in changes if isinstance(entry, dict)]
                if len(entries) == 1:
                    changes = entries[0]
                elif entries:
                    changes = {
                        str(entry.get("kind") or f"change_{index}"): entry
                        for index, entry in enumerate(entries)
                    }
            elif isinstance(params.get("change"), dict):
                changes = params["change"]
            if isinstance(changes, dict):
                params["changes"] = changes
        if isinstance(changes, dict):
            changes = dict(changes)
            if changes.get("kind") == "batch_size":
                changes["kind"] = "batch"
            for key in ("batch_size",):
                nested = changes.get(key)
                if isinstance(nested, dict):
                    changes[key] = {**nested, "kind": "batch"}
            params["changes"] = changes
    normalized["params"] = params
    return normalized


def _filter_action_proposals(actions: list[dict], deps: SmacDeps, scenario: str) -> tuple[list[dict], list[str]]:
    """Normalize then apply backend cost/structure guards before showing Accept."""
    accepted: list[dict] = []
    rejected: list[str] = []
    for raw in actions or []:
        action = _normalize_action_proposal(raw, scenario)
        kind, params = action.get("kind"), action.get("params") or {}
        if kind == "propose_new_simulation":
            params = _attach_batch_resume_checkpoint(deps, scenario, params)
            action["params"] = params
        if kind in ("select_aggregator", "propose_architecture_change"):
            from nebula.frontend.exec_interpreter import load_thresholds

            thresholds = load_thresholds()
            try:
                observed = _rounds_completed_now(deps.log_dir, deps.databases_dir, scenario)
                configured_min = (
                    thresholds.get("suggestion_min_rounds", 2)
                    if kind == "select_aggregator"
                    else thresholds.get("min_rounds", 4)
                )
                minimum = max(1, int(configured_min))
            except (TypeError, ValueError):
                observed, minimum = None, 2
            if observed is None or observed < minimum:
                ok = False
                reason = (f"se requieren al menos {minimum} rondas completadas para sugerir este cambio; "
                          f"evidencia actual: {observed if observed is not None else 'sin datos'}")
            elif kind == "propose_architecture_change":
                ok, reason = _guard_architecture_change(deps, scenario, params)
            else:
                ok, reason = True, ""
        elif kind == "propose_new_simulation":
            ok, reason = _guard_new_simulation(deps, scenario, params)
        else:
            ok, reason = True, ""
        if ok:
            accepted.append(action)
        else:
            rejected.append(str(reason or "propuesta inválida"))
            audit_event(deps.log_dir, scenario, "smac-guard", "action_rejected",
                        {"kind": kind, "params": params, "reason": reason,
                         "guard": "cost-model"})
    return accepted, rejected


def _attach_batch_resume_checkpoint(deps: SmacDeps, scenario: str, params: dict) -> dict:
    """Resume batch-size drafts from the latest all-node checkpoint when valid."""
    out = dict(params or {})
    try:
        from nebula.frontend.smac_chat import _iter_draft_changes, _validate_resume

        batch_size = next(
            (change.get("batch_size") for kind, change in _iter_draft_changes(out.get("changes") or {})
             if kind in ("batch", "batch_size")),
            None,
        )
        if batch_size is None:
            return out
        round_no = _rounds_completed_now(deps.log_dir, deps.databases_dir, scenario)
        out["round_no"] = round_no
        if round_no is None or round_no <= 0:
            out["resume_notice"] = "No hay una ronda completada disponible para reanudar; la nueva ejecución empezará desde cero."
            return out
        ok, reason, _child = _validate_resume(
            deps.config_dir,
            {"parent": scenario, "checkpoint_round": round_no,
             "changes": {"batch_size": int(batch_size)}},
        )
        if ok:
            out["resume_from"] = {"scenario": scenario, "checkpoint_round": round_no}
            out["resume_notice"] = f"Continuará desde la ronda {round_no}: checkpoint válido en todos los nodos."
        else:
            out["resume_notice"] = (
                f"No se pudo reanudar desde la ronda {round_no} ({reason}); "
                "la nueva ejecución empezará desde cero."
            )
    except Exception as exc:
        out["resume_notice"] = f"No se pudo validar un checkpoint; la nueva ejecución empezará desde cero ({exc})."
    return out


@dataclass
class SmacDeps:
    """Explicit dependencies for the handlers (paths, controller, LLM settings)."""

    config_dir: str | None
    log_dir: str | None
    databases_dir: str | None
    controller_host: str
    controller_port: int
    controller_name: str
    api_key: str
    #: URL base absoluto del controller (p. ej. https://host) cuando se despliega
    #: fuera de la red Docker; vacío = ``http://{controller_host}:{controller_port}``.
    controller_base_url: str = ""
    #: Token interno compartido con el controller para llamadas service-to-service.
    controller_token: str = ""
    chat_model: str = SMAC_CHAT_MODEL
    chat_effort: str = SMAC_REASONING_EFFORT
    timeout_s: float = SMAC_TIMEOUT_S
    max_tokens: int = SMAC_MAX_TOKENS
    #: Catálogo de páginas de la app (id → ruta) que el chat puede ofrecer.
    pages: list[dict] = field(default_factory=list)


def _lock_for(scenario: str) -> asyncio.Lock:
    lock = _scenario_locks.get(scenario)
    if lock is None:
        lock = asyncio.Lock()
        _scenario_locks[scenario] = lock
    return lock


def scenario_ancestors(deps: SmacDeps, scenario: str) -> dict:
    """Ancestors of a scenario (oldest first) from the resume lineage.

    Used by the floating chat to decide whether a scenario inherits the thread
    of another one: only scenarios derived from it (lineage) continue its
    conversation. Never raises; an unknown scenario has no ancestors.
    """
    empty: dict[str, Any] = {"scenario": scenario, "ancestors": [], "parent": None, "chain": []}
    if not scenario:
        return empty
    try:
        from nebula.frontend.metrics import MetricsService

        service = MetricsService(
            log_dir=deps.log_dir,
            databases_dir=deps.databases_dir,
            config_dir=deps.config_dir,
        )
        lineage = service.lineage(scenario) or {}
        chain = lineage.get("chain") or []
        ancestors = [
            str(link.get("parent"))
            for link in chain
            if isinstance(link, dict) and link.get("parent")
        ]
        return {
            "scenario": scenario,
            "ancestors": ancestors,
            "parent": ancestors[-1] if ancestors else None,
            "chain": chain,
        }
    except Exception:
        return empty


def get_panel_state(deps: SmacDeps, scenario: str, username: str, use_cache: bool = True) -> dict:
    """Scenario state with a short TTL cache (spec §6.2)."""
    now = time.time()
    if use_cache:
        cached = _snapshot_cache.get(scenario)
        if cached and now - cached[0] < SNAPSHOT_CACHE_TTL_S and cached[2] == username:
            return cached[1]
    state = build_panel_state(
        deps.config_dir, deps.log_dir, deps.databases_dir, scenario, username, deps.controller_name
    )
    try:
        maybe_auto_pause(deps, scenario, state)
    except Exception:
        pass
    _snapshot_cache[scenario] = (now, state, username)
    return state


def _refresh_cached_conversation(deps: SmacDeps, scenario: str, username: str) -> None:
    """Pone al día el hilo en el snapshot cacheado tras persistir el intercambio.

    Sin esto, la cache (45 s) serviría un snapshot con el hilo anterior y el
    agente "olvidaría" lo recién dicho.
    """
    cached = _snapshot_cache.get(scenario)
    if not cached or cached[2] != username:
        return
    with contextlib.suppress(Exception):
        state = cached[1]
        state["conversation"] = build_conversation_context(
            deps.log_dir,
            username,
            scenario,
            chain=(state.get("lineage") or {}).get("chain"),
        )


def _suggestion_titles(state: dict) -> list[str]:
    """Titles of pending adaptive suggestions (aggregator + architecture)."""
    out = []
    try:
        for s in state.get("suggestions", []) or []:
            if isinstance(s, dict) and s.get("title"):
                out.append(str(s["title"]))
        for s in (state.get("architecture") or {}).get("suggestions", []) or []:
            if isinstance(s, dict) and s.get("title"):
                out.append(str(s["title"]))
    except Exception:
        pass
    return out


def _suggestion_ids(state: dict) -> tuple[list[str], list[str]]:
    """Stable (suggestion_ids, finding_ids) of pending suggestions.

    Fase 2 (Copilot): the auto_paused audit records which suggestions and
    findings triggered the pause, so the panel can correlate them.
    """
    sids: list[str] = []
    fids: list[str] = []
    try:
        pools = list(state.get("suggestions", []) or [])
        pools += list((state.get("architecture") or {}).get("suggestions", []) or [])
        for s in pools:
            if not isinstance(s, dict):
                continue
            sid = s.get("id") or (s.get("params") or {}).get("id")
            if sid:
                sids.append(str(sid))
            ids = s.get("finding_ids")
            if isinstance(ids, list):
                fids += [str(x) for x in ids]
    except Exception:
        pass
    # Dedupe preserving order.
    return list(dict.fromkeys(sids)), list(dict.fromkeys(fids))


def _pending_suggestion_cards(state: dict) -> list[dict]:
    """Keep enough of each paused suggestion to render/retry it after a poll."""
    cards: list[dict] = []
    pools = list(state.get("suggestions", []) or [])
    pools += list((state.get("architecture") or {}).get("suggestions", []) or [])
    allowed = ("id", "kind", "params", "title", "reason", "evidence", "severity",
               "requires_confirm", "auto")
    for item in pools:
        if not isinstance(item, dict):
            continue
        card = {key: item[key] for key in allowed if key in item}
        if card.get("kind") and (card.get("title") or card.get("id")):
            cards.append(card)
    return cards[:5]


def _suggestion_key(card: dict) -> str:
    """Stable identity for a recommendation so an explicit resume dismisses it."""
    kind = str(card.get("kind") or "").strip()
    params = card.get("params")
    if isinstance(params, dict) and params:
        stable_params = {key: value for key, value in params.items() if key not in {"id", "round"}}
        if stable_params:
            return f"action:{kind}:{json.dumps(stable_params, sort_keys=True, default=str)}"
    if card.get("id"):
        return f"id:{card['id']}"
    return f"title:{kind}:{str(card.get('title') or '').strip()}"


def maybe_auto_pause(deps: SmacDeps, scenario: str, state: dict) -> bool:
    """Pause the simulation while adaptive suggestions are pending (Sprint 7+).

    Fires once per suggestion set and audits ``auto_paused`` only after every
    participant acknowledges the pause. Once paused, the marker remains active
    until an explicit accept, reject, or resume action; a transiently missing
    suggestion never resumes training on its own.
    Fase 1: honours ``adaptive_agent.pause_on_suggestion`` — an old scenario
    without the key (or with it off) never auto-pauses.
    Returns True when the state flag changed. Never raises.
    """
    try:
        from nebula.frontend.exec_interpreter import adaptive_flags
        from nebula.frontend.smac_chat import audit_event, auto_pause_status, execute_operator_action

        cards = _pending_suggestion_cards(state)
        status = auto_pause_status(deps.log_dir, scenario)
        if not status.get("active"):
            resolved = set(status.get("resolved_suggestion_keys", []) or [])
            cards = [card for card in cards if _suggestion_key(card) not in resolved]
        titles = [str(card.get("title") or card.get("id") or "") for card in cards]
        if not adaptive_flags(deps.config_dir, scenario).get("pause_on_suggestion", False):
            # Flag off: never pause on our behalf, but still clear a marker
            # left over from a previous run so we don't strand a resume.
            if status.get("active"):
                return clear_auto_pause(deps, scenario, "pause_on_suggestion disabled")
            state["auto_paused"] = {"active": False}
            return False
        nodes = state.get("nodes", []) or []
        any_running = any((n or {}).get("state") == "running" for n in nodes)
        running = str(state.get("status", "")).lower() == "running"
        if titles and running and any_running and not status.get("active"):
            sids, fids = _suggestion_ids(state)
            rnd = state.get("round")
            result = execute_operator_action(
                deps.config_dir, scenario, "all", "pause", {"paused": True}
            )
            if not result.get("ok"):
                audit_event(deps.log_dir, scenario, "smac-auto-pause", "auto_pause_failed",
                            {"suggestions": titles[:5], "round": rnd,
                             "nodes_ok": result.get("nodes_ok", []),
                             "nodes_missing": result.get("nodes_missing", []),
                             "nodes_failed": result.get("nodes_failed", []),
                             "detail": result.get("detail", "No se confirmó la pausa en todos los nodos")})
                state["auto_paused"] = {
                    "active": False, "failed": True,
                    "reason": "no se confirmó la pausa en todos los nodos",
                    "detail": result.get("detail", ""),
                    "nodes_ok": result.get("nodes_ok", []),
                    "nodes_missing": result.get("nodes_missing", []),
                    "nodes_failed": result.get("nodes_failed", []),
                }
                return True
            audit_event(deps.log_dir, scenario, "smac-auto-pause", "auto_paused",
                        {"suggestions": titles[:5],
                         "pending_suggestions": cards,
                         "suggestion_ids": sids[:20], "finding_ids": fids[:20],
                         "round": rnd,
                         "nodes_ok": result.get("nodes_ok", []),
                         "reason": f"{len(titles)} sugerencia(s) pendiente(s): {'; '.join(titles[:2])}"})
            state["auto_paused"] = {"active": True, "reason": "sugerencias pendientes",
                                    "suggestions": titles[:5], "suggestion_ids": sids[:20],
                                    "finding_ids": fids[:20], "round": rnd}
            state["pending_suggestions"] = cards
            return True
        if status.get("active"):
            # Suggestions can disappear from a transient panel snapshot. Keep
            # the training paused and restore their actionable cards for the UI.
            state["auto_paused"] = status
            state["pending_suggestions"] = status.get("pending_suggestions", [])
            return False
        state["auto_paused"] = status
        return False
    except Exception:
        return False


def clear_auto_pause(deps: SmacDeps, scenario: str, why: str) -> bool:
    """Resume after an explicit operator decision and confirmed node replies.

    The pause marker is retained when a node misses the resume command. Manual
    pauses are never touched. Never raises.
    """
    try:
        from nebula.frontend.smac_chat import audit_event, auto_pause_status, execute_operator_action

        status = auto_pause_status(deps.log_dir, scenario)
        if not status.get("active"):
            return False
        result = execute_operator_action(
            deps.config_dir, scenario, "all", "pause", {"paused": False}
        )
        if not result.get("ok"):
            audit_event(deps.log_dir, scenario, "smac-auto-pause", "auto_resume_failed",
                        {"why": why, "nodes_ok": result.get("nodes_ok", []),
                         "nodes_missing": result.get("nodes_missing", []),
                         "nodes_failed": result.get("nodes_failed", []),
                         "detail": result.get("detail", "No se confirmó la reanudación en todos los nodos")})
            return False
        resolved_cards = status.get("pending_suggestions", []) or []
        audit_event(deps.log_dir, scenario, "smac-auto-pause", "auto_resumed",
                    {"why": why, "nodes_ok": result.get("nodes_ok", []),
                     "resolved_suggestion_keys": [
                         _suggestion_key(card) for card in resolved_cards if isinstance(card, dict)
                     ]})
        return True
    except Exception:
        return False


def _ensure_confirmed_pause(deps: SmacDeps, scenario: str, username: str, why: str) -> tuple[bool, str]:
    """Before a live architecture change, require pause acknowledgements.

    This is a final gate at confirmation time: even if the panel poll that
    normally pauses on a suggestion was missed, the change is not executed
    while the training nodes are still running.
    """
    try:
        from nebula.frontend.exec_interpreter import adaptive_flags
        from nebula.frontend.smac_chat import audit_event, auto_pause_status, execute_operator_action

        if not adaptive_flags(deps.config_dir, scenario).get("pause_on_suggestion", False):
            return True, ""
        if auto_pause_status(deps.log_dir, scenario).get("active"):
            return True, ""
        panel = get_panel_state(deps, scenario, username, use_cache=False)
        if str(panel.get("status", "")).lower() != "running":
            return True, ""

        paused = execute_operator_action(deps.config_dir, scenario, "all", "pause", {"paused": True})
        if paused.get("ok"):
            audit_event(deps.log_dir, scenario, "smac-auto-pause", "auto_paused",
                        {"round": panel.get("round"), "reason": why,
                         "nodes_ok": paused.get("nodes_ok", [])})
            return True, ""

        detail = paused.get("detail") or "No todos los nodos confirmaron la pausa."
        audit_event(deps.log_dir, scenario, "smac-auto-pause", "auto_pause_failed",
                    {"round": panel.get("round"), "reason": why,
                     "nodes_ok": paused.get("nodes_ok", []),
                     "nodes_missing": paused.get("nodes_missing", []),
                     "nodes_failed": paused.get("nodes_failed", []), "detail": detail})
        return False, detail
    except Exception as e:
        return False, f"No se pudo confirmar la pausa antes del cambio: {e}"


async def handle_resume(deps: SmacDeps, session: dict, scenario: str) -> tuple[int, dict]:
    """Manual resume override while auto-paused (operator/admin only)."""
    username = (session or {}).get("user", "?")
    try:
        role = require_role(session, ROLE_ADMIN, ROLE_OPERATOR)
    except PermissionError as e:
        return 403, {"error": str(e)}
    if not scenario:
        return 400, {"error": "Field 'scenario' is required"}
    _ = role
    resumed = clear_auto_pause(deps, scenario, "manual resume")
    audit_event(deps.log_dir, scenario, username, "auto_resumed_manual", {"resumed": resumed})
    return 200, {
        "ok": resumed,
        "resumed": resumed,
        "detail": "La reanudación se confirmó en todos los nodos." if resumed
        else "La reanudación no quedó confirmada en todos los nodos; el escenario sigue pausado.",
    }


def _new_request_id(provided: str | None) -> str:
    return provided or uuid.uuid4().hex[:ACTION_ID_HEX]


def _crew_is_enabled(deps: SmacDeps, scenario: str) -> bool:
    try:
        from nebula.agentic.config import load_crew_config

        cfg = load_crew_config(deps.config_dir, scenario)
        return bool(cfg.enabled and deps.api_key)
    except Exception:
        return False


def _looks_spanish(message: str) -> bool:
    text = str(message or "").lower()
    return bool(
        any(ch in text for ch in "áéíóúñ¿¡")
        or any(word in text for word in ("qué", "que ", "cómo", "como ", "analiza", "recomienda",
                                         "siguiente", "cambia", "ajusta", "mejora", "nodo",
                                         "ronda", "agregador", "simulación", "escenario"))
    )


async def _run_crew_for(
    deps: SmacDeps,
    session: dict,
    scenario: str,
    state: dict,
    *,
    trigger: str,
    strategy: str | None = None,
):
    """Run the agentic crew for one snapshot; returns ``CrewResult`` or None."""
    if not _crew_is_enabled(deps, scenario):
        return None
    try:
        from nebula.frontend.agentic_context import run_crew

        return await run_crew(
            deps,
            scenario,
            str((session or {}).get("user", "?")),
            state=state,
            role=role_of(session),
            strategy=strategy,
            trigger=trigger,
        )
    except Exception as e:
        logging.warning(f"SMAC crew | disabled after error ({scenario}): {e}")
        return None


def _register_crew_proposal(
    result, deps: SmacDeps, scenario: str, username: str, *, spanish: bool = True
) -> tuple[list[dict], str]:
    """Register an actionable crew proposal as a pending (confirmable) action."""
    from nebula.frontend.agentic_context import crew_result_payload, decision_reply

    actions: list[dict] = []
    reply = decision_reply(result, "es" if spanish else "en")
    try:
        if result.actionable and result.proposal:
            proposals, rejected = _filter_action_proposals([result.proposal], deps, scenario)
            registered = register_pending_actions(proposals, scenario, username)
            actions = registered or []
            if rejected:
                reply = decision_reply(result, "es" if spanish else "en")
                reply += ("\n\n" if reply else "") + (
                    "No ofrecí el cambio porque el backend lo rechazó: " + "; ".join(rejected) + "."
                )
            else:
                reply = decision_reply(result, "es" if spanish else "en")
            if registered:
                audit_event(
                    deps.log_dir,
                    scenario,
                    username,
                    "crew_proposed",
                    {
                        "id": registered[0].get("id"),
                        "kind": result.proposal.get("kind"),
                        "params": result.proposal.get("params"),
                        "strategy": result.strategy,
                        "latency_ms": result.latency_ms,
                        "trace": crew_result_payload(result).get("trace"),
                    },
                )
    except Exception as e:
        logging.warning(f"SMAC crew | cannot register proposal ({scenario}): {e}")
    return actions, reply


def _llm_navigate_actions(
    answer: dict | None,
    pages: list[dict],
    scenario: str = "",
    allowed_scenarios: list[str] | None = None,
) -> list[dict]:
    """Pass through LLM-proposed 'navigate' actions (Sprint 7+).

    The model proposes a page id ('params.target') from the 'pages' catalog of
    the app; the backend resolves it to an internal URL, so the LLM never
    writes a URL. For a scenario page it may also name the scenario in
    'params.scenario' (needed when no scenario is open). Only scenarios in
    ``allowed_scenarios`` (the ones visible to this operator) are accepted.
    Legacy 'params.url' proposals are accepted only when they match a catalog
    page for an allowed scenario. Unknown targets, unauthorized scenarios and
    non-catalog URLs are dropped with a warning (never an open redirect).
    Never raises.
    """
    out: list[dict] = []
    seen: set[str] = set()
    try:
        from nebula.frontend.pages import page_url, resolve_nav_target, safe_scenario_name

        names: list[str] = []
        for name in [scenario, *(allowed_scenarios or [])]:
            safe = safe_scenario_name(str(name or ""))
            if safe and safe not in names:
                names.append(safe)
        allowed_urls: set[str] = set()
        for page in pages or []:
            if page.get("scenario"):
                for name in names:
                    url = page_url(page, name)
                    if url:
                        allowed_urls.add(url)
            else:
                url = page_url(page)
                if url:
                    allowed_urls.add(url)

        for action in (answer or {}).get("actions", []) or []:
            if not isinstance(action, dict) or action.get("kind") != "navigate":
                continue
            params = action.get("params") or {}
            requested = safe_scenario_name(str(params.get("scenario") or ""))
            if requested and requested not in names:
                logging.warning(
                    f"SMAC-Chat | dropping navigate to unauthorized scenario: {requested!r}"
                )
                continue
            nav_scenario = requested or safe_scenario_name(scenario)
            if not nav_scenario and len(names) == 1:
                nav_scenario = names[0]
            resolved = None
            target = params.get("target")
            if target:
                resolved = resolve_nav_target(target, pages, nav_scenario)
                if not resolved:
                    logging.warning(f"SMAC-Chat | dropping navigate to unknown page: {target!r}")
            if not resolved:
                url = str(params.get("url") or "")
                if url and url in allowed_urls:
                    resolved = {
                        "kind": "navigate",
                        "params": {"url": url},
                        "description": action.get("description") or "",
                    }
                else:
                    logging.warning(f"SMAC-Chat | dropping navigate to non-catalog url: {url!r}")
            if not resolved:
                continue
            url = str((resolved.get("params") or {}).get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            # La etiqueta del botón la escribe el modelo (en su idioma); la
            # del catálogo es solo el respaldo.
            resolved["description"] = action.get("description") or resolved.get("description") or ""
            out.append(resolved)
    except Exception:
        pass
    return out


def _page_scope(path: str) -> str:
    """Clasifica la página actual para decidir qué contexto global adjuntar."""
    clean = str(path or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if "/statistics" in clean or "/compare" in clean:
        return "comparison"
    if clean == "/platform/dashboard":
        return "dashboard"
    return "platform"


def _platform_reply(scenarios: list[dict], lang: str) -> str:
    """Respuesta determinista cuando no hay escenario ni LLM disponible."""
    if not scenarios:
        return (
            "No veo escenarios todavía. Puedes crear el primero desde el panel de "
            "despliegue."
            if lang != "en"
            else "I do not see any scenarios yet. You can create the first one from "
            "the deployment panel."
        )
    items = []
    for scenario in scenarios[:12]:
        name = str(scenario.get("name") or "")
        status = str(scenario.get("status") or "unknown")
        items.append(f"{name} ({status})")
    if lang != "en":
        return f"Hay {len(scenarios)} escenarios: " + ", ".join(items) + "."
    return f"There are {len(scenarios)} scenarios: " + ", ".join(items) + "."


def _nav_fallback_actions(
    message: str, pages: list[dict], scenario: str = "", lang: str = "es"
) -> tuple[list[dict], str]:
    """Deterministic navigation buttons for the common intents (LLM down).

    In the normal path the model detects the intent and proposes the page; this
    keeps the previous behaviour of always offering the creation page when the
    operator asks for a new scenario, and now also offers the dashboard when
    they ask where the scenarios are. Never raises.
    """
    actions: list[dict] = []
    link = ""
    try:
        from nebula.frontend.smac_chat import (
            NEW_SCENARIO_URL,
            wants_dashboard,
            wants_new_scenario,
        )

        path = ""
        purpose = ""
        if wants_new_scenario(message):
            path = NEW_SCENARIO_URL
            purpose = "Abrir la página de nuevo escenario" if lang != "en" else "Open the new scenario page"
        elif wants_dashboard(message):
            path = "/platform/dashboard"
            purpose = "Abrir el panel de escenarios" if lang != "en" else "Open the scenario dashboard"
        if path:
            target = ""
            catalog_purpose = ""
            for page in pages or []:
                if page.get("path") == path:
                    target = page.get("id") or ""
                    catalog_purpose = page.get("purpose") or ""
                    break
            actions = [{
                "kind": "navigate",
                "params": {"url": path, **({"target": target} if target else {})},
                "description": purpose or catalog_purpose,
            }]
            if path == NEW_SCENARIO_URL:
                link = (
                    f"Puedes crearlo aquí: {path}"
                    if lang != "en"
                    else f"You can create it here: {path}"
                )
            else:
                link = (
                    f"Puedes verlo aquí: {path}"
                    if lang != "en"
                    else f"You can see it here: {path}"
                )
    except Exception:
        actions, link = [], ""
    return actions, link


def _with_nav_fallback(
    actions: list[dict],
    reply: str,
    message: str,
    pages: list[dict],
    scenario: str,
    lang: str,
) -> tuple[list[dict], str]:
    """Add the deterministic navigation button when the model proposed none."""
    if any(a.get("kind") == "navigate" for a in actions):
        return actions, reply
    navs, link = _nav_fallback_actions(message, pages, scenario, lang)
    if not navs:
        return actions, reply
    return [*actions, *navs], f"{reply}\n{link}" if reply else link


async def handle_ask(
    deps: SmacDeps,
    session: dict,
    message: str,
    scenario: str,
    request_id: str | None = None,
    node: str | None = None,
    page: str = "",
) -> tuple[int, dict]:
    """Ask handler: rate limit → snapshot → Gemini (or deterministic fallback).

    ``page`` is the internal pathname the operator is looking at. It gives the
    model the current page and, on the dashboard/comparison page, the list of
    visible scenarios. Without an open scenario there is no runtime snapshot,
    but the model can still answer about the scenario catalog and navigate.

    Returns (http_status, payload). One Gemini call at a time per scenario
    (serialization avoids mismatched replies).
    """
    username = (session or {}).get("user", "?")
    rid = _new_request_id(request_id)
    if not message:
        return 400, {"request_id": rid, "error": "Field 'message' is required"}
    from nebula.frontend.metrics import synthetic as demo_data

    if demo_data.is_synthetic(scenario):
        return 200, {
            "request_id": rid,
            "reply": demo_data.chat_reply(scenario),
            "actions": [],
            "sources": [],
            "model": "demo-synthetic",
            "latency_ms": 0,
            "degraded": True,
            "synthetic": True,
        }
    if not scenario:
        if not check_rate_limit(username):
            return 429, {
                "request_id": rid,
                "error": f"Rate limit exceeded ({RATE_LIMIT_PER_MIN} messages/min). Slow down.",
            }
        from nebula.frontend.pages import describe_page

        lang = "es" if _looks_spanish(message) else "en"
        page_info = describe_page(deps.pages, page)
        scenarios = list_scenarios(deps.databases_dir, username, role_of(session))
        scope = _page_scope(page_info.get("path", ""))
        context = {
            "scenario": "",
            "scope": scope,
            "page": page_info,
            "scenarios": scenarios,
            "pages": deps.pages,
        }
        record_metric("ask_total")
        t0 = time.time()
        answer = await ask_gemini(
            message,
            context,
            deps.api_key,
            model=deps.chat_model,
            reasoning_effort=deps.chat_effort,
            timeout_s=deps.timeout_s,
            max_completion_tokens=deps.max_tokens,
        )
        latency_ms = int((time.time() - t0) * S_TO_MS)
        record_metric("latency_ms", latency_ms)
        if answer is None:
            record_metric("ask_degraded")
            navs, link = _nav_fallback_actions(message, deps.pages, "", lang)
            reply = link or _platform_reply(scenarios, lang)
            audit_event(
                deps.log_dir, "", username,
                "ask_navigate" if navs else "ask_platform_degraded",
                {"request_id": rid, "page": page_info.get("path", "")},
            )
            append_exchange(
                deps.log_dir, username, "", message, reply,
                [a.get("kind", "") for a in navs if a.get("kind")],
            )
            return 200, {
                "request_id": rid,
                "reply": reply,
                "actions": navs,
                "sources": [],
                "model": deps.chat_model,
                "latency_ms": latency_ms,
                "degraded": True,
            }
        allowed_scenarios = [str(s.get("name") or "") for s in scenarios]
        actions = _llm_navigate_actions(answer, deps.pages, "", allowed_scenarios)
        reply = answer.get("reply", "")
        if not actions:
            actions, reply = _with_nav_fallback(
                actions, reply, message, deps.pages, "", lang
            )
        audit_event(
            deps.log_dir, "", username, "ask_platform",
            {"request_id": rid, "page": page_info.get("path", "")},
        )
        append_exchange(
            deps.log_dir, username, "", message, reply,
            [a.get("kind", "") for a in actions if a.get("kind")],
        )
        return 200, {
            "request_id": rid,
            "reply": reply,
            "actions": actions,
            "sources": answer.get("sources", []),
            "model": deps.chat_model,
            "latency_ms": latency_ms,
        }
    if not check_rate_limit(username):
        return 429, {
            "request_id": rid,
            "error": f"Rate limit exceeded ({RATE_LIMIT_PER_MIN} messages/min). Slow down.",
        }
    record_metric("ask_total")
    audit_event(deps.log_dir, scenario, username, "ask", {"request_id": rid, "message": message[:AUDIT_TRUNC_CHARS]})
    t0 = time.time()
    # Sprint 8: el hilo se persiste con el texto original (sin el prefijo del
    # nodo seleccionado) para que la conversación continúe entre escenarios.
    operator_message = message
    crew_result = None
    from nebula.frontend.pages import describe_page

    page_info = describe_page(deps.pages, page)
    scope = _page_scope(page_info.get("path", ""))
    allowed_scenarios = [scenario]
    async with _lock_for(scenario):
        state = get_panel_state(deps, scenario, username)
        state = {**state, "page": page_info, "scope": scope}
        if scope in ("dashboard", "comparison"):
            scenarios = list_scenarios(deps.databases_dir, username, role_of(session))
            state["scenarios"] = scenarios
            allowed_scenarios = [str(s.get("name") or "") for s in scenarios]
        state["pages"] = deps.pages
        if node:
            message = f"[selected node: {node}] {message}"
        try:
            from nebula.agentic.prompts import is_decision_intent

            wants_crew = bool(is_decision_intent(operator_message))
        except Exception:
            wants_crew = False
        if wants_crew:
            crew_result = await _run_crew_for(
                deps, session, scenario, state, trigger="chat"
            )
            if crew_result is not None and crew_result.strategy in ("disabled", "carry_over"):
                # LLM unavailable/deadline: keep the battle-tested single-agent path.
                crew_result = None
        answer = None
        if crew_result is None:
            answer = await ask_gemini(
                message,
                state,
                deps.api_key,
                model=deps.chat_model,
                reasoning_effort=deps.chat_effort,
                timeout_s=deps.timeout_s,
                max_completion_tokens=deps.max_tokens,
            )
    latency_ms = int((time.time() - t0) * S_TO_MS)
    record_metric("latency_ms", latency_ms)
    lang = "es" if _looks_spanish(operator_message) else "en"
    if crew_result is not None:
        actions, reply = _register_crew_proposal(
            crew_result, deps, scenario, username, spanish=_looks_spanish(operator_message)
        )
        record_metric("crew_answered")
        if actions:
            record_metric("actions_proposed", len(actions))
        else:
            record_metric("crew_hold")
        actions, reply = _with_nav_fallback(
            actions, reply, operator_message, deps.pages, scenario, lang
        )
        audit_event(
            deps.log_dir, scenario, username, "ask_answered_crew",
            {"request_id": rid, "strategy": crew_result.strategy,
             "actions": [a.get("id") for a in actions if "id" in a]},
        )
        append_exchange(
            deps.log_dir, username, scenario, operator_message, reply,
            [a.get("kind", "") for a in actions if a.get("kind")],
        )
        _refresh_cached_conversation(deps, scenario, username)
        from nebula.frontend.agentic_context import crew_result_payload

        return 200, {
            "request_id": rid,
            "reply": reply,
            "actions": actions,
            "sources": [],
            "model": deps.chat_model,
            "latency_ms": latency_ms,
            "crew": crew_result_payload(crew_result),
        }
    if answer is None:
        record_metric("ask_degraded")
        fallback = deterministic_reply(state, message)
        fb_actions, fb_reply = _with_nav_fallback(
            fallback.get("actions", []) or [], str(fallback.get("reply", "")),
            operator_message, deps.pages, scenario, lang,
        )
        if fb_actions != (fallback.get("actions", []) or []):
            fallback = {**fallback, "reply": fb_reply, "actions": fb_actions}
        audit_event(deps.log_dir, scenario, username, "ask_degraded", {"request_id": rid})
        append_exchange(
            deps.log_dir,
            username,
            scenario,
            operator_message,
            str(fallback.get("reply", "")),
        )
        _refresh_cached_conversation(deps, scenario, username)
        return 200, {
            "request_id": rid,
            **fallback,
            "model": deps.chat_model,
            "latency_ms": latency_ms,
            "degraded": True,
        }
    record_metric("ask_gemini_ok")
    proposals, rejected = _filter_action_proposals(answer.get("actions", []), deps, scenario)
    actions = register_pending_actions(proposals, scenario, username)
    record_metric("actions_proposed", len(actions))
    # LLM-comprehended navigation: the model picks a destination KEY and the
    # backend resolves it to an internal URL (the LLM never writes URLs).
    # Validated against the registry, never registered (no confirmation).
    nav_actions = _llm_navigate_actions(answer, deps.pages, scenario, allowed_scenarios)
    actions = [*actions, *nav_actions]
    reply = answer.get("reply", "")
    if rejected:
        reply = (str(reply).rstrip() + "\n\n" if reply else "") + (
            "No ofrecí una o más acciones porque el backend las rechazó: "
            + "; ".join(rejected) + "."
        )
    if not nav_actions:
        # Deterministic fallback (also covers the degraded path above).
        actions, reply = _with_nav_fallback(
            actions, reply, operator_message, deps.pages, scenario, lang
        )
    audit_event(
        deps.log_dir, scenario, username, "ask_answered", {"request_id": rid, "actions": [a.get("id") for a in actions if "id" in a]}
    )
    append_exchange(
        deps.log_dir,
        username,
        scenario,
        operator_message,
        reply,
        [a.get("kind", "") for a in actions if a.get("kind")],
    )
    _refresh_cached_conversation(deps, scenario, username)
    return 200, {
        "request_id": rid,
        "reply": reply,
        "actions": actions,
        "sources": answer.get("sources", []),
        "model": deps.chat_model,
        "latency_ms": latency_ms,
    }


async def handle_analyze(deps: SmacDeps, session: dict, scenario: str) -> tuple[int, dict]:
    """One-shot structured analysis (State / Risks / Next actions)."""
    username = (session or {}).get("user", "?")
    if not scenario:
        return 400, {"error": "Field 'scenario' is required"}
    from nebula.frontend.metrics import synthetic as demo_data

    if demo_data.is_synthetic(scenario):
        return 200, {"analysis": demo_data.analysis_text(scenario),
                     "actions": [], "degraded": True, "synthetic": True}
    if not check_rate_limit(username):
        return 429, {"error": f"Rate limit exceeded ({RATE_LIMIT_PER_MIN} messages/min). Slow down."}
    state = get_panel_state(deps, scenario, username)
    crew_result = await _run_crew_for(deps, session, scenario, state, trigger="analyze")
    if crew_result is not None and crew_result.strategy not in ("disabled", "carry_over"):
        actions, reply = _register_crew_proposal(crew_result, deps, scenario, username)
        record_metric("crew_analyze")
        if actions:
            record_metric("actions_proposed", len(actions))
        audit_event(
            deps.log_dir, scenario, username, "analyze_crew",
            {"strategy": crew_result.strategy, "actions": [a.get("id") for a in actions if "id" in a]},
        )
        from nebula.frontend.agentic_context import crew_result_payload

        return 200, {
            "analysis": reply,
            "actions": actions,
            "crew": crew_result_payload(crew_result),
        }
    answer = await ask_gemini(
        "Analyze the current federation state.",
        state,
        deps.api_key,
        model=deps.chat_model,
        reasoning_effort=deps.chat_effort,
        timeout_s=deps.timeout_s,
        max_completion_tokens=deps.max_tokens,
        system_prompt=ANALYZE_SYSTEM_PROMPT,
    )
    if answer is None:
        fallback = deterministic_reply(state, "")
        return 200, {"analysis": fallback["reply"], "degraded": True}
    audit_event(deps.log_dir, scenario, username, "analyze", {})
    return 200, {"analysis": answer.get("reply", "")}


def handle_propose(
    deps: SmacDeps, session: dict, scenario: str, kind: str, params: dict, description: str
) -> tuple[int, dict]:
    """Propose a control action (operator/admin only). Returns the confirmation record."""
    username = (session or {}).get("user", "?")
    try:
        role = require_role(session, ROLE_ADMIN, ROLE_OPERATOR)
    except PermissionError as e:
        return 403, {"error": str(e)}
    from nebula.frontend.metrics import synthetic as demo_data

    if demo_data.is_synthetic(scenario):
        return 400, {"error": "Escenario de demostración sintético: no admite acciones."}
    if kind not in ACTION_KINDS or not scenario:
        return 400, {"error": "A valid 'kind' and 'scenario' are required"}
    normalized = _normalize_action_proposal(
        {"kind": kind, "params": params or {}, "description": description or kind}, scenario
    )
    kind, params = normalized["kind"], normalized["params"]
    if kind == "propose_new_simulation":
        params = _attach_batch_resume_checkpoint(deps, scenario, params)
    if kind == "stop_scenario" and role != ROLE_ADMIN:
        return 403, {"error": "stop_scenario requires the admin role"}
    if kind == "rollback_action" and role != ROLE_ADMIN:
        return 403, {"error": "rollback_action requires the admin role"}
    if kind == "propose_architecture_change":
        # Sprint 4: sin costo no hay propuesta; el backend revalida límites
        # con datos medidos aunque lo declarado pase.
        ok, reason = _guard_architecture_change(deps, scenario, params or {})
        if not ok:
            audit_event(
                deps.log_dir, scenario, username, "action_rejected",
                {"id": None, "kind": kind, "params": params, "reason": reason, "guard": "cost-model"},
            )
            return 400, {"error": reason}
    if kind == "resume_from":
        # Sprint 6: el checkpoint debe existir y validar en TODOS los nodos
        # del padre; si no, 400 explícito sin registrar nada.
        from nebula.frontend.smac_chat import _validate_resume

        ok, reason, _child = _validate_resume(deps.config_dir, params or {})
        if not ok:
            audit_event(
                deps.log_dir, scenario, username, "action_rejected",
                {"id": None, "kind": kind, "params": params, "reason": reason, "guard": "checkpoint"},
            )
            return 400, {"error": reason}
    if kind == "propose_new_simulation":
        # Fase 4: guard estructural + costo de 5 rubros recalculado con datos
        # medidos; falla → 400 + auditoría guard: cost-model.
        ok, reason = _guard_new_simulation(deps, scenario, params or {})
        if not ok:
            audit_event(
                deps.log_dir, scenario, username, "action_rejected",
                {"id": None, "kind": kind, "params": params, "reason": reason, "guard": "cost-model"},
            )
            return 400, {"error": reason}
    registered = register_pending_actions(
        [{"kind": kind, "params": params or {}, "description": description or kind}], scenario, username
    )
    if not registered:
        return 400, {"error": "Invalid action"}
    record_metric("actions_proposed", len(registered))
    # Fase A: capturar digest base para medir el resultado tras la ejecución.
    try:
        from . import smac_chat

        smac_chat.set_pending_extra(registered[0]["id"], digest_before=_scenario_digest(deps, scenario))
    except Exception:
        pass
    # Sprint 3: la propuesta guarda kind+params (el trigger/previous de una
    # sugerencia viajan en params) y la ronda actual para la ventana de cooldown.
    audit_event(
        deps.log_dir,
        scenario,
        username,
        "action_proposed",
        {
            "id": registered[0]["id"],
            "kind": kind,
            "params": params,
            "description": description or kind,
            "round": _rounds_completed_now(deps.log_dir, deps.databases_dir, scenario),
        },
    )
    return 200, registered[0]


async def _execute_record(deps: SmacDeps, record: dict) -> dict:
    """Execute a validated pending record and audit the outcome."""
    # Final gate at execution time protects routes which did not pass through
    # the chat proposal normalizer and catches stale costs before mutation.
    if record.get("kind") == "propose_architecture_change":
        ok, reason = _guard_architecture_change(deps, record["scenario"], record.get("params") or {})
        if not ok:
            return {"ok": False, "detail": reason}
    elif record.get("kind") == "propose_new_simulation":
        ok, reason = _guard_new_simulation(deps, record["scenario"], record.get("params") or {})
        if not ok:
            return {"ok": False, "detail": reason}
    # Freeze the measured baseline before the mutation so the saved checkpoint
    # cannot accidentally use values read after an action has run.
    projected, baseline = _projection_for(deps, record)
    # Fase B: capturar el snapshot pre-cambio (estado para revertir) ANTES de
    # ejecutar, para acciones reversibles (agregador/pausa).
    _capture_snapshot(deps, record)
    result = await execute_action(
        record, deps.config_dir, deps.controller_host, deps.controller_port, deps.controller_name,
        deps.log_dir,
        controller_base_url=deps.controller_base_url,
        controller_token=deps.controller_token,
    )
    if result.get("ok"):
        record_metric("actions_executed_ok")
    else:
        record_metric("actions_executed_fail")
    # Sprint 7: toda ejecución audita costo proyectado + baseline + resultado.
    payload = {
        "id": record["id"],
        "kind": record["kind"],
        # Sprint 3: params (con trigger/previous/new de la sugerencia) y
        # ronda de ejecución: traza métrica→prev/new→resultado.
        "params": record.get("params", {}),
        "description": record.get("description", ""),
        "round": _rounds_completed_now(deps.log_dir, deps.databases_dir, record["scenario"]),
        "projected_cost": projected,
        "baseline": baseline,
        "ok": result.get("ok"),
        "partial": bool(result.get("partial")),
        "nodes_ok": result.get("nodes_ok", []),
        "nodes_missing": result.get("nodes_missing", []),
        "nodes_failed": result.get("nodes_failed", []),
        "detail": str(result.get("detail", ""))[:AUDIT_TRUNC_CHARS],
    }
    # Fase 4: traza el linaje del borrador (id, padre, cambios).
    if record.get("kind") == "propose_new_simulation":
        payload["draft_id"] = result.get("draft_id")
        payload["parent"] = result.get("parent") or (record.get("params") or {}).get("parent")
        payload["changes"] = (record.get("params") or {}).get("changes")
    audit_event(deps.log_dir, record["scenario"], record["username"], "action_executed", payload)
    return result


def _capture_snapshot(deps: SmacDeps, record: dict) -> None:
    """Save a pre-action snapshot for reversible kinds (Fase B rollback)."""
    try:
        kind = record.get("kind")
        if kind not in ("select_aggregator", "pause_node", "resume_node", "propose_architecture_change"):
            return
        from . import smac_chat

        snapshot = {
            "action_id": record.get("id"),
            "kind": kind,
            "params": record.get("params", {}),
            "digest_before": _scenario_digest(deps, record.get("scenario", "")),
        }
        if kind == "select_aggregator":
            snapshot["previous_algorithm"] = _current_aggregator(deps, record.get("scenario", ""))
        smac_chat.save_snapshot(deps.log_dir, record.get("scenario", ""), snapshot)
    except Exception:
        pass


def _current_aggregator(deps: SmacDeps, scenario: str) -> str | None:
    try:
        from nebula.frontend.exec_interpreter import current_aggregator, read_audit_tail
        from nebula.frontend.smac_chat import _read_json_file

        scene = _read_json_file(
            os.path.join(deps.config_dir or "", scenario, "scenario.json")) or {}
        declared = (scene.get("scenario") or {}).get("aggregation") or scene.get("aggregation")
        audit_tail = read_audit_tail(deps.log_dir, scenario) if deps.log_dir else []
        alg, _source = current_aggregator(declared, audit_tail)
        return alg
    except Exception:
        return None


def _projection_for(deps: SmacDeps, record: dict) -> tuple[Any, Any]:
    """Best-effort (projected_cost, baseline) for the execution audit (Sprint 7).

    Architecture proposals carry their guarded cost in params; other kinds get
    a trivial projection (no training impact) or a recomputed one when cheap.
    Baselines come from the cached digest. Never raises; (None, None) on failure.
    """
    try:
        params = record.get("params", {}) or {}
        if isinstance(params.get("cost"), dict):
            claimed = params["cost"]
        else:
            claimed = {"note": "no training mutation expected",
                       "basis": "heuristic", "kind": record.get("kind")}
        baseline = None
        try:
            measured, _topo = _cost_guard_context(deps, record.get("scenario", ""))
            if measured:
                baseline = {k: (v or {}).get("final") for k, v in measured.items()
                            if isinstance(v, dict) and v.get("final") is not None}
                baseline["rounds_completed"] = measured.get("rounds_completed")
        except Exception:
            pass
        return claimed, baseline
    except Exception:
        return None, None


async def handle_confirm(
    deps: SmacDeps, session: dict, action_id: str, confirm: bool, confirm_name: str | None = None
) -> tuple[int, dict]:
    """Confirm (or discard) a proposed action by its single-use token."""
    username = (session or {}).get("user", "?")
    record = peek_pending_action(action_id)
    if record is None:
        return 404, {"ok": False, "detail": "Action expired or unknown. Ask again to re-propose it."}
    if not confirm:
        pop_pending_action(action_id)
        record_metric("actions_rejected")
        # Sprint 3: el rechazo guarda kind+params para que la política de
        # cooldown pueda suprimir la re-sugerencia del mismo objetivo.
        audit_event(
            deps.log_dir,
            record["scenario"],
            username,
            "action_rejected",
            {"id": action_id, "kind": record.get("kind"), "params": record.get("params", {})},
        )
        try:
            from . import smac_chat

            smac_chat.save_decision_memory_entry(
                deps.log_dir,
                record["scenario"],
                {
                    "suggestion_id": action_id,
                    "kind": record.get("kind"),
                    "params": record.get("params", {}),
                    "decision": "rejected",
                },
            )
        except Exception:
            pass
        # Sprint 7+: la decisión (también rechazar) reanuda tras una auto-pausa.
        try:
            clear_auto_pause(deps, record["scenario"], f"confirm:{action_id}:rejected")
        except Exception:
            pass
        return 200, {"ok": False, "detail": f"Action discarded: {record['description']}"}
    try:
        role = require_role(session, ROLE_ADMIN, ROLE_OPERATOR)
    except PermissionError as e:
        pop_pending_action(action_id)
        return 403, {"ok": False, "detail": str(e)}
    if not can_execute_kind(role, record["kind"]):
        pop_pending_action(action_id)
        return 403, {"ok": False, "detail": f"Role '{role}' cannot execute {record['kind']}"}
    if record["kind"] == "stop_scenario" and (confirm_name or "").strip() != record["scenario"]:
        # Reinforced confirmation for the high-risk action: type the scenario name.
        return 200, {
            "ok": False,
            "detail": "Type the scenario name to confirm stopping it.",
            "needs_confirm_name": True,
        }
    if record["kind"] in (
        "select_aggregator", "propose_architecture_change", "propose_new_simulation"
    ):
        # The panel can display a proposal for several seconds. Revalidate
        # architecture round targets at confirmation time so a live run cannot
        # accept an early-stop action whose target it has already passed.
        if record["kind"] == "propose_architecture_change":
            ok, reason = _guard_architecture_change(
                deps, record["scenario"], record.get("params") or {}
            )
            if not ok:
                pop_pending_action(action_id)
                audit_event(
                    deps.log_dir, record["scenario"], username, "action_rejected",
                    {"id": action_id, "kind": record.get("kind"),
                     "params": record.get("params", {}), "reason": reason,
                     "guard": "fresh-round-target"},
                )
                try:
                    clear_auto_pause(deps, record["scenario"], f"confirm:{action_id}:stale")
                except Exception:
                    pass
                return 200, {"ok": False, "stale": True, "detail": reason}
        pause_ok, pause_detail = _ensure_confirmed_pause(
            deps, record["scenario"], username, f"confirm:{action_id}"
        )
        if not pause_ok:
            return 200, {
                "ok": False,
                "retryable": True,
                "detail": "No ejecuté el cambio porque faltó confirmar la pausa en todos los nodos. " + pause_detail,
            }
    pop_pending_action(action_id)
    record_metric("actions_confirmed")
    audit_event(deps.log_dir, record["scenario"], username, "action_confirmed", {"id": action_id})
    result = await _execute_record(deps, record)
    # Sprint 7+/Fase 3: el cambio se aplica en pausa y la decisión reanuda —
    # salvo que el broadcast quede PARCIAL: entonces NO se reanuda en silencio
    # (se alerta y se pregunta). El marcador de auto-pausa queda activo.
    partial = bool(isinstance(result, dict) and result.get("partial"))
    action_ok = bool(isinstance(result, dict) and result.get("ok"))
    # Fase 4: aceptar una nueva simulación NO reanuda la original (queda pausada,
    # intacta, con su checkpoint pre-cambio): el operador decide cuándo detenerla.
    new_sim = record.get("kind") == "propose_new_simulation" and bool(result.get("ok"))
    try:
        from .smac_chat import auto_pause_status
        was_auto_paused = bool(auto_pause_status(deps.log_dir, record["scenario"]).get("active"))
    except Exception:
        was_auto_paused = False
    resume_result: bool | None = None
    if partial or (not action_ok and was_auto_paused):
        try:
            audit_event(deps.log_dir, record["scenario"], username, "auto_resume_skipped",
                        {"id": action_id, "reason": "partial change" if partial else "action failed",
                         "nodes_missing": (result or {}).get("nodes_missing", []),
                         "nodes_failed": (result or {}).get("nodes_failed", [])})
        except Exception:
            pass
    elif new_sim:
        # La original permanece pausada a propósito; solo se audita el hito.
        try:
            audit_event(deps.log_dir, record["scenario"], username, "auto_resume_skipped",
                        {"id": action_id, "reason": "new simulation draft accepted",
                         "draft_id": (result or {}).get("draft_id"),
                         "parent": (result or {}).get("parent")})
        except Exception:
            pass
    elif was_auto_paused:
        try:
            resume_result = clear_auto_pause(deps, record["scenario"], f"confirm:{action_id}:executed")
        except Exception:
            resume_result = False
    out = dict(result) if isinstance(result, dict) else {"ok": bool(result)}
    if was_auto_paused and (partial or not action_ok or resume_result is False):
        out["resume_required"] = True
        out["auto_resumed"] = False
        if partial:
            out["partial"] = True
            pause_detail = "cambio PARCIAL"
        elif not action_ok:
            pause_detail = "cambio no aplicado"
        else:
            pause_detail = "cambio aplicado, pero no se confirmó la reanudación"
        out["detail"] = (out.get("detail") or "") + \
            f" | {pause_detail}: la simulación sigue pausada; revisa el estado antes de reanudar."
    elif resume_result is True:
        out["auto_resumed"] = True
    elif new_sim:
        out["auto_resumed"] = False
    # Fase A: registrar en memoria de decisiones el resultado de lo aceptado y
    # medir el outcome (digest antes/después) para alimentar futuras sugerencias.
    try:
        from . import smac_chat

        smac_chat.save_decision_memory_entry(
            deps.log_dir,
            record["scenario"],
            {
                "suggestion_id": action_id,
                "kind": record.get("kind"),
                "params": record.get("params", {}),
                "decision": "accepted",
                "outcome": _record_action_outcome(deps, record, result),
            },
        )
    except Exception:
        pass
    return 200, out


def _record_action_outcome(deps: SmacDeps, record: dict, result: dict) -> dict:
    """Measure whether the accepted change improved the scenario (Fase A).

    Compares the aggregated digest before/after using the scenario's own
    metrics window; degrades gracefully to ``unknown`` when not measurable.
    """
    outcome = {"status": "unknown", "improved": None, "delta": {}}
    try:
        scenario = record.get("scenario") or ""
        after = _scenario_digest(deps, scenario)
        before = record.get("digest_before") or {}
        if not before:
            outcome["status"] = "baseline"
            outcome["after"] = after
            return outcome
        delta = {}
        for key in ("accuracy", "f1", "loss"):
            if key in before and key in after:
                try:
                    b = float(before[key])
                    a = float(after[key])
                except (TypeError, ValueError):
                    continue
                delta[key] = round(a - b, 6)
        outcome["delta"] = delta
        if delta:
            # accuracy/f1 subir es bueno; loss bajar es bueno.
            good = delta.get("accuracy", 0) + delta.get("f1", 0) - delta.get("loss", 0)
            outcome["improved"] = good > 0
            outcome["status"] = "measured"
    except Exception:
        pass
    return outcome


def _scenario_digest(deps: SmacDeps, scenario: str) -> dict:
    """Best-effort aggregated metric digest for a scenario (last round)."""
    digest: dict = {}
    try:
        from nebula.frontend.metrics import MetricsService

        payload, _ = MetricsService(log_dir=deps.log_dir, databases_dir=deps.databases_dir).summary(scenario)
        m = payload.get("metrics", {}) or {}
        for key in ("accuracy", "f1_macro", "loss"):
            entry = m.get(key)
            if isinstance(entry, dict):
                val = entry.get("final", entry.get("mean", entry.get("last")))
            else:
                val = entry
            if val is not None:
                digest[key] = val
    except Exception:
        pass
    return digest


async def handle_execute_token(
    deps: SmacDeps, session: dict, action: dict, confirmation_token: str
) -> tuple[int, dict]:
    """Spec §4.3 unified execution: {action: {type, params}, confirmation_token}.

    The token binds the exact proposal (kind + params); mismatches are rejected
    without consuming the token.
    """
    action = action or {}
    record = peek_pending_action(confirmation_token)
    if record is None:
        return 404, {"status": "error", "detail": "Invalid or expired confirmation token."}
    if action.get("type") != record["kind"] or (action.get("params") or {}) != record["params"]:
        return 400, {"status": "error", "detail": "Action does not match the confirmed proposal."}
    status, result = await handle_confirm(
        deps, session, confirmation_token, True, (action.get("params") or {}).get("confirm_name")
    )
    if isinstance(result, dict) and "needs_confirm_name" in result:
        return 200, {"status": "needs_confirm_name", "detail": result["detail"]}
    if status != 200:
        return status, {"status": "error", "detail": result.get("detail", "error")}
    return 200, {"status": "ok" if result.get("ok") else "error", "detail": result.get("detail", "")}


def _sse_event(name: str, payload: dict) -> str:
    import json as _json

    return f"event: {name}\ndata: {_json.dumps(payload)}\n\n"


def _node_idx_from_target(target: str) -> str | None:
    """Extract a node idx from a decision target string."""
    import re as _re

    m = _re.search(r"'node':\s*'(\d+)'|\"node\":\s*\"(\d+)\"|node\D*(\d+)", str(target or ""))
    if not m:
        return None
    return next(g for g in m.groups() if g is not None)


def _diff_node_events(scenario: str, nodes: list, prev_states: dict) -> list[str]:
    """SSE chunks for node state transitions; updates prev_states in place."""
    chunks = []
    for node in nodes:
        idx, st = node["idx"], node["state"]
        prev = prev_states.get(idx)
        if prev is not None and prev != st:
            if st in ("offline", "stopped"):
                chunks.append(_sse_event("node_offline", {"scenario": scenario, "node": idx, "state": st}))
            elif prev in ("offline", "stopped", "paused") and st == "running":
                chunks.append(_sse_event("node_back", {"scenario": scenario, "node": idx, "state": st}))
        prev_states[idx] = st
    return chunks


def _diff_decision_events(scenario: str, decisions: list) -> list[str]:
    """SSE chunks for high-signal new agent decisions."""
    chunks = []
    for dec in decisions:
        if dec.get("action") == "exclude_node":
            nid = _node_idx_from_target((dec.get("extra") or {}).get("target"))
            chunks.append(
                _sse_event(
                    "predicted_straggler",
                    {"scenario": scenario, "node": nid, "explanation": dec.get("explanation", "")},
                )
            )
        elif dec.get("action") == "select_aggregator":
            chunks.append(
                _sse_event("aggregator_switched", {"scenario": scenario, "explanation": dec.get("explanation", "")})
            )
    return chunks


async def watch_scenario_events(
    deps: SmacDeps,
    scenario: str,
    username: str,
    max_wait_s: float = SSE_MAX_WAIT_S,
    poll_s: float = SSE_POLL_S,
    max_events: int | None = None,
):
    """Yield SSE events for proactive alerts (spec §4.5, P2).

    Watches the SMAC decision log (predicted stragglers, aggregator switches)
    and scenario status (node offline/back, scenario finished) by diffing
    successive snapshots.
    """
    import asyncio as _asyncio

    deadline = time.time() + max_wait_s
    prev_states: dict[str, str] = {}
    prev_status: str | None = None
    seen_decisions = -1
    emitted = 0
    while time.time() < deadline:
        try:
            state = get_panel_state(deps, scenario, username, use_cache=False)
        except Exception:
            await _asyncio.sleep(poll_s)
            continue
        status = state.get("status")
        if prev_status is not None and status != prev_status:
            yield _sse_event("scenario_status", {"scenario": scenario, "from": prev_status, "to": status})
            emitted += 1
            if status in SCENARIO_DONE_STATES:
                yield _sse_event("scenario_finished", {"scenario": scenario, "status": status})
                return
        prev_status = status
        for chunk in _diff_node_events(scenario, state.get("nodes", []), prev_states):
            yield chunk
            emitted += 1
        decisions = state.get("recent_decisions", [])
        if seen_decisions == -1:
            seen_decisions = len(decisions)
        elif len(decisions) > seen_decisions:
            for chunk in _diff_decision_events(scenario, decisions[seen_decisions:]):
                yield chunk
                emitted += 1
            seen_decisions = len(decisions)
        if max_events is not None and emitted >= max_events:
            return
        await _asyncio.sleep(poll_s)
