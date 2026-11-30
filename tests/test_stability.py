"""Stability checks: pool, DB restart recovery, catalog persistence, healthz. Usage: python3 -I test_stability.py <repo>"""
import importlib.util, os, sys, time, subprocess, concurrent.futures as cf
REPO = sys.argv[1]
os.environ.update({"DATABASE_URL": "postgresql://postgres@/fdtest2?host=/tmp&port=5433", "APP_SECRET_KEY": "unit-test-secret-key-123456789",
                   "ADMIN_SETUP_TOKEN": "tok", "COOKIE_SECURE": "false", "DB_MAX_CONNECTIONS": "8"})
import psycopg2, pyotp
a = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433"); a.autocommit = True
a.cursor().execute("DROP DATABASE IF EXISTS fdtest2"); a.cursor().execute("CREATE DATABASE fdtest2"); a.close()
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location("m", os.path.join(REPO, "main.py")); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.start_whatsapp_service = lambda: None
if os.path.exists(m.CATALOG_FILE_PATH): os.remove(m.CATALOG_FILE_PATH)
from fastapi.testclient import TestClient
res = []
def check(l, c): res.append(c); print(("PASS " if c else "FAIL ") + l)
def app_conns():
    c = psycopg2.connect("postgresql://postgres@/postgres?host=/tmp&port=5433")
    cur = c.cursor(); cur.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name='fdc-sales-crm'"); n = cur.fetchone()[0]; c.close(); return n
PGB = "/usr/lib/postgresql/16/bin"
with TestClient(m.app) as c:
    check("/healthz public and DB ok", c.get("/healthz").json() == {"status": "ok", "database": True})
    c.post("/api/auth/2fa/setup", json={"setup_token": "tok"})
    secret = m.get_db_connection(); cur = secret.cursor(); cur.execute("SELECT totp_secret FROM system_auth"); s = cur.fetchone()["totp_secret"]; secret.close()
    check("login", c.post("/api/auth/2fa/verify", json={"code": pyotp.TOTP(s).now()}).status_code == 200)
    ok = all(c.get("/api/customers").status_code == 200 for _ in range(200))
    n = app_conns(); print("   open app connections after 200 requests:", n)
    check("200 sequential requests reuse pooled connections (<= 8 open)", ok and n <= 8)
    with cf.ThreadPoolExecutor(30) as ex:
        codes = list(ex.map(lambda _: c.get("/api/whatsapp/logs").status_code, range(120)))
    n = app_conns(); print("   open app connections after 120 concurrent requests:", n, "codes:", set(codes))
    check("120 concurrent requests all succeed within pool limit", set(codes) == {200} and n <= 8)
    subprocess.run(["su", "postgres", "-c", f"{PGB}/pg_ctl -D /tmp/pgdata -o '-p 5433 -k /tmp' -l /tmp/pg.log -m fast restart"], capture_output=True)
    time.sleep(6)
    codes = [c.get("/api/customers").status_code for _ in range(10)]
    print("   codes after Postgres restart:", codes)
    check("recovers transparently after Postgres restart", set(codes) == {200})
    check("non-PDF catalog rejected", c.post("/api/exhibition/upload-catalog", files={"file": ("x.pdf", b"hello", "application/pdf")}).status_code == 400)
    pdf = b"%PDF-1.4\n%test catalog\n%%EOF"
    check("catalog upload", c.post("/api/exhibition/upload-catalog", files={"file": ("cat.pdf", pdf, "application/pdf")}).status_code == 200)
    os.remove(m.CATALOG_FILE_PATH)  # simulate Railway redeploy wiping the container disk
    check("catalog restored from DB on demand after 'redeploy'", c.get("/api/exhibition/config").json()["has_catalog"] is True)
    m.restore_catalog_from_db()
    check("catalog restored from DB on startup", open(m.CATALOG_FILE_PATH, "rb").read() == pdf and c.get("/api/exhibition/config").json()["has_catalog"])
    check("request-qr endpoint protected", TestClient(m.app).post("/api/whatsapp/request-qr").status_code == 401)
    check("whatsapp status reports service_down when node absent", c.get("/api/whatsapp/status").json()["state"] == "service_down")
print(f"\n{sum(res)}/{len(res)} passed"); sys.exit(0 if all(res) else 1)
