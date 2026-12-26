"""The wallet: grants, caps, the record, purposes and pages, on invented data."""

import contextlib
import json
import warnings
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from tokwallet import Refused, Spent, Wallet, callable_source
from tokwallet.sources import Source

PROMPT_MARK = "PROMPT-MARK-7f3a"  # must never reach the record or an error


def at(day=18, hour=10):
    return lambda: datetime(2026, 12, day, hour, tzinfo=timezone.utc)


def kinds(calls=None, cost=0.01, fail=None):
    def make(sid, **kw):
        def fn(request):
            if calls is not None:
                calls.append(request)
            if fail:
                raise fail
            return Spent(
                text=f"answer to {len(request.prompt)} chars",
                source=sid,
                model=request.model,
                input_tokens=10,
                output_tokens=3,
                cost=cost,
                unit=kw.get("unit", "usd"),
            )

        return callable_source(
            sid,
            fn,
            models=kw.get("models", ("small", "large")),
            unit=kw.get("unit", "usd"),
            purposes=kw.get("purposes", ("personal", "work", "client")),
            pages=kw.get("pages", True),
            kind=kw.get("kind", "key"),
        )

    return {"stub": make}


def config(**grant):
    # the stub counts in dollars, so every grant on it needs a usd cap (here one never reached)
    g = {"sources": ["a"], "caps": [{"calls": 3, "per": "day"}, {"usd": 100, "per": "month"}], **grant}
    return {
        "sources": {"a": {"kind": "stub"}, "b": {"kind": "stub", "models": ["other"]}},
        "grants": {"digest": g},
    }


def test_spend_answers_and_records_without_the_prompt():
    ledger = {}
    w = Wallet(config(), kinds=kinds(), ledger=ledger, now=at())
    spent = w.spend("digest", f"Summarise {PROMPT_MARK}")
    assert spent.text.startswith("answer") and spent.source == "a" and spent.model == "small"
    (entry,) = ledger.values()
    assert entry["status"] == "done" and entry["principal"] == "digest" and entry["model"] == "small"
    assert entry["input_tokens"] == 10 and entry["cost_usd"] == pytest.approx(0.01)
    assert PROMPT_MARK not in json.dumps(ledger) and "answer" not in json.dumps(ledger)


def test_a_calls_cap_refuses_with_rate_limit_and_resets_next_period():
    ledger = {}
    w = Wallet(config(), kinds=kinds(), ledger=ledger, now=at())
    for _ in range(3):
        w.spend("digest", "x")
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "rate_limit" and len(ledger) == 3
    tomorrow = Wallet(config(), kinds=kinds(), ledger=ledger, now=at(day=19))
    assert tomorrow.spend("digest", "x").text


def test_a_usd_cap_refuses_with_no_credit():
    w = Wallet(config(caps=[{"usd": 0.025, "per": "month"}]), kinds=kinds(cost=0.01), ledger={}, now=at())
    w.spend("digest", "x"), w.spend("digest", "x"), w.spend("digest", "x")
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


def test_status_reports_each_cap():
    w = Wallet(
        config(caps=[{"calls": 3, "per": "day"}, {"usd": 1, "per": "month"}]),
        kinds=kinds(),
        ledger={},
        now=at(),
    )
    w.spend("digest", "x")
    caps = w.status("digest")["digest"]["caps"]
    assert caps[0] == {
        "per": "day",
        "unit": "calls",
        "used": 1,
        "limit": 3,
        "resets_at": "2026-12-19T00:00:00+00:00",
    }
    assert caps[1]["unit"] == "usd" and caps[1]["used"] == pytest.approx(0.01)
    assert caps[1]["resets_at"] == "2027-01-01T00:00:00+00:00"


@pytest.mark.parametrize(
    "who,kw,code",
    [
        ("nobody", {}, "no_source"),
        ("digest", {"source": "b"}, "no_source"),  # a source the grant does not name
        ("digest", {"model": "huge"}, "model"),  # a model neither grant nor source allows
    ],
)
def test_refusals_before_anything_is_spent(who, kw, code):
    calls, ledger = [], {}
    w = Wallet(config(), kinds=kinds(calls), ledger=ledger, now=at())
    with pytest.raises(Refused) as e:
        w.spend(who, "x", **kw)
    assert e.value.code == code and not calls and not ledger


