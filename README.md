# Cosmos SQL Client

A simple desktop SQL client for Azure Cosmos DB (SQL API), built with
PySide6, to run SELECT/UPDATE/DELETE against your data when the Azure
Data Explorer UI won't let you.

## Features

- Saved connections (endpoint stored in a local JSON config file, the
  account key stored securely in the OS keyring).
- Saved, reusable SQL worksheets (tabs), persisted to disk.
- Connection tree: browse databases and containers, double-click a
  container to run a quick `SELECT *`.
- Results shown as a table (nested objects/arrays rendered as JSON text)
  or as raw JSON.
- Ctrl+Enter runs the selected text, or (like DBeaver) just the statement
  under the cursor. Statements are separated by `;` or a blank line.
- SELECT is native Cosmos DB SQL, passed straight through.
- UPDATE and DELETE are a custom syntax (Cosmos SQL doesn't support
  either): they run a SELECT to find matching documents, show a preview,
  ask for confirmation, then apply point replace/delete calls per document.

## Syntax

```sql
SELECT * FROM Orders WHERE Orders.status = 'open'

UPDATE Orders SET total = price * quantity, status = 'reviewed'
WHERE Orders.status = 'pending'

DELETE FROM Orders WHERE Orders.status = 'cancelled'
```

- No JOINs (Cosmos DB doesn't support them).
- `SET field = expr`: `expr` is a constant or an arithmetic expression
  (`+ - * / %`) built only from fields of the same document being
  updated. Literals: strings, numbers, `NULL`, `TRUE`, `FALSE`. Nested
  fields use dot paths, e.g. `address.city`.
- `WHERE` is a regular Cosmos DB SQL predicate, forwarded as-is.
- Container names that aren't plain identifiers (e.g. contain a hyphen,
  like `document-type`) can't be used as a field prefix in `WHERE`/`SET` -
  declare an alias instead, e.g. `UPDATE document-type d SET status = 'x'
  WHERE d.status = 'y'`.

## Install & run

Requires Python 3.9+. On macOS, Linux and Windows, install it as an
application (each platform installs independently):

```bash
pipx install .          # recommended: isolated app install
# or: pip install .
cosmos-sql-client       # launches the GUI (no console window on Windows)
```

On Linux, Qt may need system libs (e.g. `libxcb-cursor0` on Debian/Ubuntu)
and a Secret Service keyring (e.g. GNOME Keyring) for account keys.

Run from source for development:

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m app
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

## Data storage locations

- macOS: `~/Library/Application Support/CosmosSqlClient`
- Windows: `%USERPROFILE%\AppData\Roaming\CosmosSqlClient`
- Linux: `~/.config/CosmosSqlClient`

Connection metadata lives in `connections.json`; account keys are stored
via the `keyring` package (Keychain / Credential Manager / Secret
Service). Worksheets are saved as `.sql` files under `worksheets/`,
indexed by `worksheets.json`.
