"""The Anthropic key source, with a stand-in for HTTP: nothing is sent anywhere."""

import json
import os
from datetime import datetime, timezone

import pytest

from tokwallet import ANTHROPIC_PRICES, Refused, Request, Wallet, anthropic_key, token_cost
from tokwallet.sources import NotSent

SECRET = "sk-invented-SECRET-0000"  # must never reach the record, an error or a repr
PROMPT_MARK = "PROMPT-MARK-9c1e"
SERVER_WORDS = "SERVER-WORDS-41"  # what Anthropic said: never passed on


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "anthropic.key"
    path.write_text(SECRET + "\n")
    os.chmod(path, 0o600)
    return path


class FakePost:
    def __init__(self, status=200, answer=None, raises=None):
        self.status, self.raises, self.calls = status, raises, []
        self.answer = answer or {
            "model": "claude-haiku-5-5",
            "content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": "the answer"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        }

    def __call__(self, url, *, headers, body, timeout):
        self.calls.append({"url": url, "headers": headers, "body": json.loads(body), "timeout": timeout})
        if self.raises:
            raise self.raises
        return self.status, json.dumps(self.answer).encode()


def test_a_call_sends_one_request_with_the_key_as_a_header_and_prices_it(key_file):
    post = FakePost()
    src = anthropic_key(key_file=key_file, post=post, params={"output_config": {"effort": "low"}})
    spent = src.call(Request(f"hello {PROMPT_MARK}", system="be brief", model="haiku"))
    assert spent.text == "the answer" and spent.model == "claude-haiku-5-5" and spent.unit == "usd"
    assert spent.input_tokens == 1000 and spent.output_tokens == 200
    assert spent.cost == pytest.approx((1000 * 0.10 + 200 * 0.50) / 1e6)
    (sent,) = post.calls
    assert sent["url"] == "https://api.anthropic.com/v1/messages"
    assert sent["headers"]["x-api-key"] == SECRET and sent["headers"]["anthropic-version"]
    body = sent["body"]
    assert body["model"] == "claude-haiku-5-5" and body["max_tokens"] == 4096 and body["system"] == "be brief"
    assert body["messages"] == [{"role": "user", "content": f"hello {PROMPT_MARK}"}]
    assert body["output_config"] == {"effort": "low"}
    assert SECRET not in repr(src) and SECRET not in repr(spent)


def test_a_long_haiku_prompt_pays_the_higher_price():
    price = ANTHROPIC_PRICES["claude-haiku-5-5"]
    assert token_cost(price, input_tokens=100_001, output_tokens=0) == pytest.approx(100_001 * 0.50 / 1e6)
    assert token_cost(price, input_tokens=100_000, output_tokens=0) == pytest.approx(100_000 * 0.10 / 1e6)


def test_the_estimate_is_an_upper_bound_of_the_cost(key_file):
    post = FakePost()
    src = anthropic_key(key_file=key_file, post=post)
    request = Request("x" * 4000, model="opus", max_tokens=1000)
    worst = src.estimate(request)
    body = {
        "model": "claude-opus-5-5",
        "max_tokens": 1000,
        "messages": [{"role": "user", "content": "x" * 4000}],
    }
    assert worst == pytest.approx(
        token_cost(
            ANTHROPIC_PRICES["claude-opus-5-5"], input_tokens=len(json.dumps(body)), output_tokens=1000
        )
    )
    post.answer["usage"] = {"input_tokens": 1000, "output_tokens": 1000}
    assert src.call(request).cost <= worst


@pytest.mark.parametrize("mode", [0o644, 0o640])
def test_a_key_file_others_can_read_is_refused_before_anything_is_sent(key_file, mode):
    os.chmod(key_file, mode)
    post = FakePost()
    src = anthropic_key(key_file=key_file, post=post)
    with pytest.raises(Refused) as e:
        src.check()
    assert e.value.code == "no_source" and "chmod 600" in e.value.detail and not post.calls


def test_a_missing_key_file_is_no_source(tmp_path):
    src = anthropic_key(key_file=tmp_path / "none.key", post=FakePost())
    with pytest.raises(Refused) as e:
        src.check()
    assert e.value.code == "no_source"


def test_construction_needs_a_key_file_and_https(key_file):
    with pytest.raises(ValueError, match="key_file"):
        anthropic_key()
    with pytest.raises(ValueError, match="https"):
        anthropic_key(key_file=key_file, base_url="http://api.example.org")


def test_a_model_without_a_price_is_refused_since_it_could_not_be_capped(key_file):
    post = FakePost()
    src = anthropic_key(key_file=key_file, post=post, models=("claude-invented-9",))
    with pytest.raises(Refused) as e:
        src.call(Request("x"))
    assert e.value.code == "model" and not post.calls
    priced = anthropic_key(
        key_file=key_file,
        post=post,
        models=("claude-invented-9",),
        prices={"claude-invented-9": {"input": 1, "output": 1}},
    )
    assert priced.call(Request("x")).text == "the answer"


