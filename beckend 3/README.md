# FinBuddy Backend

A FastAPI service for FinBuddy transaction validation, SQLite storage, summaries, and starter SMS parsing. The app entry point is main1.py. It uses the existing FinBuddy data layer and does not create a replacement database or run database migrations.

## Requirements

- Python 3.10 or newer
- The existing FinBuddy data-layer package, containing db/__init__.py and db/database.py
- Dependencies from requirements.txt

## Run locally

Run these commands from the backend folder in PowerShell:

~~~powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

$env:FINBUDDY_ENV = "development"
$env:FINBUDDY_DISABLE_AUTH = "true"
Remove-Item Env:FINBUDDY_API_TOKEN -ErrorAction SilentlyContinue

.\.venv\Scripts\python.exe -m uvicorn main1:app --reload
~~~

The current browser UI does not send an Authorization header. Disabling authentication as shown above lets the local browser UI call the API during development. This setting is only allowed in development. Do not use it in production.

The API listens at http://127.0.0.1:8000. Interactive API documentation is at http://127.0.0.1:8000/docs.

To run with bearer-token protection during a local API check, use a development token and leave authentication enabled:

~~~powershell
$env:FINBUDDY_ENV = "development"
$env:FINBUDDY_DISABLE_AUTH = "false"
$env:FINBUDDY_API_TOKEN = "use-a-local-test-token"
.\.venv\Scripts\python.exe -m uvicorn main1:app --reload
~~~

Requests must then include Authorization: Bearer <token>. The current browser UI does not add this header, so it cannot use the API while token protection is enabled unless a trusted server-side gateway adds the token or the UI gains a proper sign-in flow. Never put a shared backend token in browser code or an Android package.

## Database location

main1.py uses data_layer_path.py to find the existing FinBuddy data layer. Supported layouts place finbuddy.ui beside the backend folder, or place finbuddy.ui inside a sibling fin-buddy-main folder. Set FINBUDDY_DATA_LAYER_DIR to the existing directory that contains db/ if the resolver cannot find it.

The database file is selected in this order:

1. FINBUDDY_DB
2. SPENDING_DB_PATH, for older setups
3. data/app.sqlite3 inside the resolved FinBuddy data layer

The selected database file must already exist and must contain the supported FinBuddy schema. The backend checks the database before use. It does not create a replacement database or apply migrations. Have database schema changes handled through the database team's process.

## Authentication and CORS

FINBUDDY_ENV accepts development or production. Authentication is enabled unless FINBUDDY_DISABLE_AUTH=true is explicitly set in development.

- In development, FINBUDDY_DISABLE_AUTH=true disables the token check. Do not also set FINBUDDY_API_TOKEN.
- In production, FINBUDDY_API_TOKEN is required. FINBUDDY_DISABLE_AUTH cannot be enabled.
- When authentication is enabled, every request except an OPTIONS preflight needs Authorization: Bearer <token>.
- A shared token does not create student accounts or separate one student's transactions from another's.

The backend allows these local browser origins by default: http://127.0.0.1:5500, http://127.0.0.1:5501, http://localhost:5500, and http://localhost:5501. It also allows the Android WebView origin https://appassets.androidplatform.net. FINBUDDY_CORS_ORIGINS adds exact origins as a comma-separated list. CORS allows browser pages to call the API. It does not configure the UI's API address or replace authentication.

The CORS origin alone does not connect the Android app. The current Android app keeps transactions in WebView browser storage and does not send them to this backend.

## API endpoints

### Web UI endpoints

- GET /api/health returns SQLite availability and transaction count.
- GET /api/transactions?type=debit&category=Food&search=swiggy returns a flat array. type accepts debit, credit, or all and defaults to debit. category accepts one of the database categories or All. search matches merchant and category text without case sensitivity.
- POST /api/transactions validates and saves one transaction and returns the flat record expected by the web UI.
- DELETE /api/transactions/{id} permanently deletes a transaction through the existing database layer.

The web UI record contains id, merchant, amount, category, date, and txn_type. It does not include raw_text.

### Other endpoints

- GET /health is an alias for the health check.
- GET /contract returns transaction fields, limits, nullability, pagination, and error information.
- POST /transactions accepts the six transaction fields and returns a resource with a database-generated id.
- POST /transactions/parse accepts {"raw_text":"..."} and uses starter keyword rules to parse and save a transaction.
- GET /transactions returns a paginated list. It supports page, page_size, start_date, end_date, category, and txn_type filters.
- GET /summary returns debit, credit, net, and spending totals by category.
- GET /saving-tips returns basic tips based on recorded totals.

Transaction fields are raw_text, amount, date, txn_type, merchant, and category. Amounts are INR, non-negative, and limited to two decimal places. Dates use YYYY-MM-DD. txn_type is debit or credit. merchant may be null. Categories are Food, Travel, Shopping, Bills/Recharge, Fees, Entertainment, and Others. Unknown fields and invalid values are rejected. Existing transactions are read-only except for permanent deletion.

Validation failures return HTTP 422. An invalid or missing transaction returns an appropriate error response. Database access errors identify missing or incompatible FinBuddy database files without creating or modifying the schema.

The SMS parser uses starter keyword rules. Calibrate it with representative bank SMS before wider use. It is text parsing and is not a bank feed.

## Tests

Install the dependencies with pip install -r requirements.txt and run the current automated suite with python -m pytest. The current tests cover data-layer path resolution and a missing-database health check in main.py. They do not currently test main1.py's request authentication or full API behavior.

