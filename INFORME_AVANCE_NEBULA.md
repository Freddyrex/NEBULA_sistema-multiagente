# Informe de avance — AFAS sobre NEBULA

**Proyecto:** Sistema Multi-Agente para la Selección y Conmutación Dinámica de Arquitecturas de Aprendizaje Federado en Entornos Heterogéneos (AFAS sobre NEBULA)
**Autores de la propuesta:** Alessa Melo y Freddy Valenzuela
**Repositorio:** `Freddyrex/NEBULA_sistema-multiagente`
**Fecha del informe:** 11 de noviembre de 2026
**Fuentes:** `Proporsal Proyecto_Applicaciones_Web.pdf`, `propuesta/propuesta-smac-nebula.pdf`, código en `nebula/`, `app/`, `tests/`, `CHANGELOG.md`, `ROADMAP_AGENTE_ADAPTATIVO.md` y `DOCUMENTACION_AGENTE_SPRINTS_TECNOLOGIAS.md`.

> **Nota de alcance.** La propuesta usa el nombre **AFAS** para el sistema multi-agente. En el código, esa idea se implementa como **SMAC** (*Situational Awareness + Cognitive Multi-Agent System*). Este informe usa ambos nombres: AFAS para el objetivo de tesis y SMAC para lo que existe en el repositorio.

---

## 1. Resumen ejecutivo

La propuesta pedía convertir una federación de aprendizaje federado (FL) estática en un sistema capaz de **observar su estado, decidir si conviene cambiar de arquitectura y ejecutar el cambio con costo, estabilidad y preservación del aprendizaje**. El repositorio contiene una implementación avanzada de la capa de decisión y de la ejecución segura, pero **no completa todavía la conmutación de topología en caliente entre CenFL, SDFL y DFL**.

**Lo que sí está construido y verificado:**

- Pipeline determinista de métricas → hallazgos → sugerencias → costo → confirmación humana → ejecución → auditoría → verificación a +K rondas.
- Agentes SMAC de nodo (`StragglerPredictor`, `AggregationSelector`, `ResourceBroker`, razonamiento Gemini) y arbitraje con políticas.
- Cambio de agregador en caliente (`FedAvg`, `Krum`, `Median`, `TrimmedMean`) y ajuste de rondas/epochs/modelo con confirmación.
- Modelo de costo de 5 rubros, guardas de backend, RBAC, token de un solo uso y auditoría JSONL.
- Checkpoints, linaje padre→hijo y reanudación total/parcial.
- Capa multiagente CrewAI opcional, apagada por defecto.
- Plataforma web con FastAPI, JWT/Argon2, OAuth, SSE, panel SMAC, Docker, CI y despliegue en Render.

**Lo que falta o quedó parcial:**

- La **conmutación real de arquitectura CenFL/SDFL/DFL en tiempo de ejecución**. Los cambios estructurales se resuelven creando una **nueva simulación precargada**, no cambiando la topología de la simulación viva.
- La **evaluación comparativa** contra CenFL/SDFL/DFL estáticos, heurísticas y un controlador único, con ≥5 semillas y testbed físico.
- La **Fase 7 del copiloto** (E2E automatizado del flujo completo).
- Restaurar el estado del optimizador en `resume_from`.
- Cablear o eliminar la capa CrewAI que quedó como código muerto.
- Ampliar el CI: hoy solo valida `nebula/healthcheck` y dos archivos de test, no la suite completa.

**Verificación realizada en esta sesión:** `325 passed` en 56,22 s con `.venv/bin/python -m pytest -q` (33 archivos de test).

**Avance global estimado:** **60–65 %** respecto del objetivo general de la propuesta. La infraestructura de decisión y seguridad está muy avanzada; la parte experimental y la conmutación viva de topología son las brechas principales. Es una estimación cualitativa, no una métrica oficial.

---

## 2. Punto de partida: qué pedía la propuesta

### 2.1 Objetivo general

> Diseñar y evaluar un sistema multiagente capaz de seleccionar y cambiar dinámicamente entre arquitecturas de aprendizaje federado **centralizada, semidescentralizada y descentralizada**, utilizando información sobre el aprendizaje, la comunicación y los recursos disponibles, e incorporando explícitamente el **costo y la estabilidad de las transiciones**.

### 2.2 Objetivos específicos

| # | Objetivo específico de la propuesta | Qué implica |
|---|---|---|
| OE1 | Caracterizar mediante experimentación los *trade-offs* de CenFL, SDFL y DFL bajo heterogeneidad de datos, cómputo, comunicación y disponibilidad | Benchmark reproducible con métricas de accuracy/F1, tiempo, bytes, energía y resiliencia |
| OE2 | Definir un modelo de estado y una función multiobjetivo que estime la conveniencia de cada arquitectura y su costo de transición | Estado `s_t`, acciones `KEEP/CenFL/SDFL/DFL`, costo `C_sw`, utilidad multiobjetivo |
| OE3 | Diseñar un SMA con agentes especializados y un mecanismo de coordinación para seleccionar el modo de federación en tiempo de ejecución | Agentes de rendimiento, red, recursos, resiliencia y datos + coordinador |
| OE4 | Implementar un protocolo de cambio arquitectónico que preserve el estado del aprendizaje y limite oscilaciones mediante factibilidad, histéresis y *dwell time* | Checkpoint común `w_t`, transición estable, histéresis `δ`, *dwell* `H` |
| OE5 | Comparar el enfoque contra arquitecturas estáticas, heurísticas y un controlador adaptativo único, en escenarios reproducibles y al menos parcialmente en dispositivos edge | Baselines, ≥5 semillas, pruebas pareadas/no paramétricas, testbed físico |

### 2.3 Alcance técnico esperado sobre NEBULA

La propuesta define tres frentes de modificación:

| Módulo | Qué debía hacer |
|---|---|
| **Frontend** | Visualizar cambios de topología en tiempo real, métricas de telemetría y decisiones de la capa inteligente |
| **Controller** | Integrar el agente supervisor, ejecutar las transiciones de topología y coordinar la inferencia del LLM |
| **Core** | Desplegar agentes de monitoreo en los nodos, recopilar métricas del sistema operativo y medir tiempos de entrenamiento y comunicación |

### 2.4 Metodología y roadmap del PDF

La propuesta detalla una metodología **experimental cuantitativa con prototipado iterativo ágil por sprints**. Cada sprint debía entregar código detrás de banderas apagadas por defecto, pruebas y entrada de changelog. La hoja de ruta original era:

