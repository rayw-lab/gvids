"""A machine-wide hold stops every send at all three gates; a refusal hook runs inside the refusal's own
transaction. The published gvids never sets the hold itself; these pin the hooks an extension relies on."""
from __future__ import annotations

import asyncio

import pytest

from gvids import admission, errors
from gvids.store import Store
from test_cli import cli_fake  # noqa: F401  (the fixture that replaces every Google call)


def _held(st: Store) -> None:
    st.set_hold(admission.MACHINE_HOLD, 3600, "test hold")


def test_gate_stops_on_machine_hold():
    st = Store()
    _held(st)
    with pytest.raises(errors.GvidsError) as e:
        admission.gate(st, "default")
    assert e.value.code == "machine.held" and e.value.exit_code == 43


def test_reserve_stops_on_machine_hold_but_hold_rows_still_write():
    st = Store()
    _held(st)
    kw = dict(profile="default", kind="image", feature=None, params={}, doc_id=None, quota_before=None)
    with pytest.raises(errors.GvidsError) as e:
        st.reserve(input_key="k1", **kw)
    assert e.value.code == "machine.held"
    assert st.reserve(input_key="k2", hold=True, **kw)  # something that may already have gone is still recorded


def test_send_slot_stops_on_machine_hold():
    st = Store()
    _held(st)

    async def go():
        async with admission.admitted(st, "default"):
            pass
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(go())
    assert e.value.code == "machine.held"


def test_cooling_shows_machine_hold():
    st = Store()
    assert "machine_hold" not in admission.cooling_status(st, "default")
    _held(st)
    assert admission.cooling_status(st, "default")["machine_hold"] == "test hold"


def test_refusal_hook_runs_in_the_same_transaction(monkeypatch):
    seen = []

    def hook(conn, profile, now, repeat):
        seen.append((profile, repeat))
        conn.execute("INSERT INTO holds(name, until, why) VALUES(?,?,?)", (admission.MACHINE_HOLD, now + 60, "hook"))
        return {"hooked": True}
    monkeypatch.setattr(admission, "ON_REFUSAL", [hook])
    st = Store()
    r = admission.record_refusal(st, "default", "429")
    assert r["hooked"] is True and seen == [("default", False)]
    assert st.hold(admission.MACHINE_HOLD)["why"] == "hook"


def test_reserve_puts_the_machine_hold_before_a_cooldown():
    st = Store()
    st.admission_update("default", cooldown_until=9e18)
    _held(st)
    kw = dict(profile="default", kind="image", feature=None, params={}, doc_id=None, quota_before=None)
    with pytest.raises(errors.GvidsError) as e:
        st.reserve(input_key="k", **kw)
    assert e.value.code == "machine.held"


def test_a_failing_hook_keeps_the_cooldown(monkeypatch):
    def bad(conn, profile, now, repeat):
        conn.execute("INSERT INTO holds(name, until, why) VALUES('machine', ?, 'half')", (now + 60,))
        raise RuntimeError("boom")
    monkeypatch.setattr(admission, "ON_REFUSAL", [bad])
    st = Store()
    r = admission.record_refusal(st, "default", "429")
    assert r["hook_errors"] and st.admission_row("default")["refusals"] == 1
    assert st.hold(admission.MACHINE_HOLD) is None  # the hook's half-write is undone, the cooldown is not


def test_batch_stops_with_43_and_no_batch_hold_when_the_hold_lands_mid_batch(cli_fake, tmp_path, monkeypatch):
    """The hold commits between the batch's first gate and its reserve (a refusal elsewhere tripped it)."""
    import json as _json

    from click.testing import CliRunner

    from gvids import cli
    m = tmp_path / "b.jsonl"
    m.write_text('{"id":"a","kind":"narration","text":"x"}\n{"id":"b","kind":"narration","text":"y"}\n')
    real_gate = admission.gate
    calls = {"n": 0}

    def gate_then_trip(store, profile):
        real_gate(store, profile)
        calls["n"] += 1
        if calls["n"] == 1:
            store.admission_update(profile, cooldown_until=9e18)
            store.set_hold(admission.MACHINE_HOLD, 3600, "tripped elsewhere")
    monkeypatch.setattr(admission, "gate", gate_then_trip)
    r = CliRunner().invoke(cli.main, ["--json", "batch", str(m), "--yes"])
    out = _json.loads(r.output)
    assert r.exit_code == 43 and out["stopped"] == "machine.held"
    assert [i.get("error") for i in out["items"]] == [None, "machine.held"]  # stops at the item that hit it
    assert not [h for h in Store().conn.execute("SELECT name FROM holds") if h[0].startswith("batch:")]


@pytest.mark.parametrize("charged,word", [(4, "yes"), (None, "unknown"), (0, "no")])
def test_fetch_hold_keeps_what_the_ledger_knows_of_the_charge(monkeypatch, charged, word):
    import json as _json

    from click.testing import CliRunner

    from gvids import cli

    class NoSession:
        def __init__(self, *a, **k):
            raise AssertionError("a browser was opened")
    monkeypatch.setattr(cli, "Session", NoSession)
    st = Store()
    aid = st.reserve(profile="p", kind="omni_t2v", feature=36, input_key="k", params={}, doc_id=None, quota_before=None)
    st.finish(aid, "fetch_pending", url="op:fake", charged=charged)
    _held(st)
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "fetch", aid])
    out = _json.loads(r.output)
    assert r.exit_code == 43 and out["charged"] == word
    assert Store().attempt(aid)["url"] == "op:fake"  # the handle stays


def test_fetch_reports_the_hold_before_any_browser(monkeypatch):
    import json as _json

    from click.testing import CliRunner

    from gvids import cli
    st = Store()
    aid = st.reserve(profile="nobody", kind="omni_t2v", feature=36, input_key="k", params={}, doc_id=None,
                     quota_before=None)
    st.finish(aid, "fetch_pending", url="op:fake")
    _held(st)
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "fetch", aid])
    assert r.exit_code == 43 and _json.loads(r.output)["detail"]["attempt"] == aid
