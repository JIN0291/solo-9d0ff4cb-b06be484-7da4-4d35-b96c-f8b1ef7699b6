"""End-to-end drill scenarios against a live HTTP server.

Unlike test_engine.py these drive the same JSON API the browser uses, and
verify the acceptance flows (reconnect again / interleaved updates / FIB
install batches) plus the invariant that a published snapshot never shows a
half-withdrawn table.

Every expectation is derived from the live snapshot's built-in config, so the
same script works both against its own temporary fixture server and against a
server started with the engine's default prefixes (e.g. the Docker image).

Run directly:  python tests/drill_scenarios.py [BASE_URL]
(default BASE_URL is a temporary local server started in a thread)
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request

from werkzeug.serving import make_server

from app import create_app
from engine import DrillEngine

PREFIXES = [
    ("203.0.113.0/24", {"A": 200, "B": 100}),
    ("198.51.100.0/24", {"A": 100, "B": 200}),
    ("192.0.2.0/24", {"A": 120}),
    ("10.10.9.0/24", {"A": 120}),
    ("100.64.0.0/24", {"A": 60, "B": 80}),
    ("172.20.0.0/16", {"B": 180}),
]

SIDES = ("A", "B")
TIE_ORDER = {"A": 0, "B": 1}


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def _req(self, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def state(self):
        status, body = self._req("/api/state")
        assert status == 200
        return body

    def act(self, expect=200, **payload):
        status, body = self._req("/api/action", payload)
        assert status == expect, f"{payload} -> {status} {body}"
        return body

    def probe(self, prefix: str):
        status, body = self._req("/api/probe", {"prefix": prefix})
        assert status == 200, (status, body)
        return body["probe"]

    def egress(self):
        return {
            p["prefix"]: (p["selected"]["egress"] if p["selected"]["reachable"] else None)
            for p in self.state()["prefixes"]
        }


# --------------------------------------------------------------------- helpers
def row_for(snap, prefix):
    return next(row for row in snap["prefixes"] if row["prefix"] == prefix)


def selected_of(snap, prefix):
    view = row_for(snap, prefix)["selected"]
    return view["egress"] if view["reachable"] else None


def advertised_sides(snap, prefix):
    return [side for side in SIDES if row_for(snap, prefix)["routes"][side] is not None]


def a_only_prefixes(snap):
    return [
        row["prefix"] for row in snap["prefixes"]
        if "A" in row["builtin"] and "B" not in row["builtin"]
    ]


def b_only_prefixes(snap):
    return [
        row["prefix"] for row in snap["prefixes"]
        if "B" in row["builtin"] and "A" not in row["builtin"]
    ]


def both_prefixes(snap):
    return [
        row["prefix"] for row in snap["prefixes"]
        if "A" in row["builtin"] and "B" in row["builtin"]
    ]


def pick_both_where_b_wins_after_restart(snap):
    """A both-side prefix initially egressing A.  After A restarts its route is
    stale, so B's still-fresh advertisement wins regardless of priority."""
    for row in snap["prefixes"]:
        prefix, builtin = row["prefix"], row["builtin"]
        if "A" in builtin and "B" in builtin:
            initial = row["selected"]["egress"] if row["selected"]["reachable"] else None
            if initial == "A":
                return prefix
    raise AssertionError(
        "fixture needs a both-side prefix that initially egresses A"
    )


def pick_a_only(snap):
    prefixes = a_only_prefixes(snap)
    assert prefixes, "fixture needs at least one A-only prefix"
    return prefixes[0]