| Fase | Semanas | Hito verificable |
|---|---|---|
| Revisión y reproducción | 1–4 | CenFL/SDFL/DFL + métricas base |
| Benchmark estático | 5–8 | Mapa de *trade-offs*; dataset de calibración |
| Selector base | 9–12 | Agentes + utilidad + factibilidad `F_t` |
| Reconfiguración | 13–15 | *Architecture Manager* + checkpoint `w_t` + `C_sw` |
| Estabilidad | 16–17 | Histéresis `δ`, *dwell* `H`, disparador |
| Evaluación completa | 18–20 | Baselines, ≥5 semillas, estadística |
| Testbed físico | 21–22 | Validación parcial en Raspberry Pi |
| Escritura | 23–24 | Paper y tesis |

También define tres niveles de decisión:

- **Nivel A:** reglas + utilidad multiobjetivo (mínimo viable).
- **Nivel B:** sustitutos por arquitectura (recomendado).
- **Nivel C:** MDP/DQN-PPO-SAC o MARL como extensión y baseline.

---

## 3. Plan de desarrollo ejecutado

### 3.1 Estrategia real

El plan del repositorio no reemplazó la propuesta: la aterrizó en incrementos verificables. Se trabajó con estas reglas:

1. **El LLM nunca ejecuta nada directo.** Flujo fijo: proponer → validar contra whitelist → confirmación humana con token de un solo uso → ejecutar → auditar.
2. **Sin LLM todo debe funcionar.** Si Gemini falla o no hay clave, se usa una plantilla determinista (`degraded: true`).
3. **Todo cambio es aditivo y detrás de banderas apagadas por defecto.**
4. **Config declarada vs. estado en runtime** siempre separados.
5. **Nada inventado:** sin dato → `unavailable`; estimado → `estimated`.
6. Cada sprint termina con tests, `CHANGELOG.md` y revisión humana.

### 3.2 Roadmap adaptativo (Sprints 1–8)

| Sprint | Objetivo | Estado | Evidencia principal |
|---|---|---|---|
| **S1 — Métricas completas** | Accuracy, F1 macro, recall, precision, RAM, CPU y temperatura por nodo/ronda | Implementado | `tags.yaml` v1.1, `providers.py`, `digest.py`, `tests/test_metrics_sprint1.py` |
| **S2 — Intérprete de ejecución** | Convertir números en hallazgos tipados con evidencia, sin LLM | Implementado | `exec_interpreter.py:945`, `interpreter_thresholds.yaml`, `tests/test_exec_interpreter_sprint2.py` |
| **S3 — Cambio de agregador** | Sugerir y ejecutar cambio de agregador con métricas | Implementado | `suggest_aggregator()`, `operatorbus.py`, `tests/test_aggregator_policy_sprint3.py` |
| **S4 — Costo de arquitectura** | Ningún cambio sin costo de 5 rubros | Implementado | `cost_model.py:346`, `tests/test_cost_model_sprint4.py` |
| **S5 — Rondas y modelo dinámicos** | Ajustar rondas, epochs y modelo según el avance | Implementado | `adjust_rounds`, `adjust_epochs`, `swap_model`, `tests/test_architecture_sprint5.py` |
| **S6 — Continuidad entre ejecuciones** | Checkpoints, reanudar, linaje padre→hijo | Parcial | `checkpoint.py:66`, `checkpoint.py:252`, `tests/test_continuity_sprint6.py` |
| **S7 — Integración y evaluación** | Flujo completo, verificación, RBAC, informe final | Parcial | `tests/test_integration_sprint7.py` |
| **S8 — Memoria de conversación** | El hilo del operador continúa entre simulaciones | Implementado | `conversation.py`, `smac_chat.py`, `tests/test_chat_conversation_memory.py` |

### 3.3 Copiloto SMAC (Fases 1–7)

| Fase | Objetivo | Estado | Evidencia |
|---|---|---|---|
| **F1 — Activar desde la UI** | Interruptor del agente en la pantalla de creación | Implementado | `adaptive-agent.js`, `deployment.html`, `tests/test_adaptive_flags_ui.py` |
| **F2 — Hallazgo → sugerencia y pausa sin panel** | Un nodo deficiente genera sugerencia y pausa aunque el panel esté cerrado | Implementado | `suggest_from_findings()`, `adaptive_watch()`, `tests/test_suggest_from_findings_fase2.py` |
| **F3 — Agregador en caliente, un clic** | Tarjeta única Aceptar/Rechazar y cambio en vivo | Implementado | `nb-chat-float.js`, `smac-chat.js`, `tests/test_aggregator_hot_swap_fase3.py` |
| **F4 — Cambio estructural → nueva simulación** | Aceptar crea borrador `?draft=<id>`; la original queda pausada | Implementado | `build_draft_scenario()`, `save_draft`, `tests/test_new_simulation_draft.py` |
| **F5 — Pantalla de creación precargada** | El formulario llega lleno desde el borrador | Implementado | `draft-loader.js`, `main.js`, `tests/test_new_simulation_screen_fase5.py` |
| **F6 — UX de permisos tipo Copilot** | Tarjeta con diff antes→después, costo, estados y modo de permisos | Implementado | `nb-chat-float.js`, CSS e i18n |
| **F7 — Integración, seguridad y cierre** | E2E automatizado del flujo copiloto, RBAC, informe y docs | **Pendiente** | No existe `tests/test_e2e_copilot_flow.py` |

### 3.4 Otras líneas ejecutadas

| Línea | Resultado | Evidencia |
|---|---|---|
| API REST Workshop 5 (auth, usuarios, experimentos) | Implementado | `nebula/controller/api/**`, `tests/test_api_workshop5.py` |
| JWT, Argon2id, OAuth Google, RBAC | Implementado | `controller/api/security/`, `tests/test_controller_security.py` |
| CI con Ruff, mypy y pytest | Implementado (alcance limitado) | `.github/workflows/ci.yml` |
| Docker y despliegue en Render | Implementado | `Dockerfile`, `render.yaml`, `tests/test_render_deployment.py` |
| Health-check API | Implementado | `nebula/healthcheck/app.py:16` |
| Failover de agregador | Implementado | `nebula/core/aggregatorfailover.py:26`, `tests/test_afas_network_failover.py` |
| Capa multiagente CrewAI | Implementada pero no cableada en producción | `nebula/agentic/`, `docs/agentic-architecture.md:484` |

---

## 4. Avance frente a los objetivos