@pytest.mark.parametrize(
    "status, error, code",
    [
        (401, {"type": "authentication_error"}, "no_source"),
        (403, {"type": "permission_error"}, "no_source"),
        (404, {"type": "not_found_error"}, "model"),
        (429, {"type": "rate_limit_error"}, "rate_limit"),
        (529, {"type": "overloaded_error"}, "busy"),
        (500, {"type": "api_error"}, "failed"),
        (400, {"type": "invalid_request_error", "message": "Your credit balance is too low"}, "no_credit"),
        (400, {"type": "invalid_request_error"}, "failed"),
    ],
)
def test_anthropic_errors_become_byok_codes_without_their_words(key_file, status, error, code):
    error = {**error, "message": f"{error.get('message', '')} {SERVER_WORDS} {SECRET}"}
    src = anthropic_key(
        key_file=key_file, post=FakePost(status=status, answer={"type": "error", "error": error})
    )
    with pytest.raises(Refused) as e:
        src.call(Request("x"))
    assert e.value.code == code
    for said in (str(e.value), e.value.detail):
        assert SERVER_WORDS not in said and SECRET not in said


def _wallet(key_file, post, ledger, caps, now=lambda: datetime(2026, 12, 18, 10, tzinfo=timezone.utc)):
    config = {
        "sources": {"api": {"kind": "anthropic-key", "key_file": str(key_file)}},
        "grants": {"rewrite": {"sources": ["api"], "purpose": "client", "caps": caps}},
    }
    kinds = {"anthropic-key": lambda sid, **kw: anthropic_key(sid, post=post, **kw)}
    return Wallet(config, kinds=kinds, ledger=ledger, now=now)


def test_a_dollar_cap_refuses_a_call_whose_worst_case_would_cross_it(key_file):
    post, ledger = FakePost(), {}
    wallet = _wallet(key_file, post, ledger, [{"per": "day", "usd": 0.05}])
    with pytest.raises(Refused) as e:  # opus, 4096 tokens of output: about $0.08 at worst
        wallet.spend("rewrite", "x", model="opus")
    assert e.value.code == "no_credit" and not post.calls and not ledger
    spent = wallet.spend("rewrite", f"x {PROMPT_MARK}", model="haiku")  # about $0.002 at worst
    assert spent.text == "the answer"
    (entry,) = ledger.values()
    assert entry["status"] == "done" and entry["cost_usd"] == pytest.approx(spent.cost)
    dumped = json.dumps(ledger)
    assert SECRET not in dumped and PROMPT_MARK not in dumped and "the answer" not in dumped


def test_the_worst_case_is_held_while_the_call_runs(key_file):
    ledger, seen = {}, []

    def post(url, **kw):
        seen.append([e["cost_usd"] for e in ledger.values()])
        return FakePost()(url, **kw)

    wallet = _wallet(key_file, post, ledger, [{"per": "day", "usd": 1}])
    wallet.spend("rewrite", "x", model="haiku", max_tokens=1000)
    worst = anthropic_key(key_file=key_file, post=post).estimate(Request("x", model="haiku", max_tokens=1000))
    assert seen == [[pytest.approx(worst)]] and worst > 0


def test_a_timeout_keeps_the_worst_case_on_the_record(key_file):
    ledger = {}
    wallet = _wallet(key_file, FakePost(raises=TimeoutError()), ledger, [{"per": "day", "usd": 1}])
    with pytest.raises(Refused) as e:
        wallet.spend("rewrite", "x", model="haiku")
    (entry,) = ledger.values()
    assert e.value.code == "busy" and entry["status"] == "refused"
    assert entry["cost_usd"] > 0 and entry["cost_unknown"] is True


def test_a_refused_but_billed_answer_is_declined_and_its_cost_recorded(key_file):
    ledger = {}
    answer = {
        "model": "claude-haiku-5-5",
        "content": [],
        "stop_reason": "refusal",
        "usage": {"input_tokens": 50, "output_tokens": 10},
    }
    wallet = _wallet(key_file, FakePost(answer=answer), ledger, [{"per": "day", "usd": 1}])
    with pytest.raises(Refused) as e:
        wallet.spend("rewrite", "x")
    (entry,) = ledger.values()
    assert e.value.code == "declined" and entry["code"] == "declined"
    assert entry["cost_usd"] == pytest.approx(
        token_cost(ANTHROPIC_PRICES["claude-haiku-5-5"], input_tokens=50, output_tokens=10)
    )


