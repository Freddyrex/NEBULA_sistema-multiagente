# Capa agentic de NEBULA: agente principal y sub-agentes

Documento de referencia que explica **qué está implementado** en la capa agentic
de NEBULA y **cómo funciona** el agente principal y sus sub-agentes.

> **Complemento, no sustituto.** El runbook operativo (activación, variables,
> métricas, rollback) está en [`agentic-crew.md`](./agentic-crew.md). La decisión
> de diseño está en [`adr/0001-smac-crewai-multiagent.md`](./adr/0001-smac-crewai-multiagent.md).
> Este documento explica la arquitectura y el comportamiento real del código.

---

## 1. Resumen ejecutivo

La capa agentic de NEBULA **no es un CrewAI multi-agente clásico**. Es una
**orquestación determinista de llamadas LLM estructuradas** con el siguiente
esquema:

```
ContextPack (evidencia)  →  especialistas (roles de prompt)  →  estrategia de
agregación  →  guardrails deterministas  →  propuesta  →  confirmación humana
```

Tres Consequences de ese diseño:

1. **Los sub-agentes no son objetos persistentes.** Cada "especialista" es *una
   llamada LLM* con un prompt de rol distinto, ejecutada en paralelo.
2. **La seguridad no depende del LLM.** Whitelist de palancas, guardrails
   deterministas, RBAC y confirmación humana son la última palabra.