### 4.1 Matriz de cumplimiento

| Objetivo | Estado | Qué se logró | Qué falta | Evidencia |
|---|---|---|---|---|
| **Objetivo general:** seleccionar y conmutar dinámicamente entre CenFL/SDFL/DFL con costo y estabilidad | **Parcial (60 %)** | Decisión, costo, confirmación, auditoría, hot-swap de agregador, ajuste de rondas/epochs/modelo, borradores para cambios estructurales | Conmutación de topología viva; evaluación comparativa; *dwell time* formal | `smac_chat.py`, `smac_api.py`, `cost_model.py`, `exec_interpreter.py` |
| **OE1 — Caracterizar trade-offs** | **Parcial bajo (30 %)** | NEBULA soporta CenFL/SDFL/DFL; métricas completas por nodo/ronda; datasets y topologías | No hay benchmark comparativo con ≥5 semillas ni mapa de trade-offs en el repo | `nebula/core/aggregation/`, `nebula/frontend/metrics/`; `analysis/` sin resultados |
| **OE2 — Modelo de estado y función multiobjetivo + costo de transición** | **Logrado parcial (70 %)** | `estimate_cost()` con 5 rubros, `decide()`, `can_resume()`, etiquetas `measured/projected/estimated/unavailable` | No hay MDP/RL formal ni función de utilidad multiagente con pesos de confianza aprendidos | `cost_model.py:346`, `cost_model.py:560`, `cost_model.py:57` |
| **OE3 — SMA con agentes especializados y coordinación** | **Logrado (85 %)** | Agentes SA, arbitraje SAP/priority tiebreak, SMAC-Chat, CrewAI opcional, consensus determinista | Cablear CrewAI en nodo/arbitraje; activar `use_crewai`; quitar código muerto | `situationalawareness/awareness/`, `agentic/orchestrator.py:98` |
| **OE4 — Protocolo de cambio que preserve estado y limite oscilaciones** | **Parcial (55 %)** | Checkpoints con hash, reanudación full/partial, linaje, histéresis y cooldown, auto-pausa, no reanudar en silencio | Restaurar optimizador; *dwell time* explícito; conmutación viva de topología | `checkpoint.py`, `exec_interpreter.py`, `smac_api.py` |
| **OE5 — Comparación contra baselines y testbed edge** | **Pendiente (20 %)** | Suite de 325 tests, E2E sintético de la cadena, CI y despliegue | Benchmark con baselines, ≥5 semillas, estadística, Raspberry Pi | `tests/`, `evidencia/`; no hay resultados experimentales |

### 4.2 Mapeo al roadmap de 24 semanas del PDF

| Fase del PDF | Estado real | Comentario |
|---|---|---|
| Revisión y reproducción (1–4) | **Cumplida** | NEBULA se ejecuta, tiene métricas y escenarios reproducibles |
| Benchmark estático (5–8) | **Parcial / no cerrada** | La plataforma permite comparar modos, pero no hay campaña experimental documentada |
| Selector base (9–12) | **Cumplida** | SMAC implementa reglas, utilidad, factibilidad y costo |
| Reconfiguración (13–15) | **Parcial** | Checkpoint y costo existen; el *Architecture Manager* vivo no cambia topología en caliente |
| Estabilidad (16–17) | **Parcial** | Cooldown e histéresis; falta *dwell time* formal y validación estadística de oscilaciones |
| Evaluación completa (18–20) | **Pendiente** | No hay baselines, semillas ni pruebas pareadas |
| Testbed físico (21–22) | **Pendiente** | No hay validación en Raspberry Pi |
| Escritura (23–24) | **En curso** | Este informe es un insumo; falta paper/tesis |

### 4.3 Lectura honesta del avance

El proyecto **no está en el nivel C** (MDP/RL aprendido) ni ha cerrado la evaluación. Está en un **nivel A sólido con elementos del nivel B**:

- Nivel A: reglas deterministas + utilidad + costo + humano en el bucle. **Cumplido.**
- Nivel B: sustitutos por arquitectura y decisión multiobjetivo. **Parcial:** hay costo y agentes, pero no un *Architecture Manager* que reconfigura la federación viva.
- Nivel C: MDP/RL. **No iniciado** como política aprendida; el MDP aparece como marco conceptual en la propuesta.

---

## 5. Métodos y arquitectura de funcionamiento

### 5.1 NEBULA: aprendizaje federado

NEBULA es la plataforma base de FL descentralizado. Permite:

- Entrenamiento federado con PyTorch y PyTorch Lightning.
- Topologías centralizada (CFL), semidescentralizada (SDFL) y descentralizada (DFL).
- Agregadores `FedAvg`, `Krum`, `Median` y `TrimmedMean`.
- Particiones de datos y datasets como MNIST, FashionMNIST, CIFAR-10/100, Adult, Breast Cancer, CovType, KDDCup99 y Sentiment140.
- Nodos en contenedores Docker, con comunicación P2P, descubrimiento y reputación.
- Métricas en TensorBoard y un `MetricsService` que las convierte en un *digest*.

La idea de AFAS es usar esa plataforma como sustrato y añadirle una capa de decisión.

### 5.2 SMAC: dos niveles de agencia

| Nivel | Dónde vive | Qué hace | Quién decide |
|---|---|---|---|
| **Agente de nodo (SA/SMAC)** | `nebula/core/situationalawareness/` | Analiza estado local (ronda, vecinos, recursos, latencias) y emite `SACommand` | Reglas deterministas + arbitraje; Gemini solo desempata y explica |
| **Agente de plataforma (SMAC-Chat/adaptativo)** | `nebula/frontend/` | Lee el escenario completo, detecta hallazgos, sugiere cambios y los ejecuta con permiso humano | Intérprete determinista + costo + confirmación humana; Gemini solo narra |

### 5.3 Pipeline de decisión

```
1. FUENTES: scenario.json · scenarios.db · nodes.db · Docker · TensorBoard
              smac_decisions.jsonl · smac_audit.jsonl
2. MÉTRICAS: MetricsService → digest (first/final/delta/best/converged_at)
3. INTÉRPRETE: analyze_digest() → Finding[] con evidencia
4. POLÍTICAS: suggest_aggregator() · suggest_architecture() · suggest_from_findings()
5. COSTO: estimate_cost() → 5 rubros; decide() → "conviene" / "no conviene"
6. LLM (Gemini): solo explica y propone; JSON validado
7. SEGURIDAD: /propose (whitelist + guard) → /chat/confirm (token 1 uso, TTL)
              → OperatorBus / Docker / Controller API → auditoría
8. VERIFICACIÓN: auto-pausa · verificación a +K rondas · informe final
```