def test_an_unreachable_api_is_busy_and_nothing_is_charged(key_file):
    ledger = {}
    wallet = _wallet(
        key_file, FakePost(raises=NotSent("ConnectionRefusedError")), ledger, [{"per": "day", "usd": 1}]
    )
    with pytest.raises(Refused) as e:
        wallet.spend("rewrite", "x")
    (entry,) = ledger.values()
    assert e.value.code == "busy" and entry["cost_usd"] == 0.0


def test_the_same_consumer_code_runs_on_the_plan_or_the_key(key_file):
    """A grant moved from the plan to the key keeps working with the plan's short names."""
    wallet = _wallet(key_file, FakePost(), {}, [{"per": "day", "calls": 5}, {"per": "day", "usd": 1}])
    complete = wallet.completer("rewrite", model="haiku")
    assert complete(system="s", user="u") == "the answer"


def test_a_key_file_with_more_than_one_line_is_refused_without_its_text(tmp_path):
    path = tmp_path / "two.key"
    path.write_text(f"{SECRET}\nsecond-line")
    os.chmod(path, 0o600)
    post = FakePost()
    with pytest.raises(Refused) as e:
        anthropic_key(key_file=path, post=post).call(Request("x"))
    assert e.value.code == "no_source" and not post.calls
    assert SECRET not in _everything_reachable(e.value)


def test_a_symbolic_link_to_a_key_is_refused(key_file, tmp_path):
    link = tmp_path / "link.key"
    link.symlink_to(key_file)
    with pytest.raises(Refused) as e:
        anthropic_key(key_file=link, post=FakePost()).check()
    assert e.value.code == "no_source"


@pytest.mark.parametrize(
    "extra", [{"tools": []}, {"service_tier": "priority"}, {"cache_control": {}}, {"model": "x"}]
)
def test_params_that_could_bill_beyond_the_estimate_are_refused(key_file, extra):
    with pytest.raises(ValueError, match="could bill"):
        anthropic_key(key_file=key_file, params=extra)


def test_the_estimate_counts_bytes_so_wide_characters_are_not_undercounted(key_file):
    src = anthropic_key(key_file=key_file, post=FakePost())
    narrow = src.estimate(Request("a" * 1000, model="opus", max_tokens=1))
    wide = src.estimate(Request("\U0001f600" * 1000, model="opus", max_tokens=1))  # 4 bytes each
    assert wide - narrow == pytest.approx(3000 * 4.0 / 1e6)


@pytest.mark.parametrize("raises", [ConnectionResetError(), TimeoutError(), ValueError("header")])
def test_an_error_after_the_request_left_keeps_the_worst_case(key_file, raises):
    ledger = {}
    wallet = _wallet(key_file, FakePost(raises=raises), ledger, [{"per": "day", "usd": 1}])
    with pytest.raises(Refused):
        wallet.spend("rewrite", "x")
    (entry,) = ledger.values()
    assert entry["cost_unknown"] is True and entry["cost_usd"] > 0


@pytest.mark.parametrize(
    "usage", [None, {"input_tokens": None, "output_tokens": 3}, {"input_tokens": 5, "output_tokens": True}]
)
def test_an_answer_without_usage_keeps_the_worst_case(key_file, usage):
    ledger = {}
    answer = {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": usage}
    wallet = _wallet(key_file, FakePost(answer=answer), ledger, [{"per": "day", "usd": 1}])
    with pytest.raises(Refused) as e:
        wallet.spend("rewrite", "x")
    (entry,) = ledger.values()
    assert e.value.code == "failed" and entry["cost_unknown"] is True and entry["cost_usd"] > 0


def _everything_reachable(exc):
    """The exception, its chain, and every local of every frame in their tracebacks, below
    the test's own frame (which holds the invented error and the stand-in's record)."""
    seen, out, first = set(), [], True
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        out.append(f"{exc!r} {getattr(exc, 'detail', '')}")
        tb = exc.__traceback__
        if first and tb is not None:
            tb, first = tb.tb_next, False
        while tb is not None:
            out.extend(repr(v) for v in tb.tb_frame.f_locals.values())
            tb = tb.tb_next
        exc = exc.__cause__ or exc.__context__
    return "\n".join(out)


@pytest.mark.parametrize("status", [401, 429, 529])
def test_no_frame_or_chain_of_a_refusal_holds_the_key_or_the_servers_words(key_file, status):
    error = {"type": f"invented_{SERVER_WORDS}", "message": f"{SERVER_WORDS} {SECRET}"}
    post = FakePost(status=status, answer={"type": "error", "error": error})
    wallet = _wallet(key_file, post, {}, [{"per": "day", "usd": 1}])
    with pytest.raises(Refused) as e:
        wallet.spend("rewrite", "x")
    reachable = _everything_reachable(e.value)
    assert SECRET not in reachable and SERVER_WORDS not in reachable
    assert e.value.detail.endswith("unknown")
