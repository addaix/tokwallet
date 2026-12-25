"""The Claude plan source, with a stand-in for ``claude``: no process is started."""

import errno
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tokwallet import Refused, Request, Wallet, claude_login, claude_plan
from tokwallet.sources import callable_source

PLAN = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}


class FakeClaude:
    def __init__(self, status=PLAN, result="the answer", is_error=False, said=None):
        self.status, self.result, self.is_error, self.said = status, result, is_error, said
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if argv[1:3] == ["auth", "status"]:
            return SimpleNamespace(stdout=json.dumps(self.status), stderr="", returncode=0)
        if self.said is not None:
            return SimpleNamespace(stdout="", stderr=self.said, returncode=1)
        out = {
            "result": self.result,
            "is_error": self.is_error,
            "terminal_reason": "completed",
            "usage": {"input_tokens": 40, "output_tokens": 5},
            "total_cost_usd": 0.002,
        }
        return SimpleNamespace(stdout=json.dumps(out), stderr="", returncode=0)


def test_a_call_runs_claude_bare_of_tools_on_the_plan_never_a_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-invented-SECRET")
    fake = FakeClaude()
    src = claude_plan(run=fake, effort="low", pace_s=0)
    spent = src.call(Request("hello", system="be brief", model="sonnet"))
    assert spent.text == "the answer" and spent.unit == "none" and spent.cost == pytest.approx(0.002)
    assert spent.input_tokens == 40 and spent.output_tokens == 5 and spent.model == "sonnet"
    argv, kw = fake.calls[-1]
    assert argv[:2] == ["claude", "-p"] and argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--model") + 1] == "sonnet" and "--effort" in argv and "be brief" in argv
    assert "hello" not in argv and kw["input"] == "hello"  # the prompt goes on stdin
    for _, k in fake.calls:
        assert "ANTHROPIC_API_KEY" not in k["env"]


def test_a_login_that_would_bill_a_key_is_refused():
    with pytest.raises(Refused) as e:
        claude_login(run=FakeClaude(status={"loggedIn": True, "authMethod": "api_key"}), env={})
    assert e.value.code == "no_source"


def test_a_routing_variable_refuses_the_plan():
    with pytest.raises(Refused) as e:
        claude_login(run=FakeClaude(), env={"ANTHROPIC_BASE_URL": "https://proxy.example.net"})
    assert e.value.code == "no_source" and "ANTHROPIC_BASE_URL" in e.value.detail


@pytest.mark.parametrize(
    "said,code",
    [
        ("Claude usage limit reached. Your limit resets at 5pm", "rate_limit"),
        ("Please run /login", "no_source"),
        ("something odd", "failed"),
    ],
)
def test_the_plan_s_own_stops_become_codes(said, code):
    src = claude_plan(run=FakeClaude(said=said), pace_s=0)
    with pytest.raises(Refused) as e:
        src.call(Request("x"))
    assert e.value.code == code and said not in str(e.value)


def test_calls_are_paced_within_a_process():
    clock, slept = [100.0], []
    src = claude_plan(run=FakeClaude(), pace_s=5, clock=lambda: clock[0], sleep=slept.append)
    src.call(Request("one"))
    clock[0] += 1
    src.call(Request("two"))
    assert slept == [pytest.approx(4.0)]


def test_the_plan_defaults_keep_it_off_client_work_and_pages():
    cfg = {
        "sources": {"plan": {"kind": "claude-plan", "pace_s": 0}},
        "grants": {
            "job": {"sources": ["plan"], "purpose": "client", "caps": [{"calls": 5, "per": "day"}]},
            "page": {
                "sources": ["plan"],
                "origins": ["https://a.example.org"],
                "caps": [{"calls": 5, "per": "day"}],
            },
        },
    }
    fake = FakeClaude()
    kinds = {"claude-plan": lambda sid, **kw: claude_plan(sid, run=fake, **kw)}
    w = Wallet(cfg, kinds=kinds, ledger={})
    for consumer, origin in (("job", None), ("page", "https://a.example.org")):
        with pytest.raises(Refused) as e:
            w.spend(consumer, "x", origin=origin)
        assert e.value.code == "no_source"
    assert not fake.calls  # refused before claude was even asked
    cfg["sources"]["plan"].update(purposes=["personal", "work", "client"], pages=True)
    w = Wallet(cfg, kinds=kinds, ledger={})
    assert w.spend("job", "x").text == "the answer"
    assert w.spend("page", "x", origin="https://a.example.org").text == "the answer"