### 5.4 Agentes y arbitraje

| Agente | Entrada | Salida |
|---|---|---|
| `SANetwork` | Vecinos, topología objetivo | Reestructurar conexiones |
| `SATraining` | Métricas de ronda, vecinos | Ajustar epochs/política local |
| `StragglerPredictor` | Historial de latencias (ventana 20, mín. 3) | `EXCLUDE_NODE` antes del fallo |
| `AggregationSelector` | `n_updates`, `n_missing`, `n_blacklisted`, dispersión | `SELECT_AGGREGATOR` |
| `ResourceBroker` | CPU/RAM/GPU por ronda | `PAUSE_LOCAL_TRAINING` o `REDUCE_BATCH_SIZE` |
| `GeminiReasoningAgent` | Snapshot anonimizado + sugerencias deterministas | Explicación + sugerencia de alto nivel |
| `NegotiationManager` | `NegotiationMessage` protobuf | `PROPOSE/ACCEPT/REJECT/COUNTER_PROPOSAL` (opt-in) |

**Arbitraje:** `SAP` (Static Arbitration Policy) por defecto; `PriorityLLMTiebreakPolicy` solo desempata ambigüedades. Prioridades `CRITICAL=20`, `HIGH=10`, `MEDIUM=5`, `LOW=3`, `MAINTENANCE=1`. Todas las decisiones se registran en `smac_decisions.jsonl`.

### 5.5 Intérprete determinista y umbrales

`analyze_digest()` (`nebula/frontend/exec_interpreter.py:945`) convierte el digest en hallazgos tipados:

- `accuracy_plateau`
- `f1_recall_gap`
- `low_recall`
- `ram_pressure` / `cpu_pressure`
- `thermal_throttle_risk`
- `straggler`
- `byzantine_suspected`
- `over_provisioned_rounds`

Los umbrales viven en `nebula/frontend/interpreter_thresholds.yaml`, no hardcodeados. Regla de honestidad: si no hay datos suficientes, la regla no dispara; lo estimado se etiqueta `estimated`; lo ausente es `unavailable`.

### 5.6 Modelo de costo

`estimate_cost()` (`nebula/frontend/cost_model.py:346`) evalúa 5 rubros:

| Rubro | Qué calcula |
|---|---|
| `compute` | Tiempo extra por ronda/total |
| `resources` | RAM/CPU/temperatura proyectadas frente a límites |
| `network` | MB por ronda (tamaño del modelo × vecinos) |
| `transition` | Rondas perdidas / reentrenamiento según `can_resume()` |
| `benefit` | Ganancia esperada de accuracy/F1 como rango `{low, mid, high}` |

Cada cifra lleva su base: `measured`, `projected`, `hypothesis`, `estimated` o `unavailable`. `decide()` (`cost_model.py:560`) es una puerta multicriterio: solo sugiere si los recursos quedan bajo límites, la transición es asumible y la ganancia esperada supera `min_gain` con historial suficiente. Si no, responde explícitamente **"no conviene"**.

### 5.7 LLM como asesor, no como ejecutor

- **Chat de plataforma:** `nebula/frontend/smac_chat.py` + `nebula/core/smac_gemini.py`.
- **Agente cognitivo del nodo:** `GeminiReasoningAgent`.
- **Contrato de salida:** JSON validado (`reply`, `actions[]`, `sources[]`), acciones contra allowlist.
- **Prompt:** explicar solo hallazgos ya calculados; prohibido inventar métricas o proponer cambios fuera de la whitelist.
- **Degradación segura:** sin clave, 401, timeout o 413 → plantilla determinista (`degraded: true`).
- **Migración:** el código actual usa **Gemini**; los documentos viejos que dicen Groq están desactualizados.

### 5.8 Seguridad y *human-in-the-loop*

| Control | Implementación |
|---|---|
| Whitelist | Solo campos permitidos (`rounds`, `epochs`, `batch_size`, agregador, modelo compatible, federación, topología, etc.) |
| Guard backend | Recalcula el costo con datos medidos; si excede recursos → `400` aunque el LLM lo declare correcto |
| Token de un solo uso | `/platform/smac/propose` → `/platform/smac/chat/confirm`, TTL 600 s |
| RBAC | `admin` todo; `operator` todo menos `stop_scenario`; `viewer` solo lectura |
| Anti open-redirect | Allowlist exacta + patrón estricto `?draft=[0-9a-f]{12}` |
| Auditoría | `smac_audit.jsonl` con propuesta, decisión, ejecución, costo proyectado, baseline y resultado |
| Secretos | Claves por entorno/fichero, nunca en `scenario.json`, prompts ni logs |

### 5.9 Continuidad y checkpoints

`nebula/core/checkpoint.py` guarda por nodo y ronda:

- `weights.pt`
- `optim.pt` opcional
- `meta.json` con `sha256`, formas, configuración y métricas

`validate()` verifica integridad antes de cargar. `apply_resume()` hace *warm start* estricto (mismo modelo) o parcial (`strict=False`) y falla con `ValueError` si no puede. El linaje padre→hijo se refleja en métricas y panel. **Límite honesto:** el optimizador se guarda, pero al reanudar se crea uno fresco; restaurar su estado pre-fit quedó pendiente.

### 5.10 AFAS: failover y capa multiagente

- `AggregatorFailoverManager` (`nebula/core/aggregatorfailover.py:26`) gestiona el failover del agregador y la continuidad ante caída del nodo agregador. Cubierto por `tests/test_afas_network_failover.py` (15 tests).
- `CrewOrchestrator` (`nebula/agentic/orchestrator.py:98`) implementa una orquestación determinista de llamadas LLM estructuradas: caché por `state_hash`, deadline duro de 8 s, cuota RPM, estrategias `fast_path`, `voting`, `role`, `debate` y `carry_over`, *guardrails* y traza `crew_trace.jsonl`.
- Los sub-agentes son roles de prompt ejecutados en paralelo, no agentes persistentes. La coordinación usa un *consensus* determinista ponderado por confianza.

### 5.11 Plataforma y despliegue