def test_grant_order_and_models_list():
    calls = []
    w = Wallet(config(sources=["b", "a"], models=["large"]), kinds=kinds(calls), ledger={}, now=at())
    assert w.spend("digest", "x").source == "b" and calls[-1].model == "large"


def test_a_source_that_fails_is_recorded_and_its_words_are_not_passed_on():
    ledger = {}
    w = Wallet(
        config(), kinds=kinds(fail=RuntimeError(f"server said {PROMPT_MARK}")), ledger=ledger, now=at()
    )
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "failed" and PROMPT_MARK not in str(e.value) and PROMPT_MARK not in e.value.detail
    (entry,) = ledger.values()
    assert entry["status"] == "error"


def test_purpose_a_source_does_not_serve_is_refused():
    cfg = config(purpose="client")
    cfg["sources"]["a"]["purposes"] = ["personal", "work"]
    with pytest.raises(Refused) as e:
        Wallet(cfg, kinds=kinds(), ledger={}, now=at()).spend("digest", "x")
    assert e.value.code == "no_source"


def test_pages_only_from_their_origin_and_only_on_sources_that_allow_pages():
    cfg = config(origins=["https://recipes.example.org"])
    w = Wallet(cfg, kinds=kinds(), ledger={}, now=at())
    assert w.consumer_for_origin("https://recipes.example.org") == "digest"
    assert w.spend("digest", "x", origin="https://recipes.example.org").text
    with pytest.raises(Refused):
        w.spend("digest", "x", origin="https://evil.example.net")
    cfg["sources"]["a"]["pages"] = False
    with pytest.raises(Refused) as e:
        Wallet(cfg, kinds=kinds(), ledger={}, now=at()).spend(
            "digest", "x", origin="https://recipes.example.org"
        )
    assert e.value.code == "no_source"


@pytest.mark.parametrize(
    "grant,words",
    [
        ({"caps": []}, "no cap"),
        ({"sources": ["ghost"]}, "does not define"),
        ({"origins": ["https://a.example.org/path"]}, "no path"),
        ({"purpose": "fun"}, "purpose"),
        ({"spend_all": True}, "unknown fields"),
    ],
)
def test_the_file_is_checked_when_read(grant, words):
    with pytest.raises(ValueError, match=words):
        Wallet(config(**grant), kinds=kinds(), ledger={}, now=at())


def test_an_origin_granted_twice_is_refused():
    cfg = config(origins=["https://a.example.org"])
    cfg["grants"]["other"] = {
        "sources": ["a"],
        "caps": [{"calls": 1, "per": "day"}, {"usd": 100, "per": "month"}],
        "origins": ["https://a.example.org"],
    }
    with pytest.raises(ValueError, match="both"):
        Wallet(cfg, kinds=kinds(), ledger={}, now=at())


def test_editing_the_file_is_the_kill_switch(tmp_path):
    path = tmp_path / "wallet.json"
    path.write_text(json.dumps(config()))
    w = Wallet(path, kinds=kinds(), ledger={}, now=at())
    assert w.spend("digest", "x").text
    cfg = config(off=True)
    path.write_text(json.dumps(cfg) + "\n")  # a different size: seen even within one mtime tick
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_source"


def test_completer_has_the_complete_contract_and_counts():
    w = Wallet(config(), kinds=kinds(), ledger={}, now=at())
    complete = w.completer("digest", model="large")
    assert complete(system="be brief", user="hello").startswith("answer")
    assert complete.usage["calls"] == 1 and complete.usage["output_tokens"] == 3
    assert "consumer=digest" in complete.settings and complete.model == "large"


def test_the_default_ledger_and_its_lock_live_under_the_data_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    w = Wallet(config(), kinds=kinds(), now=at())
    w.spend("digest", "x")
    assert (tmp_path / ".local/share/tokwallet/ledger.lock").exists()
    assert list((tmp_path / ".local/share/tokwallet/ledger/digest/2026-12").iterdir())


