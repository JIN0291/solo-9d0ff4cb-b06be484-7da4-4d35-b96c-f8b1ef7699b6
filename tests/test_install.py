"""Engine unit tests for the FIB install workflow.

The drill separates the control plane (current selection, ``selection``) from
the data plane (the device's actual forwarding table, ``fib``).  The FIB is
seeded from the initial selection and only moves through an explicit install
batch + receipt:

* only diffs between the latest selection and the actual FIB can be installed;
* at most one batch waits for a receipt, during which advertisements and the
  clock keep working while the FIB stays untouched;
* a success applies only the batch's captured targets (including withdrawals),
  atomically; a failure leaves the FIB as it was and the diff can be retried;
* if selection switched back while a batch was in flight, the success still
  applies the captured target and the needed restore change reappears in the
  pending-diff list.

Run with: python -m pytest -q
"""

from __future__ import annotations

import pytest

from engine import ActionError, DrillEngine

A, B = "A", "B"
P1 = "203.0.113.0/24"  # A 200 vs B 100 -> A normally; B after A restart
P2 = "198.51.100.0/24"  # B 200 vs A 100 -> B
P3 = "192.0.2.0/24"  # A-only
P4 = "10.10.9.0/24"  # A-only


def make_engine(grace: int = 30) -> DrillEngine:
    return DrillEngine(
        prefixes=[
            (P1, {A: 200, B: 100}),
            (P2, {A: 100, B: 200}),
            (P3, {A: 120}),
            (P4, {A: 120}),
        ],
        grace_seconds=grace,
    )


def do(engine: DrillEngine, **action):
    return engine.apply(action)


def fib(engine: DrillEngine) -> dict:
    return dict(engine.snapshot()["fib"])


def diff_prefixes(engine: DrillEngine) -> set:
    return {item["prefix"] for item in engine.snapshot()["diff"]}


# ------------------------------------------------------------------ seeding ---
def test_fib_is_seeded_from_initial_selection_and_diff_starts_empty():
    engine = make_engine()
    snap = engine.snapshot()
    assert snap["fib"] == {P1: A, P2: B, P3: A, P4: A}
    assert snap["diff"] == []
    assert snap["install"] is None
    for row in snap["prefixes"]:
        assert row["fib"]["matches_selection"] is True
        assert row["fib"]["egress"] == row["selected"]["egress"]


# ------------------------------------------------------------- install flow ---
def test_restart_creates_diff_but_fib_keeps_forwarding():
    engine = make_engine()
    before = fib(engine)
    do(engine, type="restart", side=A)
    # Control plane moved (fresh B beats stale A); data plane did not.
    assert engine.selection[P1] == B
    assert fib(engine) == before
    diff = {item["prefix"]: item for item in engine.snapshot()["diff"]}
    assert P1 in diff
    assert diff[P1] == {
        "prefix": P1,
        "selected": B,
        "fib": A,
        "in_flight": False,
        "action": "install",
    }


def test_install_batch_captures_targets_and_waits_for_one_receipt():
    engine = make_engine()
    do(engine, type="restart", side=A)
    snap = do(engine, type="install", prefixes=[P1])
    pending = snap["install"]
    assert pending["id"] == 1
    assert [item["prefix"] for item in pending["items"]] == [P1]
    item = pending["items"][0]
    assert item["target"] == B and item["fib_before"] == A
    assert item["drifted"] is False
    # The diff entry is now flagged in flight and the FIB still shows A.
    assert fib(engine)[P1] == A
    assert all(item["in_flight"] for item in engine.snapshot()["diff"] if item["prefix"] == P1)


def test_only_one_pending_batch_allowed():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    with pytest.raises(ActionError) as err:
        do(engine, type="install", prefixes=[P3])
    assert err.value.code == "install_pending"
    assert err.value.status == 409


def test_mutations_during_wait_keep_fib_and_keep_batch_intact():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    fib_before = fib(engine)

    # Advertisements and clock keep working normally while waiting.
    do(engine, type="advertise", side=B, prefix=P2, priority=500)
    do(engine, type="advance", seconds=12)
    do(engine, type="reconnect", side=A)

    snap = engine.snapshot()
    assert fib(engine) == fib_before
    assert snap["install"] is not None
    assert snap["install"]["age"] == 12
    assert snap["install"]["submitted_at"] == 0
    # P1's captured target B is still the live selection -> no drift.
    assert snap["install"]["drifted_prefixes"] == []