| Componente | Tecnología |
|---|---|
| Backend | FastAPI 0.114, Starlette, Uvicorn/Gunicorn, Pydantic, Jinja2 |
| Persistencia | SQLite (`scenarios.db`, `nodes.db`, `notes.db`, `api.db`), SQLAlchemy 2, HDF5, TensorBoard |
| Frontend | Jinja2 + JavaScript ES Modules, Bootstrap 5, D3.js v7, Leaflet, i18n ES/EN |
| Tiempo real | SSE (`/platform/api/smac/events`), polling del panel |
| Contenedores | Docker SDK 7.1, Docker Compose, CUDA 12.4.1 |
| Seguridad | JWT, Argon2id, OAuth Google, TLS por participante, RBAC |
| Observabilidad | TensorBoard, psutil, nvidia-ml-py, CodeCarbon, WAF + Loki + Grafana |
| Despliegue | Docker, Render Blueprint (4 servicios web + PostgreSQL) |

`render.yaml` define `nebula-health`, `nebula-controller`, `nebula-api`, `nebula-frontend` y la base `nebula-db`.

### 5.12 Ingeniería y calidad

- `pytest`: 325 tests en 33 archivos.
- `ruff` (lint/format, line-length 120), `mypy` (`disallow_untyped_defs`), `pre-commit`, `deptry`.
- CI en `.github/workflows/ci.yml`: Ruff + mypy sobre `nebula/healthcheck` y pytest sobre `tests/test_healthcheck.py` y `tests/test_node_registry.py`.
- `Makefile` con instalación, arranque, checks, build y publicación.
- Evidencias del Workshop 6 en `evidencia/` (13 capturas + URLs).

---

## 6. Qué se logró (entregables concretos)

1. **Capa de métricas completa:** accuracy, F1 macro, recall macro, precision macro, RAM, CPU y temperatura por nodo y ronda.
2. **Intérprete determinista:** hallazgos tipados con evidencia y umbrales configurables en YAML.
3. **Motor de sugerencias:** agregador, arquitectura y hallazgos de nodo, con cooldown e histéresis.
4. **Modelo de costo:** 5 rubros, etiquetas de procedencia y decisión "conviene/no conviene".
5. **Ejecución segura:** whitelist, guard de backend, token de un solo uso, RBAC, anti open-redirect y auditoría.
6. **Hot-swap de agregador:** `FedAvg`, `Krum`, `Median`, `TrimmedMean`.
7. **Ajuste dinámico:** rondas, epochs y modelo compatible; `batch_size` se rechaza en caliente porque exige reconstruir el dataloader.
8. **Pausa automática:** entre rondas, incluso con el panel cerrado; no reanuda en silencio si el cambio fue parcial.
9. **Borradores para cambios estructurales:** federación, topología, número de nodos, modelo no hot-swappable, `batch_size` y políticas SA.
10. **Continuidad:** checkpoints, linaje, reanudación full/partial y series continuas.
11. **Verificación a +K rondas:** comparación proyectado vs. medido; calibración como reporte, no auto-ajuste.
12. **Informe final:** `NEBULA_final_report.md` con decisiones, costos, linaje y hallazgos.
13. **Chat conversacional:** memoria entre simulaciones, botones de navegación, tono natural y manejo de errores JSON.
14. **Capa multiagente CrewAI opcional:** estrategias, presupuesto, caché, *guardrails*, traza y métricas.
15. **Plataforma web:** autenticación JWT, Argon2id, OAuth Google, API de usuarios/experimentos, panel SMAC, SSE.
16. **Despliegue:** Docker, CI, health-check y Render Blueprint.
17. **Documentación:** `CHANGELOG.md`, `ROADMAP_AGENTE_ADAPTATIVO.md`, `DOCUMENTACION_AGENTE_SPRINTS_TECNOLOGIAS.md`, `docs/agentic-architecture.md`, ADR de CrewAI, auditoría de hardcode y 13 evidencias del Workshop 6.
18. **Calidad:** 325 tests pasando, lint y typecheck configurados, protección de rama `main` con check `validate`.

---

## 7. Qué falta

| # | Pendiente | Impacto | Prioridad | Siguiente paso |
|---|---|---|---|---|
| 1 | **Fase 7 del copiloto** | Cierra el flujo E2E hot + structural, RBAC y auditoría con `draft_id` | Alta | Crear `tests/test_e2e_copilot_flow.py` y actualizar `CHANGELOG.md` |
| 2 | **Conmutación de topología viva (CenFL/SDFL/DFL)** | Es el corazón del objetivo general; hoy los cambios estructurales crean otra simulación | Alta | Implementar *Architecture Manager* que congele ronda, construya `w_t`, cambie roles/enlaces y redistribuya |
| 3 | **Restaurar optimizador en `resume_from`** | La continuidad es parcial; el entrenamiento puede perder momento | Media | Guardar/restaurar `optimizer.state_dict()` antes del primer `fit` |
| 4 | **E2E vivo con Docker** | Valida ataque, straggler, presión de RAM y plateau en 3 nodos reales | Media | Liberar disco y ejecutar el checklist manual |
| 5 | **Benchmark comparativo OE1/OE5** | Sin esto no se pueden reportar *trade-offs* ni comparar contra baselines | Alta | Campaña con ≥5 semillas, non-IID Dirichlet, `tc/netem`, CPU throttling, caída de servidor y churn |
| 6 | **Testbed físico** | Valida la transferencia del emulador a edge | Media | 4–8 Raspberry Pi |
| 7 | **Cablear CrewAI** | Hoy hay código muerto y el nodo ignora `use_crewai` | Media | Pasar backend, dar peso en arbitraje, consumir `require_human_review` y `trigger`, o eliminar lo no usado |
| 8 | **OAuth Google real** | Probado en unitarias, no en entorno real | Media | Verificación end-to-end con credenciales reales |
| 9 | **Controller en Docker :5050** | Falta verificación end-to-end en contenedor | Media | Levantar el servicio y probar `/status` |
| 10 | **MySQL/PostgreSQL vía `DATABASE_URL`** | El código lo soporta; falta prueba real | Baja | Migración y prueba de integración |
| 11 | **Temperatura real en contenedores** | Si no hay sensor, se usa ARX etiquetado `estimated` | Baja | Validar en hardware con sensor |
| 12 | **Documentación Groq → Gemini** | `SMAC-CHAT-SPEC.md`, `ROADMAP_AGENTE_ADAPTATIVO.md` y `applied-improvements.md` mencionan Groq | Media | Revisión y reemplazo |
| 13 | **CI completo** | El CI actual no corre los 325 tests | Alta | Ampliar `ci.yml` a la suite completa o a un subconjunto representativo |
| 14 | **Rotación de secretos desplegados** | Los secretos del repo se corrigieron, pero los ya desplegados deben rotarse | Alta | Rotar JWT, sesión, Grafana y claves LLM |
| 15 | **`dwell time` formal** | La propuesta lo pide explícitamente; hoy hay cooldown e histéresis | Media | Añadir ventana mínima entre cambios y métrica de *switch rate* |
| 16 | **Nivel C (MDP/RL)** | Es extensión, no mínimo viable | Baja | DQN/PPO/SAC como baseline, no como dependencia de la tesis |