def test_a_grant_on_a_dollar_source_without_a_dollar_cap_is_refused():
    with pytest.raises(ValueError, match="usd cap"):
        Wallet(config(caps=[{"calls": 3, "per": "day"}]), kinds=kinds(), ledger={}, now=at())
    plan = config(caps=[{"calls": 3, "per": "day"}])  # a plan (unit none) needs no dollar cap
    Wallet(
        plan, kinds={"stub": lambda sid, **kw: kinds()["stub"](sid, unit="none", **kw)}, ledger={}, now=at()
    )


def test_a_failing_source_leaves_no_chained_exception():
    w = Wallet(config(), kinds=kinds(fail=RuntimeError(f"server said {PROMPT_MARK}")), ledger={}, now=at())
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.__context__ is None and e.value.__cause__ is None


# --- caps that nothing can reach ---------------------------------------------------


def _credits(caps):
    cfg = config(caps=caps)
    kinds_ = {"stub": lambda sid, **kw: kinds()["stub"](sid, unit="credits", **kw)}
    return cfg, {"kinds": kinds_, "ledger": {}, "now": at()}


def test_a_usd_cap_alone_on_credits_is_refused():
    cfg, kw = _credits([{"usd": 5, "per": "month"}])
    with pytest.raises(ValueError, match="'a' is counted in credits.*calls cap"):
        Wallet(cfg, **kw)


def test_a_calls_cap_on_credits_is_enough():
    cfg, kw = _credits([{"usd": 5, "per": "month"}, {"calls": 1, "per": "day"}])
    w = Wallet(cfg, **kw)
    w.spend("digest", "x")
    with pytest.raises(Refused):
        w.spend("digest", "x")


def test_a_stored_grant_with_such_a_cap_still_loads_with_a_warning(tmp_path):
    cfg, kw = _credits([{"usd": 5, "per": "month"}])
    path = tmp_path / "wallet.json"
    path.write_text(json.dumps(cfg))
    with pytest.warns(UserWarning, match="counted in credits"):
        w = Wallet(path, **kw)
    assert w.spend("digest", "x").text


def test_a_dollar_call_of_unknown_cost_says_so():
    ledger = {}
    plain = {"stub": lambda sid, **kw: callable_source(sid, lambda r: "text", models=("small",))}
    w = Wallet(config(), kinds=plain, ledger=ledger, now=at())
    with pytest.warns(UserWarning, match="usd caps of 'digest' do not count it"):
        w.spend("digest", "x")
    (entry,) = ledger.values()
    assert entry["cost_unknown"] is True and entry["cost_usd"] == 0.0