def test_successful_receipt_applies_only_captured_targets_atomically():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    # Another diff appears while the batch is in flight; it must not ride along.
    do(engine, type="advance", seconds=30)  # grace expiry: A-only prefixes go None
    assert P3 in diff_prefixes(engine)

    snap = do(engine, type="install_receipt", success=True)
    assert fib(engine)[P1] == B
    # Only the batch's prefix moved; the newer diffs remain for the next batch.
    assert fib(engine)[P3] == A
    assert P3 in diff_prefixes(engine)
    assert snap["install"] is None
    assert snap["metrics"]["install_success"] == 1
    event = [e for e in snap["events"] if e["type"] == "install_success"][-1]
    assert event["install_id"] == 1
    assert event["applied"] == {P1: B}


def test_failed_receipt_keeps_old_fib_and_allows_retry_on_fresh_diff():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    fib_before = fib(engine)

    snap = do(engine, type="install_receipt", success=False)
    assert fib(engine) == fib_before
    assert fib(engine)[P1] == A
    assert snap["install"] is None
    assert P1 in diff_prefixes(engine)
    assert snap["metrics"]["install_failed"] == 1
    event = [e for e in snap["events"] if e["type"] == "install_failed"][-1]
    assert event["rejected_targets"] == {P1: B}

    # Retry against the freshest diff: now a success installs it.
    do(engine, type="install", prefixes=[P1])
    do(engine, type="install_receipt", success=True)
    assert fib(engine)[P1] == B
    assert engine.snapshot()["metrics"]["install_submitted"] == 2


def test_install_can_withdraw_when_selection_is_unreachable():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="advance", seconds=30)  # A stale routes batch-withdrawn
    assert engine.selection[P3] is None
    item = next(d for d in engine.snapshot()["diff"] if d["prefix"] == P3)
    assert item["action"] == "withdraw" and item["selected"] is None and item["fib"] == A

    do(engine, type="install", prefixes=[P3, P4])
    snap = do(engine, type="install_receipt", success=True)
    assert fib(engine)[P3] is None and fib(engine)[P4] is None
    assert P3 not in diff_prefixes(engine) and P4 not in diff_prefixes(engine)
    applied = [e for e in snap["events"] if e["type"] == "install_success"][-1]["applied"]
    assert applied == {P3: None, P4: None}


def test_probe_reads_actual_fib_and_is_read_only():
    engine = make_engine()
    do(engine, type="restart", side=A)
    # Before install the FIB still forwards P1 via A.
    result = engine.probe(P1)
    assert result["egress"] == A and result["reachable"] is True
    assert result["selected"] == B
    seq = engine.snapshot()["publish_seq"]
    engine.probe(P1)
    assert engine.snapshot()["publish_seq"] == seq  # no snapshot published

    do(engine, type="install", prefixes=[P1])
    do(engine, type="install_receipt", success=True)
    result = engine.probe(P1)
    assert result["egress"] == B

    # A-only prefix whose FIB entry was withdrawn reports unreachable.
    do(engine, type="advance", seconds=30)
    do(engine, type="install", prefixes=[P3])
    do(engine, type="install_receipt", success=True)
    result = engine.probe(P3)
    assert result == {
        "prefix": P3,
        "egress": None,
        "reachable": False,
        "selected": None,
        "fib": engine.snapshot()["fib"],
        "now": 30,
    }


# ------------------------------------------------------------ drift / restore ---
def test_selection_switching_back_during_wait_is_flagged_and_restore_diff_returns():
    engine = make_engine()
    do(engine, type="restart", side=A)  # P1 selection A -> B; FIB stays A
    do(engine, type="install", prefixes=[P1])  # captured target B

    # While waiting, A comes back with a higher-priority fresh advertisement.
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix=P1, priority=300)
    assert engine.selection[P1] == A
    assert fib(engine)[P1] == A  # data plane never moved

    snap = engine.snapshot()
    item = snap["install"]["items"][0]
    assert item["drifted"] is True
    assert item["current_selected"] == A and item["target"] == B
    assert snap["install"]["drifted_prefixes"] == [P1]

    # The success still applies the *captured* target (B), not the live one.
    snap = do(engine, type="install_receipt", success=True)
    assert fib(engine)[P1] == B
    # The change needed to restore the (now-current) egress A is listed again.
    restore = next(d for d in snap["diff"] if d["prefix"] == P1)
    assert restore == {
        "prefix": P1,
        "selected": A,
        "fib": B,
        "in_flight": False,
        "action": "install",
    }

    # A second batch then restores A.
    do(engine, type="install", prefixes=[P1])
    do(engine, type="install_receipt", success=True)
    assert fib(engine)[P1] == A
    assert P1 not in diff_prefixes(engine)