---

## 8. Cambios realizados, incidencias y por qué no funcionó

### 8.1 Tabla cronológica de incidencias y correcciones

| # | Síntoma / problema | Causa raíz | Cambio realizado | Resultado |
|---|---|---|---|---|
| 1 | El chat mostraba `Could not reach the agent. JSON.parse...` | El frontend hacía `res.json()` sobre respuestas HTML/texto (404/405/413/500) | Handlers JSON para rutas `/platform/api/*` y `/platform/smac/*`; helper `readJson` con `try/catch` | Errores reales visibles; 429 muestra rate-limit |
| 2 | El agente prometía "te redirijo" pero no aparecía botón | El prompt solo autorizaba `navigate` para crear escenario; `params` era objeto libre y Gemini devolvía `{}`; allowlist de un solo destino | `pages.py` con catálogo derivado de rutas reales; `ACTION_PARAMS_SCHEMA` con `target`; resolución tolerante | Botones a cualquier página interna, sin listas hardcodeadas |
| 3 | Groq fallaba con 401 y 413 | Clave inválida + payload demasiado grande; catálogo de modelos cambiante | `resolve_gemini_key()`, `shrink_snapshot_for_llm()` (cap 24 KB), migración a Gemini, plantilla determinista | El sistema sigue funcionando sin LLM (`degraded: true`) |
| 4 | Nodos muertos y broadcast Krum al vacío | Contenedores inexistentes, sin logs nuevos, red vacía | Broadcast honesto: `partial` con 0 ok; relanzar escenario; no asumir éxito | El cambio parcial ya no se reporta como exitoso |
| 5 | El agente sugería cambiar a Krum con 10/10 rondas y nodos caídos | No se comprobaba si el escenario había terminado | `scenario_completed` en `suggest_aggregator()` y `suggest_architecture()` | Sin hot-swaps en ejecuciones finalizadas |
| 6 | Un cambio estructural forzado en vivo podía dejar pesos no agregables | Cambiar federación/topología/modelo en caliente rompe la agregación | `propose_new_simulation` + borrador `?draft=<id>`; la original queda pausada | Cambio estructural seguro y reversible |
| 7 | Un cambio parcial reanudaba en silencio | El flujo limpiaba la auto-pausa aunque no todos los nodos aplicaran el cambio | `auto_resume_skipped` + `partial: True` + alerta | Nunca se asume éxito parcial |
| 8 | Render fallaba al construir desde el `Dockerfile` raíz | La imagen raíz usa CUDA y es pesada para el runtime de Render | `runtime: python`, `rootDir` correcto y build con `pip install -e ".[render]"` | Servicios desplegados |
| 9 | La landing fallaba con error de serialización JSON | Datos no serializables en la respuesta de la página | Commit `fix(frontend): renderizar la landing sin error de serializacion JSON` | Landing renderiza |
| 10 | Faltaban módulos SMAC/crew en el repo | Archivos no incluidos en el commit inicial | Commit `feat(agentic): subir los modulos SMAC/crew y failover` | Módulos disponibles |
| 11 | El checkpoint reanudaba con optimizador fresco | No se restauraba el estado del optimizador antes del `fit` | Se guarda `optim.pt` si aplica, pero la restauración quedó pendiente | Continuidad parcial, documentada |
| 12 | El E2E vivo con Docker no se ejecutó | Disco al 99 % | Se dejó checklist manual y E2E sintético automatizado | Deuda de validación real |
| 13 | La capa CrewAI "de libro" no participa en producción | `tasks.py`, `build_specialist_agents`, `safety_messages` sin callers; `use_crewai` ignorado en nodo; `CrewReasoning` con peso 0 | Se documentó en `docs/agentic-architecture.md:484` | Deuda técnica explícita |
| 14 | Hardcode de secretos, `admin/admin`, rutas absolutas, IPs y puertos fijos | Configuración dispersa y valores de desarrollo | Auditoría `hardcode.md` y centralización en `defaults.py`/env | Muchos corregidos; rotación operativa pendiente |
| 15 | Documentación desactualizada (Groq vs. Gemini) | Migración de proveedor LLM | El código usa Gemini; docs viejas quedaron | Pendiente de limpieza |

### 8.2 Casos que se intentaron y no funcionaron como se esperaba

**a) Groq como backend cognitivo.**
Se intentó usar Groq, pero aparecieron claves inválidas (401), payloads demasiado grandes (413) y un catálogo de modelos que cambia con frecuencia. La solución no fue "insistir con Groq", sino **migrar a Gemini**, añadir resolución de clave por entorno/fichero, recortar el snapshot y mantener una plantilla determinista. Aprendizaje: el camino de entrenamiento **no puede depender del LLM**.

**b) Navegación libre generada por el LLM.**
El modelo prometía redirecciones sin emitir la acción `navigate`; además, `params` libre hacía que Gemini devolviera `{}`. Se corrigió con un **catálogo de páginas derivado de las rutas reales** y un esquema tipado de parámetros. Aprendizaje: no se le pide al LLM que "invente" URLs; se le da un catálogo y se valida contra él.

**c) Forzar cambios estructurales en caliente.**
Se comprobó que cambiar federación, topología o modelo en vivo podía dejar pesos no agregables. Se abandonó esa vía: ahora se crea un **borrador de nueva simulación** y la original queda pausada. Aprendizaje: la seguridad del aprendizaje pesa más que la comodidad de un solo clic.

**d) Modo automático de agregador.**
`aggregator_auto` está reservado y **siempre desactivado por diseño**. La propuesta admitía un modo auto opcional, pero se decidió que toda acción exija confirmación humana. Aprendizaje: el LLM propone; el humano decide.

**e) Reanudación silenciosa tras cambio parcial.**
Se detectó que un cambio aplicado solo en algunos nodos podía reanudar la simulación como si todo hubiera ido bien. Se añadió `auto_resume_skipped`, alerta y `partial: True`. Aprendizaje: es mejor detenerse y avisar que ocultar un fallo parcial.