def _wallet_with_a_fallback(run):
    """A grant that tries the plan first, then another source."""
    kinds = {
        "claude-plan": lambda sid, **kw: claude_plan(sid, run=run, pace_s=0, **kw),
        "echo": lambda sid: callable_source(sid, lambda r: "from the fallback", unit="none"),
    }
    cfg = {
        "sources": {"plan": {"kind": "claude-plan"}, "echo": {"kind": "echo"}},
        "grants": {"job": {"sources": ["plan", "echo"], "caps": [{"calls": 5, "per": "day"}]}},
    }
    return Wallet(cfg, kinds=kinds, ledger={})


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("claude"),
        PermissionError("claude"),
        subprocess.TimeoutExpired("claude", 60),
    ],
)
def test_without_a_claude_that_runs_the_next_source_is_used(error):
    def run(argv, **kw):
        raise error

    assert _wallet_with_a_fallback(run).spend("job", "x").text == "from the fallback"
    with pytest.raises(Refused) as e:
        claude_login(run=run, env={})
    assert e.value.code == "no_source" and e.value.__suppress_context__


def test_without_claude_on_the_path_the_next_source_is_used(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert _wallet_with_a_fallback(None).spend("job", "x").text == "from the fallback"


def test_without_aix_the_next_source_is_used(monkeypatch):
    monkeypatch.setitem(sys.modules, "aix.claude_cli", None)
    assert _wallet_with_a_fallback(FakeClaude()).spend("job", "x").text == "from the fallback"


def test_a_plan_token_is_a_plan_login():
    status = {"loggedIn": True, "authMethod": "oauth_token"}
    assert claude_login(run=FakeClaude(status=status), env={}) == {
        "method": "oauth_token",
        "plan": None,
    }
    assert claude_login(run=FakeClaude(), env={}) == {"method": "claude.ai", "plan": "max"}


def test_calls_from_several_threads_run_one_at_a_time_and_paced():
    running, most, starts, ends = [], [], [], []
    lock = threading.Lock()

    class Slow(FakeClaude):
        def __call__(self, argv, **kw):
            if argv[1] != "-p":
                return super().__call__(argv, **kw)
            with lock:
                starts.append(time.monotonic())
                running.append(1)
                most.append(len(running))
            time.sleep(0.03)
            with lock:
                running.pop()
                ends.append(time.monotonic())
            return super().__call__(argv, **kw)

    src = claude_plan(run=Slow(), pace_s=0.03)
    threads = [threading.Thread(target=src.call, args=(Request("x"),)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ends) == 4 and max(most) == 1
    assert all(start - end >= 0.025 for end, start in zip(ends, starts[1:]))


def test_a_failed_call_lets_the_next_one_through():
    src = claude_plan(run=FakeClaude(said="something odd"), pace_s=0)
    for _ in range(2):
        with pytest.raises(Refused):
            src.call(Request("x"))


def test_two_sources_of_one_plan_share_the_turn():
    busy = threading.Event()
    release = threading.Event()

    class Held(FakeClaude):
        def __call__(self, argv, **kw):
            if argv[1] == "-p":
                busy.set()
                release.wait(5)
            return super().__call__(argv, **kw)

    first = threading.Thread(target=claude_plan(run=Held()).call, args=(Request("x"),))
    first.start()
    try:
        assert busy.wait(5)
        with pytest.raises(Refused) as e:
            claude_plan("other", run=FakeClaude(), timeout_s=0.05).call(Request("x"))
        assert e.value.code == "busy"
    finally:
        release.set()
        first.join()


def test_a_lost_login_moves_the_next_call_to_the_next_source():
    now = [0.0]
    fake = FakeClaude(said="Please run /login")
    plan = claude_plan(run=fake, clock=lambda: now[0], check_ttl_s=300, pace_s=0)
    with pytest.raises(Refused):
        plan.call(Request("x"))
    with pytest.raises(Refused) as e:  # what the wallet asks before it picks a source
        plan.check()
    assert e.value.code == "no_source"
    now[0] = 301.0
    plan.check()


def test_the_cli_named_by_the_wallet_pays_for_the_call_it_was_checked_for():
    fake = FakeClaude()
    claude_plan(run=fake, claude="/opt/other/claude", pace_s=0).call(Request("hello"))
    assert [argv[0] for argv, _ in fake.calls] == ["/opt/other/claude"] * 2  # check, call


@pytest.mark.parametrize("gone", [FileNotFoundError, PermissionError])
def test_a_cli_that_goes_away_after_the_check_is_refused_and_checked_again(gone):
    fake, now = FakeClaude(), [0.0]

    def run(argv, **kw):
        if argv[1] == "-p":
            raise gone(argv[0])
        return fake(argv, **kw)

    src = claude_plan(run=run, pace_s=0, clock=lambda: now[0])
    for checks in (1, 2):
        with pytest.raises(Refused) as e:
            src.call(Request("hello"))
        assert e.value.code == "no_source" and len(fake.calls) == checks


def _refusal(run=None, **kwargs):
    with pytest.raises(Refused) as e:
        claude_plan(run=run or FakeClaude(), pace_s=0, **kwargs).call(Request("hello"))
    return e.value.code, e.value.maybe_billed


def _fails_with(error):
    def run(argv, **kw):
        if argv[1] == "-p":
            raise error
        return FakeClaude()(argv, **kw)

    return run


def test_a_failure_says_whether_the_call_may_have_been_billed(monkeypatch):
    too_long = OSError(errno.E2BIG, "Argument list too long")
    assert _refusal(_fails_with(too_long)) == ("failed", False)  # claude is there, but did not run
    assert _refusal(_fails_with(FileNotFoundError("claude"))) == ("no_source", False)
    assert _refusal(_fails_with(subprocess.TimeoutExpired("claude", 60))) == ("busy", True)

    assert _refusal(_fails_with(ValueError("embedded null byte"))) == ("failed", False)
    not_text = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    assert _refusal(_fails_with(not_text)) == ("failed", True)

    def killed(argv, **kw):
        if argv[1] == "-p":
            return SimpleNamespace(returncode=137, stdout="", stderr="")
        return FakeClaude()(argv, **kw)

    assert _refusal(killed) == ("failed", True)

    for call_made in (True, False):  # an error in the call's folder, after or before it

        def fails(*args, runner, **kwargs):
            if call_made:
                runner(["claude", "-p"], input="")
            raise PermissionError("the call's folder")

        monkeypatch.setattr("aix.claude_cli.claude_cli_complete", fails)
        assert _refusal() == ("failed", call_made)


@pytest.mark.parametrize(
    "reply",
    [
        "null",
        "[]",
        "{}",
        '{"result": null, "total_cost_usd": 0.1}',
        '{"result": [1], "total_cost_usd": 0.1}',
        '{"result": "hi", "total_cost_usd": ""}',
        '{"result": "hi", "usage": [1]}',
        '{"result": "hi", "usage": {"input_tokens": "many"}}',
        '{"result": "hi", "usage": {"input_tokens": Infinity}}',
        '{"result": "hi", "total_cost_usd": "a lot"}',
        '{"result": "hi", "total_cost_usd": NaN}',
        '{"result": "hi", "total_cost_usd": -1}',
        '{"result": "hi", "total_cost_usd": [1]}',
    ],
)
def test_a_reply_of_another_shape_is_a_call_of_unknown_cost(reply):
    def run(argv, **kw):
        out = json.dumps(PLAN) if argv[1:3] == ["auth", "status"] else reply
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    ledger = {}
    kinds = {"claude-plan": lambda sid, **kw: claude_plan(sid, run=run, pace_s=0, **kw)}
    cfg = {
        "sources": {"plan": {"kind": "claude-plan"}},
        "grants": {"job": {"sources": ["plan"], "caps": [{"calls": 5, "per": "day"}]}},
    }
    with pytest.raises(Refused) as e:
        Wallet(cfg, kinds=kinds, ledger=ledger).spend("job", "x")
    assert e.value.code == "failed"
    (entry,) = ledger.values()
    assert entry["status"] == "refused" and entry["cost_unknown"] is True


def test_a_reply_without_a_cost_is_answered_and_its_cost_is_not_made_up():
    def run(argv, **kw):
        out = json.dumps(PLAN) if argv[1:3] == ["auth", "status"] else '{"result": "hi"}'
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    spent = claude_plan(run=run, pace_s=0).call(Request("x"))
    assert (spent.text, spent.cost) == ("hi", None)
