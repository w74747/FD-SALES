# Integration tests (need a local PostgreSQL)

These scripts boot the FastAPI app against a throw-away Postgres database and fake
Claude / WhatsApp, so no real API keys or phones are used. Each prints PASS/FAIL lines
and `N/N passed`.

Start Postgres on port 5433 with a socket in /tmp, e.g.:

    pg_ctl -D /tmp/pgdata -o "-p 5433 -k /tmp" start

Run from this folder (the first argument is the repo root):

    python3 -I test_stability.py ..
    python3 -I test_smart_orders.py .. <kucu-table-photo.jpg>
    python3 -I test_catalog.py .. <Assortment.xlsx>
    python3 -I test_reports.py .. <Assortment.xlsx> /tmp/report.html
    python3 -I test_data_entry.py ..
    python3 -I test_exhibition_flow.py ..
    python3 -I test_silent_and_email.py ..
    python3 -I test_fdsales.py .. <checkout of the pre-PR#1 code>   # compares against the old version

`test_branch_import.py` (repo root) is DB-free and runs with pytest.
