# NEBULA

NEBULA is a decentralized federated learning platform designed to train machine learning models across distributed devices while preserving data privacy and enabling real-time experimentation and monitoring.

## Highlights

- Decentralized federated learning
- Privacy-preserving training on distributed devices
- Modular architecture for experimentation and orchestration
- Real-time monitoring and management of learning processes

## Sistema multiagente adaptativo (SMAC)

NEBULA incluye una capa multiagente opcional para analizar el estado de una
federación y proponer ajustes durante el entrenamiento. Esta capa está
desactivada por defecto. El crew recomienda acciones, pero no cambia la
simulación por su cuenta: el backend valida cada propuesta y una persona con
permisos debe confirmarla.

### Arquitectura

```mermaid
flowchart LR
    A[Estado de la federación] --> B[SMAC: contexto y métricas]
    B --> C[ContextPack redactado]
    C --> D[Orquestador multiagente]
    D --> E[Fast path determinista]
    D --> F[Votación / especialistas / debate]
    E --> G[Decisión estructurada]
    F --> G
    G --> H[Guardrails y whitelist]
    H --> I[Propuesta pendiente]
    I --> J{Confirmación humana}
    J -->|Aceptar| K[Ejecutor SMAC]
    J -->|Rechazar| L[Auditoría de decisión]
    K --> M[Controller / nodos]
    K --> N[Auditoría y métricas]
```

- **Estado y evidencia:** SMAC reúne configuración, ronda, nodos activos,
  hallazgos deterministas, métricas y decisiones anteriores. El `ContextPack`
  limita y redacta estos datos antes de compartirlos con los agentes; las
  etiquetas de verdad terreno de nodos maliciosos no se entregan al modelo.
- **Orquestación:** `CrewOrchestrator` selecciona una estrategia. `fast_path`
  puede resolver reglas deterministas sin LLM; `voting`, `role` y `debate`
  consultan agentes especializados. Gemini es el backend normal y CrewAI es un
  adaptador opcional. Si la capa está apagada o falla, NEBULA conserva el flujo
  single-agent.
- **Validación:** guardrails deterministas comprueban la whitelist de acciones,
  evidencia, costo para cambios estructurales, número mínimo de clientes,
  proporción y equidad de exclusiones, y permisos RBAC. El backend vuelve a
  validar las acciones antes de ejecutarlas.
- **Aplicación y trazabilidad:** una propuesta queda pendiente hasta que un
  operador o administrador la acepta. Los cambios compatibles se ejecutan por
  el flujo SMAC existente, que puede pausar la federación, guardar snapshots o
  checkpoints y registrar resultado, métricas y eventos de auditoría.
- **Separación de agentes:** el crew del controller toma decisiones sobre la
  federación. La ejecución de entrenamiento sigue distribuida entre los nodos;
  existe además una opción independiente para razonamiento local en el nodo
  agregador.

### Detección de anomalías y límites

El hallazgo `byzantine_suspected` es una **sospecha estadística**, no una
confirmación de que un nodo sea malicioso. Se activa cuando una métrica por
nodo se aparta de la mediana en al menos 2 de las últimas 3 rondas. Ante ese
patrón, el agente puede proponer un agregador robusto como Median; la propuesta
sigue sujeta a los guardrails y a la confirmación humana. La acción existente
de pausar un nodo no equivale a excluirlo permanentemente de la agregación.

### Activación y configuración

Activa el crew por escenario en `scenario.json`:

```json
{
  "adaptive_agent": {
    "multi_agent": true,
    "crew_strategy": "auto",
    "crew_require_human_review": true
  }
}
```

También puede habilitarse para el controller con `SMAC_MULTI_AGENT=1`. Las
credenciales del proveedor se configuran en el entorno de ejecución (por
ejemplo, `GEMINI_API_KEY`); no deben guardarse en el repositorio. Para ver las
estrategias, guardrails, límites, variables disponibles y diagnóstico consulta
[docs/agentic-crew.md](docs/agentic-crew.md).

## License

This project is distributed under the GNU AGPLv3 license.
