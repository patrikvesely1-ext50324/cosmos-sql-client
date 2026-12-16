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
- Queries run in the background, so the UI stays responsive. After 500 ms
  a progress bar shows the elapsed time, live RU and documents read, and a
  Cancel button (or Esc). Cancelling a read-only query frees the UI at once.
  Cancelling an UPDATE/DELETE stops after the current document.
- Query statistics for every statement (the "Statistics" view): request
  charge (RU), round trips, documents read/written/deleted, documents the
  server scanned, and elapsed time.
- In-place editing (like DBeaver): after a `SELECT *` that returns full
  documents, double-click a cell (or press F2; Return on macOS), edit it, then click "Save
  changes". Each row is saved with a replace that checks its `_etag`, so a
  document changed by someone else is not overwritten. `id`, system fields
  (`_*`) and partition key fields can't be edited.
- Worksheets autosave after 5 seconds without typing (including Untitled
  ones, which are restored on the next launch). When you close an Untitled
  worksheet, you can still save it under a name or discard it.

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
  fields use dot paths, e.g. `address.city`. Targets and expressions may
  also use array indexes and quoted keys, e.g.
  `SET d.parts[0].metadataVersion = "0.0.1"`, `d.meta["v-1"]`,
  `total = d.items[0].price * 2`. Indexes must be non-negative integers.
  Assigning into an array element that doesn't exist is an error (no
  documents are written); filter first, e.g. `WHERE ARRAY_LENGTH(d.parts) > 0`.
- `WHERE` is a regular Cosmos DB SQL predicate, forwarded as-is.
- Subqueries across containers: `x [NOT] IN (SELECT ... FROM <container> ...)`
  works in SELECT, UPDATE and DELETE, e.g.
  `SELECT d.* FROM documents d WHERE d.id IN (SELECT c.docId FROM document c WHERE c._type = "part")`.
  The client runs the inner query first, against its own container in the
  same database, and inlines the results as `IN ("a", "b", ...)`. The inner
  query must return one value per row (a single field or `SELECT VALUE`).
  Duplicates are removed and rows without the field are skipped. Nesting
  works. If the inner query returns nothing, `x IN (...)` becomes `false` and
  `x NOT IN (...)` becomes `IS_DEFINED(x)`. Correlated subqueries (that
  reference the outer alias) aren't supported. Native document subqueries
  (`FROM t IN c.tags`, `EXISTS(...)`, `ARRAY(...)`) still go to Cosmos as-is.
  A very large inner result can exceed Cosmos DB's maximum query size.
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
indexed by `worksheets.json`. Files are written atomically. A corrupted
JSON file is renamed to `*.corrupt-<timestamp>` and the app starts empty
instead of crashing. Errors are logged to `cosmos-sql-client.log`. Native
crash tracebacks go to `cosmos-sql-client-crash.log`.
