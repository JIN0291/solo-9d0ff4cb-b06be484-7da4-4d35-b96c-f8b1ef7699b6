"""HTTP-level tests: routing, error codes and snapshot publication."""

from __future__ import annotations

import pytest

from app import create_app
from engine import DrillEngine


@pytest.fixture()
def client():
    engine = DrillEngine(
        prefixes=[
            ("203.0.113.0/24", {"A": 200, "B": 100}),
            ("198.51.100.0/24", {"A": 100, "B": 200}),
            ("192.0.2.0/24", {"A": 120}),
        ],
        grace_seconds=30,
    )
    app = create_app(engine)
    app.testing = True
    return app.test_client()


def act(client, **payload):
    return client.post("/api/action", json=payload)


def test_index_and_assets(client):
    page = client.get("/")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "平滑重启演练" in body
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_state_and_config(client):
    snap = client.get("/api/state").get_json()
    assert snap["grace_seconds"] == 30
    assert {row["prefix"] for row in snap["prefixes"]} == {
        "203.0.113.0/24",
        "198.51.100.0/24",
        "192.0.2.0/24",
    }
    cfg = client.get("/api/config").get_json()
    assert [p["prefix"] for p in cfg["prefixes"]][0] == "203.0.113.0/24"


def test_action_flow_returns_fresh_state(client):
    r = act(client, type="restart", side="A")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["state"]["sides"]["A"]["state"] == "GRACE"
    assert body["state"]["sides"]["A"]["grace_deadline"] == 30

    r = act(client, type="advance", seconds=5)
    assert r.get_json()["state"]["now"] == 5
    assert r.get_json()["state"]["sides"]["A"]["grace_remaining"] == 25


def test_bad_json_and_unknown_action(client):
    r = client.post("/api/action", data="not json", content_type="text/plain")
    assert r.status_code == 400
    r = act(client, type="dance")
    assert r.status_code == 400
    assert r.get_json()["code"] == "unknown_action"


def test_state_conflict_returns_snapshot(client):
    act(client, type="restart", side="A")
    r = act(client, type="restart", side="A")
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "bad_state"
    assert body["state"]["sides"]["A"]["state"] == "GRACE"


def test_stale_message_is_rejected_with_409_and_counter(client):
    act(client, type="restart", side="A")
    act(client, type="reconnect", side="A")
    session = client.get("/api/state").get_json()["sides"]["A"]["session_id"]
    assert session == 2
    act(client, type="drop", side="A")
    r = act(client, type="readvertise", side="A", prefix="203.0.113.0/24", session_id=2)
    assert r.status_code == 409
    assert r.get_json()["code"] == "stale_session"
    state = client.get("/api/state").get_json()
    assert state["sides"]["A"]["counts"]["stale_ignored"] == 1


def test_state_is_not_cached(client):
    r = client.get("/api/state")
    assert r.headers["Cache-Control"] == "no-store"


def test_reset_endpoint(client):
    act(client, type="restart", side="A")
    r = client.post("/api/reset")
    assert r.status_code == 200
    snap = client.get("/api/state").get_json()
    assert snap["now"] == 0
    assert snap["sides"]["A"]["state"] == "UP"
    assert snap["events"][-1]["type"] == "reset"


def test_healthz(client):
    assert client.get("/healthz").get_json() == {"ok": True}


# ------------------------------------------------------------- FIB install ---
P1 = "203.0.113.0/24"
P3 = "192.0.2.0/24"


def test_state_includes_fib_diff_and_install_view(client):
    snap = client.get("/api/state").get_json()
    assert snap["fib"] == {"203.0.113.0/24": "A", "198.51.100.0/24": "B", "192.0.2.0/24": "A"}
    assert snap["diff"] == []
    assert snap["install"] is None
    row = next(r for r in snap["prefixes"] if r["prefix"] == P1)
    assert row["fib"] == {"egress": "A", "reachable": True, "matches_selection": True}
    assert snap["metrics"]["install_submitted"] == 0


def test_install_receipt_full_flow_over_http(client):
    act(client, type="restart", side="A")
    snap = client.get("/api/state").get_json()
    diffs = {d["prefix"]: d for d in snap["diff"]}
    assert diffs[P1]["fib"] == "A" and diffs[P1]["selected"] == "B"

    r = act(client, type="install", prefixes=[P1])
    assert r.status_code == 200
    pending = r.get_json()["state"]["install"]
    assert pending["id"] == 1 and pending["items"][0]["target"] == "B"

    # A second batch conflicts.
    conflict = act(client, type="install", prefixes=[P3])
    assert conflict.status_code == 409
    assert conflict.get_json()["code"] == "install_pending"

    # Waiting does not move the FIB; a failed receipt keeps it and frees slot.
    r = act(client, type="install_receipt", success=False)
    state = r.get_json()["state"]
    assert state["fib"][P1] == "A"
    assert state["install"] is None
    assert state["metrics"]["install_failed"] == 1

    # Retry, then succeed.
    act(client, type="install", prefixes=[P1])
    r = act(client, type="install_receipt", success=True)
    state = r.get_json()["state"]
    assert state["fib"][P1] == "B"
    assert state["metrics"]["install_success"] == 1
    assert all(d["prefix"] != P1 for d in state["diff"])


def test_install_receipt_requires_boolean_success(client):
    act(client, type="restart", side="A")
    act(client, type="install", prefixes=[P1])
    r = act(client, type="install_receipt", success="true")
    assert r.status_code == 400
    assert r.get_json()["code"] == "bad_success"
    # Batch is still pending.
    assert client.get("/api/state").get_json()["install"] is not None


def test_probe_endpoint_uses_actual_fib(client):
    act(client, type="restart", side="A")
    # FIB still points at A before any install.
    r = client.post("/api/probe", json={"prefix": P1})
    assert r.status_code == 200
    body = r.get_json()["probe"]
    assert body["egress"] == "A" and body["reachable"] is True
    assert body["selected"] == "B"

    act(client, type="install", prefixes=[P1])
    act(client, type="install_receipt", success=True)
    body = client.post("/api/probe", json={"prefix": P1}).get_json()["probe"]
    assert body["egress"] == "B"

    # Bad input.
    assert client.post("/api/probe", json={}).status_code == 400
    bad = client.post("/api/probe", json={"prefix": "8.8.8.0/24"})
    assert bad.status_code == 400 and bad.get_json()["code"] == "bad_prefix"


def test_reset_clears_install_state(client):
    act(client, type="restart", side="A")
    act(client, type="install", prefixes=[P1])
    r = client.post("/api/reset").get_json()["state"]
    assert r["install"] is None and r["diff"] == []
    assert r["fib"][P1] == r["prefixes"][0]["selected"]["egress"]