def test_inflight_prefix_stays_listed_when_selection_switches_back_to_fib():
    """While waiting, selection may re-converge with the current FIB egress.

    The batch is still going to move the FIB on success, so its prefix must
    not vanish from the pending-diff list; it is flagged as in-flight and the
    restore change appears normally once the receipt resolves.
    """
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix=P1, priority=300)
    # Selection is back to A and the FIB is still A, but the batch targets B.
    assert engine.selection[P1] == A and fib(engine)[P1] == A
    row = next(d for d in engine.snapshot()["diff"] if d["prefix"] == P1)
    assert row["in_flight"] is True
    assert row["action"] == "in_flight"

    snap = do(engine, type="install_receipt", success=True)
    row = next(d for d in snap["diff"] if d["prefix"] == P1)
    assert row["in_flight"] is False and row["fib"] == B and row["selected"] == A


def test_failed_receipt_after_drift_keeps_fib_and_lists_latest_diff():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix=P1, priority=300)
    do(engine, type="install_receipt", success=False)
    # FIB never moved; the latest diff asks for A directly.
    assert fib(engine)[P1] == A
    assert P1 not in diff_prefixes(engine)


# --------------------------------------------------------------- validation ---
@pytest.mark.parametrize(
    "action,code",
    [
        ({"type": "install"}, "bad_prefixes"),
        ({"type": "install", "prefixes": []}, "bad_prefixes"),
        ({"type": "install", "prefixes": "nope"}, "bad_prefixes"),
        ({"type": "install", "prefixes": [9]}, "bad_prefix"),
        ({"type": "install", "prefixes": ["8.8.8.0/24"]}, "bad_prefix"),
        ({"type": "install_receipt"}, "no_pending_install"),
        ({"type": "install_receipt", "success": "yes"}, "no_pending_install"),
    ],
)
def test_invalid_install_actions(action, code):
    engine = make_engine()
    with pytest.raises(ActionError) as err:
        engine.apply(action)
    assert err.value.code == code


def test_bad_success_type_while_pending_does_not_resolve_batch():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    with pytest.raises(ActionError) as err:
        do(engine, type="install_receipt", success="true")
    assert err.value.code == "bad_success"
    assert engine.snapshot()["install"] is not None


def test_install_without_diff_is_rejected_and_skips_are_reported():
    engine = make_engine()
    with pytest.raises(ActionError) as err:
        do(engine, type="install", prefixes=[P2])  # FIB already equals selection
    assert err.value.code == "no_diff"

    # A mixed batch drops no-diff prefixes and installs the real diff; if every
    # prefix was a no-op the whole submit is refused.
    do(engine, type="restart", side=A)
    snap = do(engine, type="install", prefixes=[P1, P2, P1])  # P2 no-op, P1 duplicated
    assert [it["prefix"] for it in snap["install"]["items"]] == [P1]
    event = [e for e in snap["events"] if e["type"] == "install_submit"][-1]
    assert event["skipped"] == [P2]


def test_reset_clears_pending_batch_and_reseeds_fib_from_selection():
    engine = make_engine()
    do(engine, type="restart", side=A)
    do(engine, type="install", prefixes=[P1])
    snap = do(engine, type="reset")
    assert snap["install"] is None
    assert snap["diff"] == []
    assert snap["fib"] == {row["prefix"]: row["selected"]["egress"] for row in snap["prefixes"]}
    assert snap["metrics"]["install_submitted"] == 0
    assert snap["metrics"]["install_success"] == 0
    assert snap["metrics"]["install_failed"] == 0
    # A fresh batch can be submitted again.
    do(engine, type="restart", side=A)
    assert do(engine, type="install", prefixes=[P1])["install"]["id"] == 1


def test_probe_rejects_unknown_prefix():
    engine = make_engine()
    with pytest.raises(ActionError) as err:
        engine.probe("8.8.8.0/24")
    assert err.value.code == "bad_prefix"