3. **Hay una capa CrewAI "de libro" (`agents.py`, `tasks.py`) que no está
   cableada en producción.** Ver [§12](#12-lo-que-no-está-cableado).

---

## 2. Mapa de la capa

```
                         ┌──────────────────────────────────────┐
                         │  Controller (FastAPI)                │
   usuario ──chat/ask──► │                                      │
                         │  is_decision_intent()  ← puerta      │
                         │        │                             │
                         │        ▼                             │
                         │  CrewOrchestrator.decide()           │
                         │   ├─ caché (state_hash)              │
                         │   ├─ ContextPack                     │
                         │   ├─ estrategia (voting/role/…)      │
                         │   │    └─ especialistas ─┐            │
                         │   ├─ consensus (determinista)         │
                         │   ├─ guardrails (7 checks)           │
                         │   └─ proposal + CrewTrace            │
                         └────────────┬─────────────────────────┘
                                      │ propose → confirm → execute
                                      │ (RBAC + token single-use)
                         ┌────────────▼─────────────────────────┐
                         │  Backend SMAC (ejecución real)       │
                         └──────────────────────────────────────┘

                         ┌──────────────────────────────────────┐
  ronda FL ──► nodo ───► │  CrewReasoning (SA component)        │
                         │   snapshot anonimizado → ContextPack  │
                         │   → decide() → SACommand              │
                         │   → SuggestionBuffer → arbitraje     │
                         └──────────────────────────────────────┘
```

### Archivos clave

| Archivo | Rol |
|---|---|
| `nebula/agentic/orchestrator.py` | Pipeline principal: caché, deadlines, RPM, estrategias, guardrails, proposal, traza |
| `nebula/agentic/strategies.py` | `fast_path` / `voting` / `role` / `debate` / `carry_over`, `select_specialists`, `_consensus` |
| `nebula/agentic/prompts.py` | Roles y prompts (inline en Python), `is_decision_intent` |
| `nebula/agentic/schemas.py` | Contratos tipados + JSON Schemas + parsers tolerantes |
| `nebula/agentic/context.py` | `ContextPack` determinista y redactado + `state_hash` |
| `nebula/agentic/patterns.py` | Registro de palancas reales de NEBULA + canonicalización |
| `nebula/agentic/guardrails.py` | 7 checks deterministas sobre la decisión |
| `nebula/agentic/config.py` | `CrewConfig` + carga con prioridad scenario > env > defaults |
| `nebula/agentic/llm.py` | `GeminiBackend` (REST) + protocolo `LLMBackend` |
| `nebula/agentic/agents.py` | Adaptador CrewAI opcional (`CrewAIBackend`) — **sin uso** |
| `nebula/agentic/tasks.py` | Builders de `Task` CrewAI — **sin uso** |
| `nebula/agentic/trace.py` | `TraceStore` → `crew_trace.jsonl` |
| `nebula/frontend/agentic_context.py` | Fachada frontend (`run_crew`) |
| `nebula/frontend/smac_api.py` | Handlers ask/analyze/propose/confirm/execute + RBAC |
| `nebula/frontend/exec_interpreter.py` | Intérprete determinista que **produce los findings** |
| `nebula/core/.../cognitive/crew_reasoning_agent.py` | `CrewReasoning` (nodo) |

---

## 3. El agente principal: `CrewOrchestrator`

No existe una clase `MainAgent`. El agente principal es
`CrewOrchestrator` (`nebula/agentic/orchestrator.py:98`), un orquestador de
pipeline cuyo docstring define la secuencia:
`cache → fast-path → strategy → guardrails → proposal/trace`.

### 3.1 Estado interno

| Atributo | Descripción |
|---|---|
| `self._cfg` | `CrewConfig` efectiva (estrategia, modelos, timeouts, límites) |
| `self._backend` | `GeminiBackend` por defecto (`orchestrator.py:111`) |
| `self._guardrails` | `GuardrailEngine` (`orchestrator.py:112-114`) |
| `self._trace_store` | `TraceStore` opcional (`orchestrator.py:115`) |
| `self._cache` | `dict[(scenario, state_hash)] → (timestamp, CrewResult)` (`orchestrator.py:117`) |

El **rate limiter de RPM** (`orchestrator.py:42-67`) es **global y compartido
entre instancias**, de modo que varios escenarios no pueden multiplicar el
consumo de la API.

### 3.2 El contrato de salida

`CrewResult` (`orchestrator.py:80-95`) es lo que devuelve `decide()`:

- `decision` — `CrewDecision` con patrones, confianza, rationale y evidencia.
- `proposal` — dict accionable (`kind` + `params` + `description`) o `None`.
- `trace` — `CrewTrace` con veredictos, guardrails, tokens y latencia.
- `fallback` / `blocked` / `latency_ms` / `guardrails` / `meta`.

`decision.actionable` es `True` solo si hay propuesta, no está bloqueada y los
guardrails pasaron (`orchestrator.py:95`).

### 3.3 El pipeline `decide()`

`orchestrator.py:172-296`, en orden:

| # | Paso | Ubicación |
|---|---|---|
| 1 | Si la feature está OFF → `hold_decision` + `fallback="disabled"` | `:186-191` |
| 2 | Construir `ContextPack` (determinista, redactado) desde `state` | `:193-199` |
| 3 | Candidatos = `suggestions` del caller o `ctx.costs.candidates` | `:200-202` |
| 4 | **Caché** por `(scenario, ctx.state_hash)` → si hay hit, return | `:203-206` |
| 5 | Resolver estrategia: la pedida o `_select_auto()` | `:208-209` |
| 6 | Calcular `deadline = now + total_timeout_s` (8 s) | `:210` |
| 7 | Ejecutar estrategia con `asyncio.wait_for` | `:298-324` |
| 8 | Validar guardrails → si falla, **veto** → `hold_decision` | `:241-249` |
| 9 | Convertir a `proposal` (o `None`) | `:251`, `:347-403` |
| 10 | Escribir `CrewTrace` y actualizar métricas | `:253-282` |

Detalles importantes:

- **La caché se escribe al final** (`orchestrator.py:295`), así que solo se
  cachean decisiones completas (no vetadas por guardrails).
- **Si no hay decisión** (`result.decision is None`) se degrada a
  `carry_over_result` (`orchestrator.py:236-238`) y se incrementa la métrica
  `fallbacks`.
- **La estrategia `voting` tiene un reintento de escalada**: si no hay consenso
  y quedan >2 s de presupuesto, reintenta con `role` (`orchestrator.py:225-228`).
- **El veto de guardrails preserva la evidencia** de la decisión vetada
  (`orchestrator.py:248`).

### 3.4 Resolución automática de estrategia

`_select_auto()` (`orchestrator.py:159-170`):

```python
if fast_path_decision(...) is not None:   return "fast_path"
if not ctx.findings and not suggestions:   return "fast_path"
domains  = len(select_specialists(ctx, max_agents))
critical = hay algún finding con severity == "critical"

if debate_enabled and critical:           return "debate"
if critical or domains > 2:               return "role"
return "voting"
```

> **Comportamiento real vs. documentación.** Como `select_specialists()` siempre
> rellena hasta `max(2, min(5, max_agents))` dominios (`strategies.py:256-261`),
> con el valor por defecto `max_agents=4` se obtienen **4 dominios** y por tanto
> `auto` resuelve **siempre `role`** (o `debate` si hay crítico y debate está
> habilitado). La rama `voting` de `auto` solo es alcanzable con
> `max_agents <= 2`. La documentación de `agentic-crew.md:52-53` describe
> "fast-path → Voting → Role", lo que no refleja el código actual.

### 3.5 Control de presupuesto y llamadas LLM

`_run_llm_strategy()` (`orchestrator.py:298-324`):

1. Si queda ≤0,5 s o el backend está deshabilitado → `carry_over`.
2. **Reserva de cuota RPM** por número de llamadas *esperadas*:
   - `voting` → `max_agents`
   - `role` → `min(3, max_agents)`
   - `debate` → `max(2, 2 * debate_max_turns)`
3. Si la reserva falla → `carry_over("rate_limit")`.
4. Ejecuta con `asyncio.wait_for(..., timeout=remaining)`.
5. `TimeoutError` → `carry_over("deadline")`; otra excepción →
   `carry_over("error:<Tipo>")`.

---

## 4. El contexto: `ContextPack` (la evidencia)

`nebula/agentic/context.py:170-246` construye un `ContextPack` **determinista**
a partir del estado del escenario:

- **Findings**: los problemas detectados por el intérprete determinista
  (`exec_interpreter.py`), que es quien realmente detecta `accuracy_plateau`,
  `straggler`, `cpu_pressure`, `f1_recall_gap`, `byzantine_suspected`, etc.
  Los thresholds viven en `nebula/frontend/interpreter_thresholds.yaml`.
- **Costs**: candidatos de acción ya calculados por el sistema.
- **state_hash**: hash del estado; es la clave de caché y de deduplicación.
- **Redacción**: el pack se sanea antes de enviarse al prompt.

`ContextPack.to_prompt_payload(max_bytes)` (`schemas.py:363-396`) lo serializa
con compactación en dos pasos para no exceder el presupuesto de tokens.

**El LLM no detecta nada**: recibe findings ya detectados. Es un
*reasoner sobre evidencia*, no un sensor.

---

## 5. Los sub-agentes: los especialistas

### 5.1 Definición

Los especialistas están definidos como **roles de prompt** en
`nebula/agentic/prompts.py:11-48` (`SPECIALISTS`), con cuatro lentes:

| Clave | Lente | Findings que la activan |
|---|---|---|
| `performance` | convergencia y precisión | `accuracy_plateau`, `over_provisioned_rounds` |
| `network` | red, stragglers, Byzantine | `straggler`, `byzantine_suspected` |
| `resource` | CPU, RAM, térmica | `cpu_pressure`, `ram_pressure`, `thermal_throttle_risk` |
| `data` | calidad de datos y recall | `f1_recall_gap`, `low_recall`, `byzantine_suspected` |

El prompt de cada especialista (`prompts.py:83-111`) tiene la estructura
`Role / Task / Guardrails / Output / RAG / Examples`, y `specialist_messages()`
(`prompts.py:118-122`) lo monta con el `ContextPack` como payload.

### 5.2 Selección determinista

`select_specialists(ctx, max_agents)` (`strategies.py:242-261`):

1. Traduce los tipos de finding presentes a lentes.
2. Rellena con los cuatro defaults para no quedarse sin cobertura.
3. Deduplica y recorta a `max(2, min(5, max_agents))`.

### 5.3 Ejecución en paralelo

`_run_specialists()` (`strategies.py:325-360`):

```python
prompts = [specialist_messages(key, ctx) for key in keys]
timeout = max(1.0, min(cfg.agent_timeout_s, deadline))

async def _one(messages):
    return await backend.complete_json(
        messages, schema=AGENT_VERDICT_SCHEMA,
        model=cfg.specialist_model, timeout_s=timeout, ...)

replies = await asyncio.gather(*(_one(p) for p in prompts), return_exceptions=True)
```

Características:

- **Paralelo real** con `asyncio.gather`.
- **Aislamiento de fallos**: una excepción de un especialista se convierte en
  `LLMReply(None, 0, error=...)`; los demás siguen (`strategies.py:350-353`).
- **Un modelo para todos** (`cfg.specialist_model`, por defecto
  `gemini-3.5-flash-lite`) — el rol differentiate es el prompt, no el modelo.
- **Salida forzada a JSON** mediante `AGENT_VERDICT_SCHEMA`
  (`schemas.py:523-537`), que valida `decision`, `pattern`, `proposed_params`,
  `confidence`, `rationale` y `evidence`.

Cada especialista devuelve un `AgentVerdict`:

```json
{
  "decision": "change" | "hold",
  "pattern": "aggregation_algorithm",
  "proposed_params": {"algorithm": "krum"},
  "confidence": 0.82,
  "rationale": "3 de 5 clientes son stragglers...",
  "evidence": ["..."]
}
```

---

## 6. Estrategias de coordinación

`nebula/agentic/strategies.py`. Todas devuelven un `StrategyResult` con la
decisión, los veredictos individuales, el número de llamadas, tokens y el
`prompt_hash` para trazar.

### `fast_path` — `strategies.py:189-239`

Rutas deterministas sin LLM. Si el fast-path no produce nada y tampoco hay
findings ni sugerencias → `hold_decision` ("mantener configuración"). Si el
fast-path falla pero hay contexto → escala a `voting`
(`orchestrator.py:217-222`).

### `voting` — `strategies.py:363-396`

Todos los especialistas en paralelo → `_consensus()` determinista.
**No hay síntesis LLM**: el resultado es el consenso calculado, no un texto.

### `role` — `strategies.py:399-459`

1. Selecciona lentes y toma **un primario + un helper**:
   `primary = keys[0]`, `helper = keys[1:2]` (`strategies.py:406-407`).
   Es decir, **no se consultan los 4 especialistas** en esta ruta.
2. Si solo hay un veredicto → `_consensus` directamente.
3. Si hay dos → el **coordinator** (`cfg.coordinator_model`, por defecto
   `gemini-3.5-flash`) sintetiza con `CREW_DECISION_SCHEMA`
   (`strategies.py:435-443`).
4. Si el coordinator falla → vuelve a `_consensus` (`fallback="coordinator_failed"`).

### `debate` — `strategies.py:462-516`

Extiende `role` con un round extra:

1. Base = estrategia `role` (especialistas + coordinator).
2. Un **critic** revisa la propuesta (`critic_messages`, `strategies.py:473-480`).
3. Hasta `debate_max_turns - 1` rondas de **revisión** incorporate la crítica y
   el reporte de guardrails (`strategies.py:490-506`).

Total con `debate_max_turns=2`: 2 especialistas + 1 coordinator + 1 critic +
1 revisión = **5 llamadas LLM**.

### `carry_over` — `strategies.py:524-527`

Abstención explícita: mantiene la configuración anterior con `confidence=0.4`
y registra el motivo (`deadline`, `rate_limit`, `no_consensus`, `error:*`).

---

## 7. Consensus determinista (`_consensus`)

`strategies.py:268-322`. No usa LLM:

1. Agrupa los veredictos por clave `(pattern, params_canónicos)`.
2. Descarta `hold` y los patrones que no pasan `is_allowed()` (whitelist).
3. Pondera por `confidence` y ordena por `(peso, nº de soportes)`.
4. **Exige ≥50 % del peso total y ≥2 soportes** (`strategies.py:293-294`).
5. **Abstiene** si el margen con el segundo es `< 0.1` y no hay 2 soportes
   (`strategies.py:295-296`) — evita decisiones por rango.
6. Canonicaliza el algoritmo de agregación (`strategies.py:298-301`).
7. Agrega evidencia (máx. 8) y rationale concatenado.

---

## 8. Guardrails (la seguridad real)

`GuardrailEngine.validate()` (`nebula/agentic/guardrails.py:17-39`) ejecuta
**7 checks deterministas** sobre la decisión ya tomada:

| Check | Qué protege | Ubicación |
|---|---|---|
| `whitelist` | el patrón está en `PATTERNS` y está implementado | `:41` |
| `params` | los parámetros están dentro de los valores permitidos | `:49` |
| `evidence` | la propuesta tiene evidencia trazable en el `ContextPack` | `:71` |
| `cost` | no excede el presupuesto de rondas / simulación | `:81` |
| `min_clients` + ratio | no deja <2 clientes ni excluye más del 40 % | `:95` |
| `fairness` | no excluye el mismo nodo dos veces | `:126` |
| `rbac` | el rol del usuario puede confirmar la acción | `:147` |

Si falla cualquiera → **veto**: la decisión se sustituye por un
`hold_decision` con el motivo (`orchestrator.py:243-249`) y `blocked=True`, de
modo que **nunca se genera proposal**.

### Palancas proponibles

`PATTERNS` (`nebula/agentic/patterns.py:27-101`) define el universo de acciones:

| Patrón | `action_kind` | Disponible |
|---|---|---|
| `aggregation_algorithm` | `select_aggregator` | sí (`fedavg`, `krum`, `median`, `trimmedmean`) |
| `client_selection` | `pause_node` | sí |
| `training_policy` | `propose_architecture_change` | sí |
| `model` | `propose_architecture_change` | sí |
| `topology` | `propose_new_simulation` | sí (no *hot*) |
| `batch_size` | `propose_new_simulation` | sí (no *hot*) |
| `message_compression` | `propose_architecture_change` | **no** (`available=False`) |
| `heterogeneous_data_handler` | `propose_architecture_change` | **no** (GAN/JSD) |

Los patrones no implementados están marcados `available=False`
(`patterns.py:83-100`) y `is_allowed()` los rechaza
(`patterns.py:117-129`), por lo que **nunca pueden proponerse**.

---

## 9. De decisión a propuesta

`_to_proposal()` (`orchestrator.py:347-403`) traduce la `CrewDecision` a una
acción concreta:

1. Filtra los patrones accionables (`value != "hold"` y existentes en `PATTERNS`).
2. Elige el de **mayor confianza**.
3. Lo convierte según su `action_kind`:

| `action_kind` | Proposal generado |
|---|---|
| `select_aggregator` | `{"kind": "select_aggregator", "params": {"node", "algorithm"}}` |
| `pause_node` | `{"kind": "pause_node", "params": {"node"}}` |
| `propose_architecture_change` | `{"kind": "propose_architecture_change", "params": {"change", "cost", "trigger"}}` |
| `propose_new_simulation` | `{"kind": "propose_new_simulation", "params": {"parent", "changes", "cost", "explanation"}}` |

`_change_from_params()` (`orchestrator.py:326-345`) normaliza los cambios
estructurales a un shape canónico (`rounds`, `epochs`, `batch`, `model`,
`topology`, `aggregator`).

---

## 10. De propuesta a ejecución: human-in-the-loop

**El agente nunca ejecuta.** La ejecución vive en el backend SMAC:

```
propose  →  register_pending_actions()  →  token de confirmación (single-use, TTL)
         →  confirm (usuario con RBAC)   →  execute_action()  →  audit
```

- `register_pending_actions()` — `nebula/frontend/smac_api.py:441-469`.
- Token single-use con TTL `PENDING_ACTION_TTL_S`
  (`nebula/config/defaults.py:146`, `smac_chat.py:430-468`).
- RBAC en la confirmación — `smac_chat.py:531-563`.
- `execute_action()` — `nebula/frontend/smac_chat.py:2682+`.

### Endpoints

| Endpoint | Archivo |
|---|---|
| `POST /platform/smac/chat/` | `nebula/frontend/app.py:2847` |
| `POST /platform/smac/analyze` | `app.py:2992` |
| `POST /platform/smac/propose` | `app.py:3015` |
| `POST /platform/smac/chat/confirm` | `app.py:2879` |
| `POST /platform/api/smac/actions/execute` | `app.py:3047` |
| `GET /platform/api/smac/crew/trace` | `app.py:2968` |
| `GET /platform/api/smac/metrics` | `app.py:3100` |

### La puerta de entrada

`is_decision_intent()` (`nebula/agentic/prompts.py:229-239`) decide si la
petición del usuario es una **decisión operativa**. Si no lo es, el chat sigue
por el flujo single-agent (`smac_api.py:633-657`).

### Pre-cálculo en background

`adaptive_watch()` (`app.py:2176-2206`) lanza `_crew_watch_precompute`
(`app.py:2119-2144`) para escenarios con `multi_agent`, respetando el TTL de
caché y un intervalo mínimo (`app.py:2129-2134`). Así el razonamiento se solapa
con la ronda en curso y una petición manual posterior reutiliza la caché por
`state_hash`.

---

## 11. La capa nodo: `CrewReasoning`

`nebula/core/situationalawareness/awareness/cognitive/crew_reasoning_agent.py:96-274`

Es el componente de *situational awareness* real del nodo agregador. Comparte
el mismo contrato de decisión (`nebula.agentic`) que el controller.

| Aspecto | Detalle |
|---|---|
| Clase | `CrewReasoning(CognitiveAgent)` — `crew_reasoning_agent.py:96` |
| Wrapper | `CrewReasoningAgent(SAModuleAgent)` → owner `"CrewReasoning_MainAgent"` (`:277-289`) |
| Shims de carga | `awareness/crewreasoningagent/crewreasoningagent.py`, `awareness/geminireasoningagent/` |
| Loader del reasoner | `sareasoner.py:471-500`, `_load_component` `:502-512` |
| Registro en config | `nebula/controller/scenarios.py:969-1008` |
| Frecuencia | cada `invoke_every_n_rounds` rondas (5 por defecto) — `:223-235` |
| Snapshot | agregado anonimizado de `sanetwork`, `satraining`, `stragglerpredictor`, `aggregationselector`, `resourcebroker` — `:162-201` |
| Contexto | `build_node_context_pack` (`nebula/agentic/context.py:249-319`) |
| Mapeo a decisión | `_as_decision` — `crew_reasoning_agent.py:41-93` |
| Mapeo a comando | `SACommand.from_llm_decision` (`sacommand.py:274-316`) → `CognitiveCommand` (`:479-523`) |
| Publicación | `suggest_action` → `SuggestionBuffer.register_suggestion` (`suggestionbuffer.py:76-90`) |
| Tie-break (opt-in) | `resolve_tie` — `:249-271`, fail-open |
| Traza | `TraceStore` → `<log_dir>/<scenario>/crew_trace.jsonl` |

### Características del nodo

- **Nunca bloquea la ronda FL**: la invocación es periódica y advisors.
- **Vista local**: el nodo solo conoce su vecindario, por eso usa
  `min_clients=1`; la fairness global la valida el controller
  (`crew_reasoning_agent.py:121-124`).
- **Degradación segura**: sin API key el agente se autodesactiva
  (`crew_reasoning_agent.py:134-135, 137-139`).
- **Privacidad**: las direcciones se anonimizan con `anonymize_addr` antes de
  entrar en el contexto o en la traza.

---

## 12. Lo que no está cableado

Existe una capa CrewAI "de libro" que **no participa en producción**:

| Módulo | Estado | Evidencia |
|---|---|---|
| `nebula/agentic/tasks.py` (4 builders de `Task`) | **sin callers** | solo se referencia a sí mismo (`tasks.py:38,58,71,91`, `__all__:104-108`) |
| `build_specialist_agents` / `build_coordinator_agent` | **sin callers** | `agents.py:70,103` — solo entre sí y `__all__` |
| `safety_messages` + `_SAFETY_PROMPT` + `SAFETY_VERDICT_SCHEMA` | **nunca invocados** | `prompts.py:125`, `schemas.py:539`; el safety real es determinista (§8) |
| `CrewReasoning.resolve_tie` | **inaccesible** | `sareasoner.py:454-456`: `_get_cognitive_component()` solo devuelve `geminireasoningagent` / `groqreasoningagent` |
| `CrewReasoning` en static arbitration | **peso 0** | `staticarbitrationpolicy.py:33-42` no incluye `"CrewReasoning"` |
| `use_crewai` en el nodo | **ignorado** | `crew_reasoning_agent.py:125` lo guarda, pero `_get_orchestrator` (`:145-156`) no pasa backend → siempre `GeminiBackend` |
| `cfg.require_human_review` | **parseado, nunca consumido** | `config.py:61,127` |
| `cfg.trigger` (controller) | **ignorado** | `config.py:58,124`; `decide(trigger=…)` no lo usa (`orchestrator.py:179`) |

### Deuda técnica conocida

| # | Hallazgo | Ubicación |
|---|---|---|
| B1 | Se compara una **duración** (`agent_timeout_s`) con un **timestamp absoluto** (`deadline` monotónico) en el timeout por llamada → el clamp no ocurre; el corte efectivo lo hace el `wait_for` externo | `strategies.py:334,434,477,497` vs `orchestrator.py:317` |
| B2 | Contabilidad RPM subestimada en `debate`: se reservan 4 llamadas pero se ejecutan 5 | `orchestrator.py:305` vs `strategies.py:408,435,473,493` |
| B3 | Pérdida de valores en el mapeo node-side: `_as_decision` lee `change["value"]`, pero `_change_from_params` produce `{"kind":"rounds","total_rounds":7}` / `{"kind":"model","to_model":…}` → `parameters` queda con `None` | `crew_reasoning_agent.py:66,72-76` vs `orchestrator.py:327-345` |
| B4 | `CognitiveCommand.execute()` es **no-op** sin `action_function`, y `from_llm_decision` nunca lo adjunta → las sugerencias del crew en el nodo no mutan el entrenamiento | `sacommand.py:340,509-517` |
| B5 | `_get_cognitive_component()` no contempla `crewreasoningagent` → el `resolve_tie` del crew es código muerto | `sareasoner.py:454-456` |
| B6 | `CrewReasoning` sin peso en la static arbitration | `staticarbitrationpolicy.py:33-42` |
| B7 | `cfg.require_human_review`, `cfg.trigger` y `use_crewai` (nodo) sin efecto | `config.py:58,61,124,127` |
| B8 | `tasks.py`, `build_specialist_agents`, `build_coordinator_agent` y `safety_messages` son dead code | ver arriba |
| B9 | En `voting` no hay síntesis LLM: el coordinator no interviene y el resultado es solo consenso determinista | `strategies.py:374` vs `:435-446` |

---

## 13. El backend LLM

### `GeminiBackend` — `nebula/agentic/llm.py:86-171`

Backend por defecto. **REST directo** a
`https://generativelanguage.googleapis.com/v1beta` con `httpx` asíncrono.

- `responseMimeType: application/json` + `responseJsonSchema` → salida forzada
  a JSON (`llm.py:61-83`).
- `thinkingConfig.thinkingLevel` configurable (`llm.py:80-82`).
- **1 intento + 1 reintento**, solo ante `429`/`5xx`/timeout de transporte, y
  solo si queda ≥1,5 s de presupuesto (`llm.py:120-171`).
- Se implementó aparte de `gemini_json_completion`
  (`nebula/core/smac_gemini.py:1-31`) porque el backoff de 3 s + 12 s de este
  último no cabía en el budget de 8 s.

### `CrewAIBackend` — `nebula/agentic/agents.py:122-186`

Backend opcional, activado con `crew_use_crewai` / `SMAC_CREW_USE_CREWAI`
(`orchestrator.py:418-424`):

- Crea **un `Agent` + un `Task` + un `Crew` por llamada** (`agents.py:157-174`).
- `Process.sequential`, `max_iter=1`, `allow_delegation=False`.
- `kickoff` en un thread con `wait_for` (`agents.py:176`).
- Requiere el grupo opcional `crewai>=0.100,<0.130` (`pyproject.toml:87-90`).

> `allow_delegation=False` implica que **CrewAI no delega**: no hay
> "spawn" de sub-agentes por parte de CrewAI. La jerarquía de sub-agentes es
> la de NEBULA (orquestrador → especialistas), no la del framework.

---

## 14. Configuración

Prioridad: **`scenario.json :: adaptive_agent` > variables de entorno >
defaults** (`nebula/agentic/config.py:1-5, 91-128`). La feature está **OFF por
defecto**.

### Bloque `adaptive_agent` del escenario

```json
{
  "adaptive_agent": {
    "multi_agent": true,
    "crew_strategy": "auto",
    "crew_specialist_model": "gemini-3.5-flash-lite",
    "crew_coordinator_model": "gemini-3.5-flash",
    "crew_max_agents": 4,
    "crew_debate_enabled": false,
    "crew_timeout_s": 8.0,
    "crew_cache_ttl_s": 45.0
  }
}
```

### Variables de entorno

| Variable | Default | Efecto |
|---|---|---|
| `SMAC_MULTI_AGENT` | `0` | Activa el crew del controller |
| `SMAC_CREW_STRATEGY` | `auto` | `auto\|fast_path\|voting\|role\|debate\|carry_over` |
| `SMAC_CREW_SPECIALIST_MODEL` | `gemini-3.5-flash-lite` | Modelo de los especialistas |
| `SMAC_CREW_COORDINATOR_MODEL` | `gemini-3.5-flash` | Modelo del coordinator / critic |
| `SMAC_CREW_AGENT_TIMEOUT_S` | `6.0` | Timeout por llamada |
| `SMAC_CREW_TOTAL_TIMEOUT_S` | `8.0` | Deadline duro por decisión |
| `SMAC_CREW_CACHE_TTL_S` | `45.0` | TTL de la caché por `state_hash` |
| `SMAC_CREW_MAX_AGENTS` | `4` (1–5) | Especialistas máximos |
| `SMAC_CREW_DEBATE_ENABLED` | `0` | Permite `debate` en `auto` |
| `SMAC_CREW_DEBATE_MAX_TURNS` | `2` (1–3) | Turnos de debate |
| `SMAC_CREW_MAX_RPM` | `30` | Ventana global de llamadas LLM por minuto |
| `SMAC_CREW_MIN_CLIENTS` | `2` | Clientes mínimos (controller) |
| `SMAC_CREW_MAX_EXCLUSION_RATIO` | `0.4` | Fracción máxima excluible |
| `SMAC_CREW_USE_CREWAI` | `0` | Usa el backend CrewAI |
| `SMAC_CREW_NODE_ENABLED` | `0` | Activa `CrewReasoning` en el nodo |

Defaults centralizados en `nebula/config/defaults.py:114-146`; documentados en
`.env.example:79-101`.

### UI

Switches en `nebula/frontend/templates/deployment.html:563-594` →
`static/js/deployment/adaptive-agent.js` → payload `adaptive_agent` en
`scenario.json` (`nebula/controller/scenarios.py:739-744`).

### Config del nodo

`nebula/controller/scenarios.py:900-1018` genera `participant.json` con
`sar_components` (`:911-919`), donde `crew_reasoning_agent` =
`SMAC_CREW_NODE_ENABLED` (OFF por defecto) y `gemini_reasoning_agent` está
siempre activo.

---

## 15. Observabilidad

- **Traza**: `crew_trace.jsonl` en `<log_dir>/<scenario>/`
  (`nebula/agentic/trace.py:15-50`), append thread-safe, con lectura con
  fallback a disco.
- **Métricas**: bloque `crew` en `GET /platform/api/smac/metrics`
  (`app.py:3100`, `smac_chat.py:672-687`): decisiones, aciertos de caché,
  fallbacks, vetos, rate-limit, llamadas LLM, tokens y p50/p95 de latencia.
- **Eventos de auditoría**: `crew_proposed` (`smac_api.py:453-466`),
  `ask_answered_crew` (`:673-677`), `analyze_crew` (`:769-772`),
  `crew_watch` (`app.py:2138-2140`).
- **UI**: rationale por agente renderizado en
  `nebula/frontend/static/js/nb-chat-float.js:533-549`.

---

## 16. Verificación

```bash
# Config efectiva y pipeline offline
python scripts/crewai_spike.py --scenario <name> --offline

# Latencia por estrategia (determinista, sin LLM)
python scripts/benchmark_crew.py --iterations 50
python scripts/benchmark_smac.py --iterations 200

# Smoke test real (requiere GEMINI_API_KEY)
python scripts/crewai_spike.py --scenario <name> --live

# Trazas y métricas
curl -s 'http://localhost:8000/platform/api/smac/crew/trace?scenario=<name>&limit=5' \
  -H 'Cookie: session=...' | jq '.traces[0]'
curl -s 'http://localhost:8000/platform/api/smac/metrics' \
  -H 'Cookie: session=...' | jq '.crew'
```

Tests relacionados:

```bash
pytest tests/test_agentic_contracts.py tests/test_agentic_orchestrator.py \
       tests/test_agentic_integration.py tests/test_agentic_agents.py \
       tests/test_crew_reasoning_agent.py
```

---

## 17. Conclusión

Lo implementado es una **orquestación determinista de llamadas LLM
estructuradas**:

- **El agente principal** (`CrewOrchestrator`) es un pipeline con caché,
  deadline duro, cuota RPM, estrategias plugables, guardrails y traza.
- **Los sub-agentes** (especialistas) son roles de prompt ejecutados como
  llamadas concurrentes y aisladas entre sí, no agentes persistentes.
- **La coordinación** se hace con un consensus determinista ponderado por
  confianza, complementado opcionalmente por un coordinator y un critic.
- **La seguridad** es enteramente determinista: whitelist de palancas, 7
  guardrails, RBAC, token de confirmación single-use y auditoría.
- **El nodo** replica el mismo contrato de decisión de forma advisor y
  periódica, sin bloquear la ronda de FL.

El sistema es seguro por diseño (propone, no ejecuta), pero arrastra la deuda
técnica de [§12](#12-lo-que-no-está-cableado) y varias desviaciones
documentación ↔ código que conviene cerrar antes de activar `multi_agent` en
producción.