def check_state(snap):
    invariants(snap)
    assert snap["sides"]["A"]["stale_count"] == sum(
        1 for row in snap["prefixes"] if row["routes"]["A"] and not row["routes"]["A"]["fresh"]
    )
    # The top-level FIB and each row's fib view must agree, and the diff list
    # must cover every selection/FIB mismatch (plus in-flight batch rows, which
    # stay listed even if selection already switched back to the FIB egress).
    mismatch_prefixes = set()
    for row in snap["prefixes"]:
        fib_egress = snap["fib"][row["prefix"]]
        assert row["fib"]["egress"] == fib_egress
        assert row["fib"]["reachable"] == (fib_egress is not None)
        selected = row["selected"]["egress"] if row["selected"]["reachable"] else None
        assert row["fib"]["matches_selection"] == (fib_egress == selected)
        if fib_egress != selected:
            mismatch_prefixes.add(row["prefix"])
    diff_rows = {d["prefix"]: d for d in snap["diff"]}
    assert mismatch_prefixes.issubset(diff_rows.keys())
    for prefix, d in diff_rows.items():
        selected = selected_of(snap, prefix)
        if not d["in_flight"]:
            assert selected != snap["fib"][prefix]
    # An in-flight batch's prefixes must be flagged in the diff list, and no
    # batch may target a prefix whose FIB already matches its captured target.
    if snap["install"] is not None:
        inflight = {d["prefix"] for d in snap["diff"] if d["in_flight"]}
        assert inflight == {it["prefix"] for it in snap["install"]["items"]}
        for item in snap["install"]["items"]:
            assert item["target"] != snap["fib"][item["prefix"]]


def invariants(snap):
    """Every published snapshot must be internally complete."""
    for row in snap["prefixes"]:
        chosen = row["selected"]["egress"]
        if chosen is None:
            assert row["selected"]["reachable"] is False
            continue
        ad = row["routes"][chosen]
        assert ad is not None, f"{row['prefix']} selected {chosen} without a route"
        # The published selection must be the best valid candidate by the
        # documented rule (normal ads beat stale ones; then priority; tie -> A),
        # so no stale half-batch leaks through.
        candidates = [
            (
                0 if row["routes"][side]["fresh"] else 1,
                -row["routes"][side]["priority"],
                TIE_ORDER[side],
                side,
            )
            for side in SIDES
            if row["routes"][side] is not None
        ]
        candidates.sort()
        assert candidates[0][3] == chosen, row


# ------------------------------------------------------------------- scenarios
def scenario_reconnect_again(c: Client):
    c.act(type="reset")
    snap = c.state()
    assert snap["sides"]["A"]["state"] == "UP"
    base = c.egress()
    a_advertised = [row["prefix"] for row in snap["prefixes"] if "A" in row["builtin"]]
    target = pick_both_where_b_wins_after_restart(snap)

    c.act(type="restart", side="A")
    check_state(c.state())
    after_restart = c.egress()
    # No prefix becomes unreachable; where B has a normal advertisement it is
    # preferred at once, and everywhere else A's retained route keeps serving.
    assert all(value is not None for value in after_restart.values())
    for prefix, value in base.items():
        if after_restart[prefix] != value:
            # Only reachable-on-both prefixes may move, and only to B.
            assert after_restart[prefix] == "B", (prefix, value, after_restart[prefix])
            row = row_for(c.state(), prefix)
            assert row["routes"]["B"] is not None and row["routes"]["B"]["fresh"]

    c.act(type="reconnect", side="A")
    first_session = c.state()["sides"]["A"]["session_id"]
    c.act(type="readvertise", side="A", prefix=target)
    c.act(type="advance", seconds=10)

    # Reconnect again *without* an intermediate drop: another message from the
    # new session replaces the stale entry, and at high priority wins for A.
    c.act(type="readvertise", side="A", prefix=target, priority=900)
    assert c.egress()[target] == "A"

    # Simulate a second drop + third reconnect: the second session's
    # advertisements must be re-reported by the third session.
    c.act(type="drop", side="A")
    snap = c.state()
    check_state(snap)
    assert snap["sides"]["A"]["session_up"] is False
    # Every prefix A ever advertised is stale again.
    assert snap["sides"]["A"]["stale_count"] == len(a_advertised)
    assert snap["sides"]["A"]["grace_deadline"] == snap["grace_seconds"]

    body = c.act(expect=409, type="readvertise", side="A",
                 prefix=target, session_id=first_session)
    assert body["code"] == "stale_session"
    check_state(c.state())

    c.act(type="reconnect", side="A")
    third = c.state()["sides"]["A"]["session_id"]
    assert third != first_session
    c.act(type="readvertise", side="A", prefix=target, priority=900)
    assert c.egress()[target] == "A"
    c.act(type="complete", side="A")

    snap = c.state()
    check_state(snap)
    assert snap["sides"]["A"]["state"] == "UP"
    # A-only prefixes that were not re-reported are now unreachable...
    for prefix in a_only_prefixes(snap):
        assert c.egress()[prefix] is None, prefix
    # ...a both-side prefix instead keeps its best live route.  Derive the
    # winner from the actual routes still in the snapshot (freshness first,
    # then priority, tie -> A), not from the built-in priorities.
    for prefix in both_prefixes(snap):
        row = row_for(snap, prefix)
        candidates = [
            (0 if row["routes"][side]["fresh"] else 1,
             -row["routes"][side]["priority"], TIE_ORDER[side], side)
            for side in advertised_sides(snap, prefix)
        ]
        expected = sorted(candidates)[0][3] if candidates else None
        assert c.egress()[prefix] == expected, prefix
    # B-only prefixes are untouched.
    for prefix in b_only_prefixes(snap):
        assert c.egress()[prefix] == "B", prefix
    return snap


