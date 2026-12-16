# AGENTS.md

## Project overview

Desktop SQL client for Azure Cosmos DB (SQL API), built with PySide6. See
`README.md` for user-facing features and the custom UPDATE/DELETE syntax.

## Layout

- `app/main.py` — entry point (`python -m app.main`, also the
  `cosmos-sql-client` GUI script); `app/__main__.py` enables `python -m app`
- `app/app_context.py` — app-wide state/singletons
- `app/cosmos_backend.py` — Cosmos DB SDK wrapper (queries, point ops)
- `app/sql_engine.py` — parses/executes the custom SELECT/UPDATE/DELETE syntax;
  `resolve_subqueries` inlines cross-container `IN (SELECT ...)` results
  (called first in `WorksheetTab._plan`)
- `app/storage.py` — connection/worksheet persistence (JSON + keyring)
- `app/worker.py` — `Worker` runs `fn(ctx, *args)` on a daemon thread and
  delivers results through queued Qt signals. `ctx` (`TaskContext`)
  provides stats, cancellation and progress reporting. Never touch widgets
  from `fn`.
- `app/query_stats.py` — `QueryStats` (RU, round trips, reads/writes/deletes)
- `tests/` — pytest suite (sql_engine, storage, app_context, cosmos_backend,
  worker, results_widget, worksheet_tab, main_window)
- `pyproject.toml` — packaging (setuptools, Python >=3.9, `dev` extra);
  `run.sh` — activates `.venv` and launches the app
- `app/ui/` — PySide6 widgets (main window, connection dialog, worksheet
  tabs, results table, SQL syntax highlighter). Files: `main_window.py`,
  `connection_dialog.py`, `worksheet_tab.py`, `results_widget.py`,
  `sql_highlighter.py`

## Setup & run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m app.main   # or ./run.sh, or `pip install .` then `cosmos-sql-client`
```

Requires Python 3.9+. Dependencies are declared in both `requirements.txt`
and `pyproject.toml` — keep them in sync.

## Testing

Run `pytest` (config in `pytest.ini`, `testpaths = tests`; install
`requirements-dev.txt` first). Place new tests under `tests/`. Qt tests need
`QT_QPA_PLATFORM=offscreen` when no display is available. PySide's
`QTest.qWait` doesn't release the GIL, so wait in short slices (or use a
`QEventLoop`) to let worker threads run.

## Conventions

- Python, PySide6 for UI — keep UI code in `app/ui/`, keep Cosmos/SQL logic
  out of widgets where practical.
- No linter/formatter config is checked in; match existing code style.
- Cosmos SQL SELECT is passed through as-is; UPDATE/DELETE are a custom
  syntax implemented in `sql_engine.py` — changes to that syntax should
  keep `README.md`'s "Syntax" section in sync.
