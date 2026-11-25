# ADR 0002 — Generación de SECRET_KEY

El frontend genera SECRET_KEY en import si falta (nebula/frontend/app.py). Decisión: mantener generación efímera en desarrollo; en producción exigir variable. La escritura a settings.env_file se mantiene por compatibilidad local.