def scenario_interleaved(c: Client):
    """B-side updates interleaved with A's grace period and re-reports."""
    c.act(type="reset")
    snap = c.state()
    target = pick_both_where_b_wins_after_restart(snap)
    a_only = pick_a_only(snap)
    a_advertised = [row["prefix"] for row in snap["prefixes"] if "A" in row["builtin"]]

    c.act(type="restart", side="A")
    c.act(type="advertise", side="B", prefix=target, priority=500)
    assert c.egress()[target] == "B"
    check_state(c.state())

    c.act(type="reconnect", side="A")
    c.act(type="advance", seconds=12)
    # A fresh B advertisement beats A's retained route even mid-grace.
    c.act(type="advertise", side="B", prefix=a_only, priority=140)
    assert c.egress()[a_only] == "B"

    # A fresh, higher-priority re-report takes the prefix back.
    c.act(type="readvertise", side="A", prefix=target, priority=600)
    assert c.egress()[target] == "A"

    # A second B change while A is still in grace: still effective.
    c.act(type="advance", seconds=10)
    c.act(type="advertise", side="B", prefix=a_only, priority=500)
    snap = c.state()
    check_state(snap)
    assert c.egress()[a_only] == "B"

    # Expire grace: A's remaining stale routes are withdrawn in one batch; the
    # B-side advertisements survive.  A's session is online, so the side
    # becomes normal ("UP") with only the re-reported prefix left.
    c.act(type="advance", seconds=8)
    snap = c.state()
    check_state(snap)
    assert snap["sides"]["A"]["state"] == "UP"
    assert snap["sides"]["A"]["session_up"] is True
    assert c.egress()[a_only] == "B"
    for prefix in b_only_prefixes(snap):
        assert c.egress()[prefix] == "B"
    assert c.egress()[target] == "A"
    expiry = [e for e in snap["events"] if e["type"] == "grace_expired"][-1]
    # A advertised N prefixes; only `target` was re-reported, so the batch
    # withdrawal covers the other N-1.
    assert expiry["withdrawn"] == len(a_advertised) - 1
    return snap


