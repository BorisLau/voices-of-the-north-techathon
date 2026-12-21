"""Synthetic staging smoke. Run only via rehearse_staging_runtime.sh."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if not os.environ.get("VTN_RECORDS_DIR", "").startswith("/tmp/vtn-staging-smoke."):
    raise SystemExit("Use the disposable staging harness")

import psycopg
from fastapi.testclient import TestClient
import auth_oidc
import server

origin = "https://staging.example.test"
mode = sys.argv[1]
guest = TestClient(server.app, base_url=origin)
health = guest.get("/api/health")
body = health.json()
if mode != "ready":
    assert health.status_code == 503, body
    assert not body["lab_storage_ready"], body
    if mode == "revoked-select":
        # The server probes its own tables; lab denial alone must fail health.
        assert body["storage_ready"] and "questions" in body["lab_storage_reason"], body
    else:
        assert not body["storage_ready"], body
        assert "VTN_POSTGRES_BOOTSTRAP" in body["storage_reason"], body
        assert "VTN_POSTGRES_BOOTSTRAP" in body["lab_storage_reason"], body
    print(f"PASS {mode}: expected readiness failure; health 503")
    sys.exit(0)
assert health.status_code == 200 and body["storage_ready"] and body["lab_storage_ready"], body

with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    assert conn.execute("""
        SELECT current_user, rolsuper, rolbypassrls,
               has_schema_privilege(current_user,'public','CREATE'),
               has_sequence_privilege(current_user,'public.story_versions_row_id_seq','USAGE'),
               has_sequence_privilege(current_user,'public.story_versions_row_id_seq','UPDATE'),
               (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid())
        FROM pg_roles WHERE rolname=current_user
    """).fetchone() == ("vtn_runtime", False, False, False, True, False, True)
    assert conn.execute("""
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind='r' AND c.relrowsecurity
          AND c.relowner <> (SELECT oid FROM pg_roles WHERE rolname=current_user)
    """).fetchone()[0] == 12

def client(email, role, sub):
    c = TestClient(server.app, base_url=origin, headers={"Origin": origin})
    identity = auth_oidc.Identity(email, "Synthetic user", role, sub)
    c.cookies.set(server.OIDC.session_cookie, auth_oidc.make_session(server.OIDC, identity))
    return c

owner = client("member@example.test", "member", "synthetic-owner")
other = client("other@example.test", "member", "synthetic-other")
reviewer = client("reviewer@example.test", "admin", "synthetic-reviewer")
rid = "STAGING-SYNTHETIC-01"
collection = "/api/records"
record = f"{collection}/{rid}"
payload = {"id": rid, "status": "done", "source": "live", "title": "Keep title", "formalText": "before"}
assert guest.post(collection, json=payload).status_code == 403
r = owner.post(collection, json=payload)
assert r.status_code == 200, r.text
assert owner.get(record).json()["formalText"] == "before"
assert other.get(record).status_code in (403, 404)
assert guest.get(record).status_code in (403, 404)
assert other.delete(record).status_code in (403, 404)
text = '更正："synthetic"'
r = owner.post("/api/corrections", json={"target_id": rid, "target_kind": "record",
    "field": "formalText", "current_text": "before", "proposed_text": text})
assert r.status_code == 200, r.text
route = "/api/corrections/" + r.json()["id"] + "/review"
assert other.post(route, json={"approve": True}).status_code == 403
r = reviewer.post(route, json={"approve": True})
assert r.status_code == 200, r.text
updated = owner.get(record).json()
assert updated["formalText"] == text and updated["title"] == "Keep title", updated
with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
    assert conn.execute("SELECT row_id, formal_text, previous_text FROM story_versions WHERE story_id=%s", (rid,)).fetchone() == (1, text, "before")
assert owner.delete(record).status_code == 200
assert owner.get(record).status_code == 404
print("PASS local TLS verify-full + restricted login + RLS flags + API CRUD/denials + correction sequence")