**f) Despliegue en Render con el Dockerfile raíz.**
El `Dockerfile` raíz usa CUDA y no encaja con el runtime gratuito de Render. Se cambió a `runtime: python`, se corrigió `rootDir` y se instaló el grupo `.[render]`. Aprendizaje: el entorno de despliegue condiciona el empaquetado; no basta con que funcione en local.

**g) CrewAI como capa "de libro".**
Se implementó una capa CrewAI con contratos, estrategias y trazas, pero **no está cableada**: el nodo ignora `use_crewai`, `CrewReasoning` tiene peso 0 y varios módulos no tienen callers. Aprendizaje: una capa opcional sin integración real se convierte en deuda técnica; hay que cablearla o eliminarla.

**h) Evaluación experimental completa.**
No se completó el benchmark con ≥5 semillas ni el testbed físico. La razón documentada es la falta de disco para el E2E vivo con Docker y el foco puesto en la plataforma. Aprendizaje: sin campaña experimental no se puede afirmar que AFAS supere a los baselines; el avance actual es de **infraestructura**, no de **evidencia comparativa**.

### 8.3 Decisiones de diseño que evitaron fallos mayores

| Decisión | Por qué |
|---|---|
| El LLM nunca ejecuta | Evita alucinaciones con efectos reales |
| Whitelist + guard de backend | El LLM no puede saltarse límites de recursos |
| Token de un solo uso con TTL | Evita repetición o replay de acciones |
| RBAC `admin/operator/viewer` | Limita el blast radius |
| Anti open-redirect | Evita phishing/SSRF vía navegación |
| `unavailable` en vez de inventar | Mantiene la confianza en las métricas |
| `estimated` para ARX/temperatura | Distingue sensor real de estimación |
| Auto-pausa entre rondas | No corta una ronda a mitad |
| No reanudar en silencio | Evita estados inconsistentes |
| Borrador para cambios estructurales | Preserva el aprendizaje y permite revisar |
| Banderas apagadas por defecto | Compatibilidad con escenarios existentes |
| Auditoría JSONL | Trazabilidad y reproducibilidad |

### 8.4 Deuda técnica conocida

Documentada en `docs/agentic-architecture.md:499`:

- `B1`: comparación de duración contra timestamp absoluto en el timeout por llamada.
- `B2`: contabilidad RPM subestimada en `debate`.
- `B3`: pérdida de valores en el mapeo node-side (`change["value"]` vs. `kind/total_rounds`).
- `B4`: `CognitiveCommand.execute()` es no-op sin `action_function`.
- `B5`: `resolve_tie` del crew inaccesible.
- `B6`: `CrewReasoning` sin peso en la arbitración estática.
- `B7`: `require_human_review`, `trigger` y `use_crewai` sin efecto.
- `B8`: `tasks.py`, `build_specialist_agents`, `build_coordinator_agent` y `safety_messages` son código muerto.
- `B9`: en `voting` no hay síntesis LLM; solo consenso determinista.

---

## 9. Verificación y evidencias

### 9.1 Suite de tests

```bash
.venv/bin/python -m pytest -q
# 325 passed, 102 warnings in 56.22s
```

- 33 archivos de test.
- 322 funciones `test_` detectadas por grep; pytest recolecta 325 casos (incluye parametrizaciones).
- Cobertura funcional por sprint: S1 (7), S2 (16), S3 (14), S4 (11), S5 (14), S6 (14), S7 (9), S8 (8).
- Copiloto: F1 (7), F2 (10), F3 (4), F4 (8), F5 (4), F6 (sin test E2E dedicado).
- Plataforma: auth/seguridad (23 + 11 + 13 + 12), API Workshop 5 (22), Render (14), health (1), nodos (10).
- Agentic: contratos (11), orquestador (5), integración (5), agentes (2), CrewReasoning (5).

### 9.2 CI y rama

- Workflow `Web Applications CI` en `.github/workflows/ci.yml`.
- Job `validate`: Ruff, mypy y pytest.
- **Alcance limitado:** lint/typecheck solo sobre `nebula/healthcheck`; tests solo `tests/test_healthcheck.py` y `tests/test_node_registry.py`.
- `main.yml` tiene el job de calidad comentado; solo queda `check-docs`.
- Protección de rama `main` con check requerido `validate` (evidencia 12).
- PR #1 mergeado tras checks verdes; run verde documentado en `evidencia/indice.md`.

### 9.3 Despliegue

- `render.yaml`: `nebula-health`, `nebula-controller`, `nebula-api`, `nebula-frontend`, `nebula-db` (PostgreSQL 18).
- Health-check: `GET /health` → `{"status":"ok","service":"nebula","version":"1.1.0"}` (`nebula/healthcheck/app.py:16`).
- Workshop 6 documenta la URL pública `https://nebula-health.onrender.com/health` con HTTP 200 el 30-oct-2026.
- **Verificación en esta sesión (11-nov-2026):** la URL no respondió en 20 s. Es consistente con el plan free de Render, que duerme el servicio tras inactividad y tarda en despertar. No se debe afirmar "live ahora" sin una comprobación con timeout mayor.

### 9.4 Evidencias del Workshop 6

`evidencia/indice.md` enumera 13 capturas:

1. Estado del repositorio.
2. Entorno (Python, gh, Ruff, pytest).
3. `/health` local HTTP 200.
4. Lint y tests locales en verde.
5. Commit y push.
6. Fallo intencional de lint en GitHub Actions.
7. Fallo intencional de test en GitHub Actions.
8. PR con checks.
9. CI verde tras correcciones.
10. PR mergeado.
11. `main` verde tras merge.
12. Protección de rama.
13. Build Docker delivery-ready y endpoint del contenedor.

### 9.5 Estado del repositorio

- Último commit: `52f70e8` (2026-10-31), `fix(frontend): renderizar la landing sin error de serializacion JSON`.
- El árbol de trabajo solo tiene `.gitignore` modificado y archivos nuevos sin trackear (PDFs, `analysis/`, `docs/agentic-architecture.md`, `evidencia/`, `propuesta/`).
- Los documentos que dicen "muchos archivos sin commitear" están desactualizados: la mayor parte del código ya está en commits del 30–31 de octubre.

---

## 10. Limitaciones y riesgos