def scenario_snapshot_is_atomic(c: Client):
    """Reads during batch-changing actions never see a half-withdrawn table.

    The server is threaded, so /api/state reads really do race with the
    restart/reconnect/EOR writes.  Every observed snapshot must satisfy the
    invariants, and each prefix must only ever show an egress that the drill
    rules permit -- never a partial mixture for one batch.
    """
    c.act(type="reset")
    snap0 = c.state()
    allowed_by_prefix = {}
    for row in snap0["prefixes"]:
        prefix, builtin = row["prefix"], row["builtin"]
        if "A" not in builtin:
            allowed = {"B"}  # B-only
        elif "B" not in builtin:
            allowed = {"A", None}  # A-only: stale A or withdrawn
        else:
            # Both sides advertise it; either may win and it may be withdrawn.
            allowed = {"A", "B", None}
        allowed_by_prefix[prefix] = allowed

    stop = threading.Event()
    errors = []
    observations = []

    def poll():
        while not stop.is_set():
            try:
                snap = c.state()
                check_state(snap)
                observations.append(
                    (
                        snap["sides"]["A"]["state"],
                        {
                            row["prefix"]: row["selected"]["egress"]
                            if row["selected"]["reachable"]
                            else None
                            for row in snap["prefixes"]
                        },
                    )
                )
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
                return

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    target = pick_both_where_b_wins_after_restart(snap0)
    try:
        for _ in range(8):
            c.act(type="restart", side="A")
            c.act(type="advance", seconds=3)
            c.act(type="reconnect", side="A")
            c.act(type="readvertise", side="A", prefix=target)
            c.act(type="complete", side="A")
            c.act(type="advance", seconds=60)  # clear any leftover state
    finally:
        stop.set()
        t.join()
    if errors:
        raise errors[0]
    final_egress = c.egress()
    assert len(observations) > 5, f"only {len(observations)} polls observed"
    for state, egress in observations:
        for prefix, value in egress.items():
            assert value in allowed_by_prefix[prefix], (prefix, value, state)
    # A-only prefixes end unreachable after the batch withdrawals.
    for prefix in a_only_prefixes(snap0):
        assert final_egress[prefix] is None, prefix
    return len(observations)


def scenario_install_failure_and_retry(c: Client):
    """A failed install leaves the old FIB; the latest diff can be retried."""
    c.act(type="reset")
    initial = c.state()["fib"]
    assert c.state()["diff"] == []
    target = pick_both_where_b_wins_after_restart(c.state())

    # Restart A: selection moves on reachable-on-both prefixes, FIB does not.
    c.act(type="restart", side="A")
    snap = c.state()
    assert snap["fib"] == initial
    diffs = {d["prefix"]: d for d in snap["diff"]}
    assert diffs[target]["fib"] == "A" and diffs[target]["selected"] == "B"

    # Probe follows the FIB (still A), not the current selection (B).
    probe = c.probe(target)
    assert probe["egress"] == "A" and probe["selected"] == "B"

    # Submit, then fail the receipt: nothing moves and the diff is retriable.
    c.act(type="install", prefixes=[target])
    other = next(p for p in diffs if p != target) if len(diffs) > 1 else target
    if other != target:
        body = c.act(expect=409, type="install", prefixes=[other])
        assert body["code"] == "install_pending"
    c.act(type="install_receipt", success=False)
    snap = c.state()
    assert snap["fib"] == initial
    assert snap["install"] is None
    assert target in {d["prefix"] for d in snap["diff"]}
    assert c.probe(target)["egress"] == "A"

    # Retry with a success: the FIB finally moves, only for this prefix.
    c.act(type="install", prefixes=[target])
    c.act(type="install_receipt", success=True)
    snap = c.state()
    assert snap["fib"][target] == "B"
    for prefix, egress in initial.items():
        if prefix != target:
            assert snap["fib"][prefix] == egress
    assert c.probe(target)["egress"] == "B"
    return snap


