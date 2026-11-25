# ADR 0001 — Fuente de verdad de identidad

Decisión pendiente: existen tres sistemas (sqlite users en controller/database.py, API JWT en controller/api, Firebase en templates). Mientras no se unifiquen, no se pasa DATABASE_URL al controller en render.yaml.