def test_a_dollar_call_of_unknown_cost_keeps_its_estimate():
    ledger = {}
    source = Source("a", lambda r: Spent(text="text"), estimate=lambda r: 0.4)
    cfg = config(caps=[{"usd": 1, "per": "month"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    w.spend("digest", "x")
    w.spend("digest", "x")
    assert [e["cost_usd"] for e in ledger.values()] == [0.4, 0.4]
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


def test_the_answer_is_kept_where_warnings_are_errors():
    ledger = {}
    plain = {"stub": lambda sid, **kw: callable_source(sid, lambda r: "text", models=("small",))}
    w = Wallet(config(), kinds=plain, ledger=ledger, now=at())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert w.spend("digest", "x").text == "text"
    assert [e["status"] for e in ledger.values()] == ["done"]


@pytest.mark.parametrize("calls_cap", [True, False])
def test_a_free_source_needs_a_calls_cap_to_be_limited(calls_cap):
    def free(sid, **kw):
        return callable_source(sid, lambda r: "t", unit="none", models=("small",))

    caps = [{"usd": 1, "per": "month"}] + [{"calls": 9, "per": "day"}] * calls_cap
    w = Wallet(config(caps=caps), kinds={"stub": free}, ledger={}, now=at())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        w.spend("digest", "x")
    assert len(caught) == (0 if calls_cap else 1)


def test_a_refusal_of_unknown_cost_keeps_its_estimate():
    def call(request):
        raise Refused("declined", spent=Spent(text=""))

    ledger = {}
    source = Source("a", call, estimate=lambda r: 0.4)
    cfg = config(caps=[{"usd": 1, "per": "month"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    with pytest.raises(Refused):
        w.spend("digest", "x")
    (entry,) = ledger.values()
    assert entry["cost_usd"] == 0.4 and entry["cost_unknown"] is True


def test_a_grant_that_is_off_is_not_refused():
    cfg, kw = _credits([{"usd": 5, "per": "month"}])
    cfg["grants"]["digest"]["off"] = True
    Wallet(cfg, **kw)


# --- dollar calls whose cost is never known -----------------------------------------


def _unpriced(*, caps, ledger, fn=lambda r: "text"):
    plain = {"stub": lambda sid, **kw: callable_source(sid, fn, models=("small",))}
    return Wallet(config(caps=caps), kinds=plain, ledger=ledger, now=at())


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
def test_a_dollar_call_of_unknown_cost_uses_up_the_dollar_caps():
    ledger = {}
    caps = [{"usd": 5, "per": "month"}, {"usd": 1, "per": "day"}]
    assert _unpriced(caps=caps, ledger=ledger).spend("digest", "x").text == "text"
    w = _unpriced(caps=caps, ledger=ledger)  # as another process, on the same record
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit" and len(ledger) == 1
    assert all(c["used"] >= c["limit"] for c in w.status("digest")["digest"]["caps"])
    (entry,) = ledger.values()
    assert entry["cost"] is None and entry["cost_usd"] == 0.0  # the record invents no cost


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
def test_a_calls_cap_lets_calls_of_unknown_cost_go_on():
    ledger, usd = {}, {"usd": 5, "per": "month"}
    _unpriced(caps=[usd], ledger=ledger).spend("digest", "x")
    w = _unpriced(caps=[usd, {"calls": 2, "per": "day"}], ledger=ledger)  # the owner adds one
    assert w.spend("digest", "x").text == "text"
    assert w.status("digest")["digest"]["caps"][0]["used"] == 0
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "rate_limit"


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
@pytest.mark.parametrize("cost", [float("nan"), float("inf"), -3.0, "a lot"])
def test_a_cost_that_is_not_an_amount_is_an_unknown_one(cost):
    ledger = {}
    w = _unpriced(
        caps=[{"usd": 5, "per": "month"}], ledger=ledger, fn=lambda r: Spent(text="text", cost=cost)
    )
    assert w.spend("digest", "x").text == "text"
    (entry,) = ledger.values()
    assert entry["status"] == "done" and entry["cost_unknown"] is True and entry["cost_usd"] == 0.0
    with pytest.raises(Refused):
        w.spend("digest", "x")


def test_a_known_cost_is_counted_as_before():
    w = _unpriced(caps=[{"usd": 1, "per": "month"}], ledger={}, fn=lambda r: Spent(text="t", cost=0.4))
    for _ in range(3):
        w.spend("digest", "x")
    with pytest.raises(Refused):
        w.spend("digest", "x")


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
@pytest.mark.parametrize("estimate", [None, lambda r: 0.0])
@pytest.mark.parametrize("month_cap", [5, float("inf")])
def test_no_cap_beside_it_keeps_a_dollar_cap_from_counting(estimate, month_cap):
    source = Source("a", lambda r: Spent(text="text"), estimate=estimate)
    cfg = config(caps=[{"usd": month_cap, "per": "month"}, {"usd": 1, "per": "day"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger={}, now=at())
    w.spend("digest", "x")
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


def test_a_refusal_that_was_billed_at_an_unknown_cost_uses_up_the_dollar_caps():
    def declined(request):
        raise Refused("declined", spent=Spent(text=""))

    w = _unpriced(caps=[{"usd": 5, "per": "month"}], ledger={}, fn=declined)
    with pytest.warns(UserWarning, match="count as reached"), pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "declined"
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


@pytest.mark.parametrize("unit,unknown", [("usd", True), ("none", None)])
def test_a_dollar_call_that_raised_is_recorded_as_of_unknown_cost(unit, unknown):
    ledger = {}
    source = Source("a", lambda r: {}["answer"], unit=unit)
    w = Wallet(config(), kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    with pytest.raises(Refused):
        w.spend("digest", "x")
    (entry,) = ledger.values()
    assert entry["status"] == "error" and entry.get("cost_unknown") is unknown


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
def test_the_answer_carries_only_a_cost_that_is_an_amount():
    w = _unpriced(
        caps=[{"usd": 5, "per": "month"}], ledger={}, fn=lambda r: Spent(text="t", cost=float("nan"))
    )
    assert w.spend("digest", "x").cost is None


class _Answer:
    """An answer with the attributes of a Spent that is not one."""

    text, cost = "text", 2.0


class _OwnSpent(Spent):
    def __init__(self, text):
        super().__init__(text=text, cost=2.0)


@pytest.mark.parametrize("answer", [_Answer(), _OwnSpent("text")])
def test_an_answer_like_a_spent_is_counted(answer):
    ledger = {}
    source = Source("a", lambda r: answer)
    cfg = config(caps=[{"usd": 5, "per": "month"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    assert [w.spend("digest", "x").cost for _ in range(3)] == [2.0, 2.0, 2.0]
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"
    assert [r["status"] for r in ledger.values()] == ["done"] * 3


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
@pytest.mark.parametrize("answer", ["text", None, {"text": "t"}])
def test_an_answer_of_another_type_is_of_unknown_cost(answer):
    source = Source("a", lambda r: answer)
    cfg = config(caps=[{"usd": 5, "per": "month"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger={}, now=at())
    assert w.spend("digest", "x").text == str(answer)
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


@pytest.mark.filterwarnings("ignore:source 'a' did not say")
@pytest.mark.parametrize("estimate", [float("nan"), -1.0])
def test_an_estimate_that_is_not_an_amount_is_none(estimate):
    ledger = {}
    source = Source("a", lambda r: Spent(text="text"), estimate=lambda r: estimate)
    cfg = config(caps=[{"usd": 5, "per": "month"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    w.spend("digest", "x")
    assert [r["cost_usd"] for r in ledger.values()] == [0.0]
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


def test_an_endless_estimate_is_refused_before_the_call():
    called = []
    source = Source("a", called.append, estimate=lambda r: float("inf"))
    cfg = config(caps=[{"usd": 5, "per": "month"}])
    with pytest.raises(Refused) as e:
        Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger={}, now=at()).spend("digest", "x")
    assert e.value.code == "no_credit" and not called


@pytest.mark.parametrize("cost", [None, float("nan")])
@pytest.mark.parametrize("refuses", [True, False])
def test_a_warning_that_cannot_be_shown_changes_nothing(monkeypatch, refuses, cost):
    def call(request):
        if refuses:
            raise Refused("declined", spent=Spent(text="", cost=cost))
        return Spent(text="text", cost=cost)

    def broken(*args, **kwargs):
        raise RuntimeError("no place to show it")

    monkeypatch.setattr(warnings, "showwarning", broken)
    warnings.simplefilter("always")
    ledger = {}
    w = _unpriced(caps=[{"usd": 5, "per": "month"}], ledger=ledger, fn=call)
    if refuses:
        with pytest.raises(Refused) as e:
            w.spend("digest", "x")
        assert e.value.code == "declined"
    else:
        assert w.spend("digest", "x").text == "text"
    assert [r["status"] for r in ledger.values()] == ["refused" if refuses else "done"]
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit"


def test_a_free_call_without_a_cost_is_recorded_so_and_goes_on():
    ledger = {}
    source = Source("a", lambda r: Spent(text="text", unit="none"), unit="none")
    cfg = config(caps=[{"usd": 5, "per": "month"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    for _ in range(2):
        with pytest.warns(UserWarning) as said:
            w.spend("digest", "x")
        assert "count as reached" not in str(said[0].message)
    assert [r["cost_unknown"] for r in ledger.values()] == [True, True]


def _down(request):
    raise TimeoutError


def _refused_code(wallet):
    with pytest.raises(Refused) as e:
        wallet.spend("digest", "x")
    return e.value.code


def _maybe_billed(request):
    raise Refused("busy", maybe_billed=True)


class _Unreadable(Refused):
    """A refusal that was billed, but whose ``spent`` cannot be read."""

    spent = property(lambda self: {}["spent"], lambda self, value: None)


def _unreadable(request):
    raise _Unreadable("declined")


@pytest.mark.parametrize("fn,code", [(_down, "failed"), (_maybe_billed, "busy"), (_unreadable, "declined")])
def test_three_failed_calls_of_unknown_cost_stop_the_smallest_dollar_cap(fn, code):
    ledger = {}
    caps = [{"usd": 5, "per": "month"}, {"usd": 0.7, "per": "day"}]
    w = _unpriced(caps=caps, ledger=ledger, fn=fn)
    assert [_refused_code(w) for _ in range(4)] == [code] * 3 + ["no_credit"]
    assert len(ledger) == 3 and all(r["cost_usd"] == 0.0 for r in ledger.values())
    assert {r["status"] for r in ledger.values()} == {"error" if fn is _down else "refused"}
    month, day = w.status("digest")["digest"]["caps"]
    assert day["used"] >= day["limit"] and month["used"] < month["limit"]
    w.now = at(day=19)
    assert _refused_code(w) == code  # the day is over


def test_a_calls_cap_lets_failed_calls_go_on():
    caps = [{"usd": 5, "per": "month"}, {"calls": 5, "per": "day"}]
    w = _unpriced(caps=caps, ledger={}, fn=_down)
    assert [_refused_code(w) for _ in range(6)] == ["failed"] * 5 + ["rate_limit"]


def test_a_refusal_that_was_not_billed_counts_for_nothing():
    def fn(request):
        raise Refused("busy")

    w = _unpriced(caps=[{"usd": 5, "per": "month"}], ledger={}, fn=fn)
    assert {_refused_code(w) for _ in range(9)} == {"busy"}
    assert w.status("digest")["digest"]["caps"][0]["used"] == 0


@pytest.mark.parametrize("caps,inside", [([], 3), ([{"calls": 5, "per": "day"}], 5)])
def test_calls_without_an_estimate_that_run_side_by_side(caps, inside):
    """Each call starts the next one before it answers, so all of them run at once."""
    ledger, running = {}, []

    def nested(request):
        running.append(request)
        with contextlib.suppress(Refused):
            w.spend("digest", "x")
        return Spent(text="t", cost=0.01)

    w = _unpriced(caps=[{"usd": 1, "per": "month"}, *caps], ledger=ledger, fn=nested)
    w.spend("digest", "x")
    assert len(running) == len(ledger) == inside
    # once answered, they count for what they cost
    assert w.status("digest")["digest"]["caps"][0]["used"] == pytest.approx(0.01 * inside)


class _JsonRows(dict):
    """A store that, like files of JSON, takes only what JSON can write."""

    def __setitem__(self, key, row):
        super().__setitem__(key, json.loads(json.dumps(row, allow_nan=False)))


@pytest.mark.parametrize(
    "tokens,kept", [(Decimal(7), 7), (7.0, 7), (None, 0), (float("nan"), 0), (-1, 0), ("many", 0)]
)
def test_token_counts_are_recorded_as_whole_numbers(tokens, kept):
    answer = Spent(text="t", cost=0.01, input_tokens=tokens, output_tokens=tokens)
    ledger = _JsonRows()
    spent = _unpriced(caps=[{"usd": 1, "per": "day"}], ledger=ledger, fn=lambda r: answer).spend(
        "digest", "x"
    )
    (entry,) = ledger.values()
    for found in (spent.input_tokens, spent.output_tokens, entry["input_tokens"], entry["output_tokens"]):
        assert found == kept and type(found) is int
    assert entry["status"] == "done"


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("unit,estimate", [("usd", 0.25), ("none", None), ("credits", None)])
def test_only_dollar_calls_without_an_estimate_stand_for_a_share(unit, estimate, fails):
    ledger, during = {}, []

    def fn(request):
        during.extend(dict(row) for row in ledger.values())
        if fails:
            raise TimeoutError
        return Spent(text="t", cost=0.1, unit=unit)

    source = Source("a", fn, unit=unit, estimate=estimate and (lambda r: estimate))
    caps = [{"usd": 1, "per": "day"}, {"calls": 9, "per": "day"}]
    w = Wallet(config(caps=caps), kinds=kinds(), sources={"a": source}, ledger=ledger, now=at())
    with contextlib.suppress(Refused):
        w.spend("digest", "x")
    for row in (*during, *ledger.values()):
        assert "cost_is_lower_bound" not in row and "proposed_cost_usd" not in row
    assert during[0]["cost_usd"] == (estimate or 0.0)


@pytest.mark.parametrize("usd", [0.21, 0.7, 1, 5])  # a third of 0.21, three times, falls short of it
@pytest.mark.parametrize("estimate", [None, lambda r: 0.0])
def test_three_shares_reach_the_cap(usd, estimate):
    source = Source("a", _down, estimate=estimate)
    cfg = config(caps=[{"usd": usd, "per": "day"}])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger={}, now=at())
    assert [_refused_code(w) for _ in range(4)] == ["failed"] * 3 + ["no_credit"]
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert "cost is not known" in e.value.detail  # nothing is known to be spent


def test_a_cap_reached_by_known_costs_says_nothing_of_unknown_ones():
    w = _unpriced(caps=[{"usd": 1, "per": "day"}], ledger={}, fn=lambda r: Spent(text="t", cost=1.0))
    w.spend("digest", "x")
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit" and "not known" not in e.value.detail


@pytest.mark.parametrize("calls_cap", [[], [{"calls": 9, "per": "day"}]])
@pytest.mark.parametrize("estimate,before", [(1.5, 0), (0.6, 1)])
def test_a_call_refused_for_its_estimate_says_nothing_of_unknown_costs(estimate, before, calls_cap):
    source = Source("a", lambda r: Spent(text="t", cost=0.6), estimate=lambda r: estimate)
    cfg = config(caps=[{"usd": 1, "per": "day"}, *calls_cap])
    w = Wallet(cfg, kinds=kinds(), sources={"a": source}, ledger={}, now=at())
    for _ in range(before):
        w.spend("digest", "x")
    with pytest.raises(Refused) as e:
        w.spend("digest", "x")
    assert e.value.code == "no_credit" and "not known" not in e.value.detail


@pytest.mark.parametrize("refuses", [False, True])
def test_a_model_name_of_another_type_is_recorded_as_text(refuses):
    class Name:
        def __str__(self):
            return "small-2"

    answer, ledger = Spent(text="t", cost=0.2, model=Name()), _JsonRows()

    def fn(request):
        if refuses:
            raise Refused("declined", spent=answer)
        return answer

    with contextlib.suppress(Refused):
        _unpriced(caps=[{"usd": 1, "per": "day"}], ledger=ledger, fn=fn).spend("digest", "x")
    (row,) = ledger.values()
    assert row["model"] == "small-2" and row["cost_usd"] == 0.2
    assert row["status"] == ("refused" if refuses else "done")


def test_a_refusal_without_a_code_of_its_own_is_recorded():
    class Bare(Refused):
        def __init__(self):
            pass

        maybe_billed = property(lambda self: {}["billed"], lambda self, value: None)

    def fn(request):
        raise Bare

    ledger = _JsonRows()
    with pytest.raises(Refused):
        _unpriced(caps=[{"usd": 1, "per": "day"}], ledger=ledger, fn=fn).spend("digest", "x")
    (row,) = ledger.values()
    assert (row["status"], row["code"], row["cost_unknown"]) == ("refused", "failed", True)


def test_a_refusal_of_one_s_own_making_is_recorded_with_its_cost():
    class Own(Refused):
        def __init__(self):
            self.code, self.spent = "declined", Spent(text="", cost=0.2)

    def fn(request):
        raise Own

    ledger = {}
    w = _unpriced(caps=[{"usd": 1, "per": "day"}], ledger=ledger, fn=fn)
    assert _refused_code(w) == "declined"
    (row,) = ledger.values()
    assert row["status"] == "refused" and row["cost_usd"] == 0.2


def test_an_answer_is_not_lost_for_a_count_that_cannot_be_read():
    class Odd:
        def __float__(self):
            raise RuntimeError

    ledger = {}
    answer = Spent(text="paid", cost=0.2, input_tokens=Odd())
    w = _unpriced(caps=[{"usd": 1, "per": "day"}], ledger=ledger, fn=lambda r: answer)
    assert w.spend("digest", "x").text == "paid"
    (row,) = ledger.values()
    assert row["cost_usd"] == 0.2 and row["input_tokens"] == 0