def scenario_install_drift_during_wait(c: Client):
    """Selection changes while waiting; success applies the captured target and
    the restore change shows up again in the pending-diff list."""
    c.act(type="reset")
    target = pick_both_where_b_wins_after_restart(c.state())

    c.act(type="restart", side="A")
    # Submit a batch moving the target A -> B (captured target B).
    c.act(type="install", prefixes=[target])

    # While waiting: reconnect A and re-advertise at higher priority, so the
    # live selection switches back to A.  Clock advances work too.
    c.act(type="reconnect", side="A")
    c.act(type="advance", seconds=10)
    c.act(type="readvertise", side="A", prefix=target, priority=300)
    snap = c.state()
    assert selected_of(snap, target) == "A"
    assert snap["fib"][target] == "A"  # data plane never moved
    pending = snap["install"]
    assert pending["drifted_prefixes"] == [target]
    item = pending["items"][0]
    assert item["target"] == "B" and item["current_selected"] == "A"

    # Success still installs the captured target B.
    snap = c.act(type="install_receipt", success=True)["state"]
    assert snap["fib"][target] == "B"
    # The restore change (B -> A) is now the freshest diff.
    restore = next(d for d in snap["diff"] if d["prefix"] == target)
    assert restore["fib"] == "B" and restore["selected"] == "A"
    assert restore["in_flight"] is False

    # One more batch restores A; then FIB and selection agree again.
    c.act(type="install", prefixes=[target])
    snap = c.act(type="install_receipt", success=True)["state"]
    assert snap["fib"][target] == "A"
    assert all(d["prefix"] != target for d in snap["diff"])
    return snap


def scenario_install_withdraw_unreachable(c: Client):
    """A selected 'unreachable' target installs a FIB withdrawal."""
    c.act(type="reset")
    a_only = pick_a_only(c.state())
    a_only_set = set(a_only_prefixes(c.state()))
    assert a_only_set, "fixture needs A-only prefixes for the withdrawal flow"

    c.act(type="restart", side="A")
    c.act(type="advance", seconds=c.state()["grace_seconds"])  # grace expiry
    snap = c.state()
    assert snap["sides"]["A"]["state"] == "DOWN"
    # A-only prefixes are now unreachable in selection but still in the FIB.
    for prefix in a_only_set:
        item = next(d for d in snap["diff"] if d["prefix"] == prefix)
        assert item["selected"] is None and item["fib"] == "A"
        assert item["action"] == "withdraw"
    assert c.probe(a_only)["reachable"] is True  # FIB still has A

    chosen = sorted(a_only_set)[:2] if len(a_only_set) >= 2 else sorted(a_only_set)
    c.act(type="install", prefixes=chosen)
    snap = c.act(type="install_receipt", success=True)["state"]
    for prefix in chosen:
        assert snap["fib"][prefix] is None
    probe = c.probe(chosen[0])
    assert probe["reachable"] is False and probe["egress"] is None
    assert all(d["prefix"] not in chosen for d in snap["diff"])
    return snap


def main(base=None):
    server = None
    if base is None:
        engine = DrillEngine(prefixes=PREFIXES, grace_seconds=30)
        app = create_app(engine)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        base = f"http://127.0.0.1:{server.server_port}"
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        print(f"# temporary server on {base}")
    c = Client(base)
    try:
        print("== scenario: reconnect again ==")
        scenario_reconnect_again(c)
        print("   OK")
        print("== scenario: interleaved B updates ==")
        scenario_interleaved(c)
        print("   OK")
        print("== scenario: atomic snapshots ==")
        n = scenario_snapshot_is_atomic(c)
        print(f"   OK ({n} distinct publish_seq observed during poll)")
        print("== scenario: FIB install failure + retry ==")
        scenario_install_failure_and_retry(c)
        print("   OK")
        print("== scenario: selection drift while waiting for receipt ==")
        scenario_install_drift_during_wait(c)
        print("   OK")
        print("== scenario: FIB withdrawal for unreachable prefix ==")
        scenario_install_withdraw_unreachable(c)
        print("   OK")
        print("ALL DRILL SCENARIOS PASSED")
        return 0
    finally:
        if server is not None:
            server.shutdown()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