| Riesgo | Impacto | Mitigación actual | Qué falta |
|---|---|---|---|
| Conmutación de topología no viva | No se cumple el objetivo general al 100 % | Borrador de nueva simulación + pausa | *Architecture Manager* real |
| Sin benchmark comparativo | No hay evidencia de que AFAS supere baselines | Tests unitarios/integración | Campaña experimental |
| LLM inestable | Respuestas degradadas | Plantilla determinista + Gemini + recorte de snapshot | Pruebas de carga y presupuesto |
| CrewAI no cableado | Complejidad sin valor en producción | Está apagado por defecto | Cablear o eliminar |
| CI estrecho | Regresiones fuera de healthcheck no se detectan | Suite local de 325 tests | Ampliar CI |
| Optimizador no restaurado | Continuidad parcial | Checkpoints de pesos | Restaurar `optimizer.state_dict()` |
| Sensores ausentes | Temperatura estimada | ARX etiquetado `estimated` | Hardware con sensor |
| Secretos ya desplegados | Riesgo de seguridad | Secretos fuera del repo | Rotación operativa |
| Render free duerme | Cold start / timeout | Plan free | Plan pago o keep-alive |
| Testbed físico ausente | Validez externa limitada | Emulador Docker | Raspberry Pi |

---

## 11. Conclusiones

1. **La propuesta se tradujo en una plataforma real, no en un prototipo de diapositivas.** Hay código, tests, CI, Docker, despliegue y documentación.
2. **La mayor fortaleza es la seguridad del flujo de decisión:** el LLM propone, el backend valida, el humano confirma y todo queda auditado.
3. **La mayor brecha es la conmutación de arquitectura en vivo.** Hoy se puede cambiar el agregador en caliente y ajustar rondas/epochs/modelo; cambiar CenFL/SDFL/DFL se resuelve con una nueva simulación, no con una transición viva.
4. **La segunda brecha es la evaluación.** Sin benchmark con baselines y semillas no se puede afirmar superioridad; el avance es de infraestructura, no de evidencia comparativa.
5. **El nivel A de la metodología está sólido; el nivel B es parcial; el nivel C no se inició.** Esto es coherente con la propuesta, que trataba RL/LLM como extensión y no como dependencia de la tesis.
6. **La deuda técnica es manejable y está documentada.** Los puntos críticos son CrewAI sin cablear, CI estrecho, optimizador no restaurado y docs desactualizadas.

---

## 12. Próximos pasos recomendados

### Corto plazo (1–2 semanas)

1. Cerrar **Fase 7**: E2E del flujo copiloto hot + structural, matriz RBAC, auditoría con `draft_id` e informe con linaje.
2. Restaurar el **optimizador** en `resume_from` y añadir test de continuidad estricta.
3. Ampliar **CI** a la suite completa (o a un subconjunto representativo) y activar el job de calidad en `main.yml`.
4. Rotar **secretos** desplegados y limpiar documentación Groq → Gemini.

### Medio plazo (3–6 semanas)

5. Implementar el ***Architecture Manager*** para conmutación viva CenFL/SDFL/DFL con checkpoint común `w_t`, roles/enlaces y redistribución.
6. Añadir ***dwell time*** formal y métricas de `switch rate` y tiempo en modo subóptimo.
7. Ejecutar el **E2E vivo con Docker**: ataque, straggler, presión de RAM y plateau en 3 nodos.
8. Cablear o eliminar **CrewAI**; si se cablea, pasar backend al nodo, dar peso en arbitraje y consumir `require_human_review`/`trigger`.

### Largo plazo (7–12 semanas)

9. Campaña **benchmark**: CenFL/SDFL/DFL estáticos, heurística sin agentes, controlador único, SMA sin `C_sw`, sin histéresis/dwell, pesos fijos vs. dinámicos; ≥5 semillas; pruebas pareadas/no paramétricas; `dynamic regret`.
10. **Testbed físico** con 4–8 Raspberry Pi.
11. Validar **OAuth Google**, **Controller en Docker :5050** y **PostgreSQL** en real.
12. Redactar paper/tesis con los resultados.

---

## Anexo A. Glosario

| Término | Significado |
|---|---|
| **AFAS** | *Adaptive Federated Architecture Selector*; nombre de la propuesta |
| **SMAC** | *Situational Awareness + Cognitive Multi-Agent System*; implementación en el repo |
| **CenFL/CFL** | Federated Learning centralizado (un agregador) |
| **SDFL** | Federated Learning semidescentralizado (clústeres con líderes) |
| **DFL** | Federated Learning descentralizado (P2P/gossip) |
| **MDP** | Proceso de Decisión de Markov |
| **RL** | Aprendizaje por Refuerzo |
| **`C_sw`** | Costo de conmutación de arquitectura |
| **`w_t`** | Estado del modelo en la ronda `t` |
| **Hot change** | Cambio aplicable en caliente (agregador, rondas, epochs) |
| **Structural change** | Cambio que exige nueva simulación (federación, topología, modelo no hot-swappable, `batch_size`, políticas SA) |
| **`dwell time`** | Tiempo mínimo que debe permanecer una arquitectura antes de otro cambio |
| **Digest** | Resumen de métricas que consume el agente |
| **Finding** | Hallazgo tipado con evidencia |
| **Guardrail** | Validación determinista que puede vetar una propuesta |
| **`smac_audit.jsonl`** | Registro de propuestas, confirmaciones, ejecuciones y verificaciones |

## Anexo B. Fuentes internas

- `Proporsal Proyecto_Applicaciones_Web.pdf` — propuesta de 13 diapositivas.
- `propuesta/propuesta-smac-nebula.pdf` — propuesta detallada (objetivos, metodología, roadmap, baselines).
- `CHANGELOG.md` — cronología de sprints, fases e incidencias.
- `ROADMAP_AGENTE_ADAPTATIVO.md` — plan S1–S8 y criterios de aceptación.
- `DOCUMENTACION_AGENTE_SPRINTS_TECNOLOGIAS.md` — estado implementado vs. pendiente y stack.
- `docs/agentic-architecture.md` — arquitectura CrewAI, deuda técnica y "lo que no está cableado".
- `applied-improvements.md` / `mejoras-aplicadas.md` — fases 1–6 del MAS cognitivo.
- `hardcode.md` — auditoría de hardcode y estado de remediación.
- `NEBULA_final_report.md` — resumen del agente SMAC tipo Copilot.
- `evidencia/indice.md` — evidencias del Workshop 6.
- `tests/` — 33 archivos, 325 tests.
- `render.yaml`, `Dockerfile`, `.github/workflows/ci.yml` — despliegue y CI.
