"""The fuel/1 surface: the functions, then a real loopback server."""

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tokwallet import Spent, Wallet, callable_source
from tokwallet.fuel import complete, hello, make_handler

PAGE = "https://recipes.example.org"


def wallet(calls=2, models=("small",)):
    def make(sid, **kw):
        return callable_source(
            sid,
            lambda r: Spent(
                text="a stew",
                source=sid,
                model=r.model,
                input_tokens=7,
                output_tokens=2,
                cost=0.001,
                unit="none",
            ),
            unit="none",
            models=models,
            label="Invented plan",
        )

    cfg = {
        "sources": {"plan": {"kind": "stub"}},
        "grants": {
            "recipes": {"sources": ["plan"], "origins": [PAGE], "caps": [{"calls": calls, "per": "day"}]}
        },
    }
    return Wallet(cfg, kinds={"stub": make}, ledger={})


def events(stream):
    return [json.loads(c.decode()[6:]) if not c.startswith(b"data: [DONE]") else "[DONE]" for c in stream]


def test_hello_names_the_source_and_how_much_of_each_cap_is_used():
    w = wallet()
    status, body = hello(w, PAGE)
    assert status == 200 and body["fuel"]["wire"] == "fuel/1" and body["fuel"]["unit"] == "none"
    assert body["fuel"]["label"] == "Invented plan"
    (window,) = body["fuel"]["allowance"]["windows"]
    assert window["window"] == "day" and window["used"] == 0.0 and window["resetsAt"] > 0
    status, body = hello(w, "https://evil.example.net")
    assert status == 403 and body["code"] == "no_source"


def test_complete_streams_the_answer_with_usage():
    w = wallet()
    body = json.dumps({"wire": "fuel/1", "prompt": "a stew?", "model": "gpt-unknown"}).encode()
    status, payload, stream = complete(w, PAGE, body, "application/json")
    got = events(stream)
    assert status == 200 and payload is None and got[-1] == "[DONE]"
    assert [e["type"] for e in got[:-1]] == ["start", "text-start", "text-delta", "text-end", "finish"]
    assert got[2]["delta"] == "a stew"
    meta = got[4]["messageMetadata"]
    assert meta["model"] == "small" and meta["usage"] == {"inputTokens": 7, "outputTokens": 2}


@pytest.mark.parametrize(
    "origin,body,ctype,status,code",
    [
        ("https://evil.example.net", {"wire": "fuel/1", "prompt": "x"}, "application/json", 403, "no_source"),
        (PAGE, {"wire": "fuel/1", "prompt": "x"}, "text/plain", 400, "failed"),
        (PAGE, {"wire": "fuel/2", "prompt": "x"}, "application/json", 400, "failed"),
        (PAGE, {"wire": "fuel/1", "prompt": ""}, "application/json", 400, "failed"),
    ],
)
def test_complete_refuses_before_spending(origin, body, ctype, status, code):
    w = wallet()
    got = complete(w, origin, json.dumps(body).encode(), ctype)
    assert got[0] == status and got[1]["code"] == code
    assert w.status("recipes")["recipes"]["caps"][0]["used"] == 0


def test_a_spent_cap_is_429_rate_limit():
    w = wallet(calls=1)
    body = json.dumps({"wire": "fuel/1", "prompt": "x"}).encode()
    assert complete(w, PAGE, body, "application/json")[0] == 200
    status, payload, _ = complete(w, PAGE, body, "application/json")
    assert status == 429 and payload["code"] == "rate_limit"
    assert hello(w, PAGE)[1]["fuel"]["allowance"]["windows"][0]["used"] == 1.0


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = make_handler(wallet(), port=port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}/fuel"
    httpd.shutdown()
    httpd.server_close()


def _open(req):
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_the_server_answers_a_listed_page_with_cors_and_refuses_the_rest(server):
    status, headers, body = _open(urllib.request.Request(f"{server}/hello", headers={"Origin": PAGE}))
    assert status == 200 and headers["Access-Control-Allow-Origin"] == PAGE
    assert json.loads(body)["fuel"]["wire"] == "fuel/1"
    status, headers, _ = _open(
        urllib.request.Request(f"{server}/hello", headers={"Origin": "https://evil.example.net"})
    )
    assert status == 403 and "Access-Control-Allow-Origin" not in headers
    status, headers, _ = _open(
        urllib.request.Request(f"{server}/complete", method="OPTIONS", headers={"Origin": PAGE})
    )
    assert status == 204 and headers["Access-Control-Allow-Private-Network"] == "true"
    req = urllib.request.Request(
        f"{server}/complete",
        method="POST",
        headers={"Origin": PAGE, "Content-Type": "application/json"},
        data=json.dumps({"wire": "fuel/1", "prompt": "stew?"}).encode(),
    )
    status, headers, body = _open(req)
    assert status == 200 and headers["Content-Type"] == "text/event-stream" and b'"delta":"a stew"' in body


def test_the_server_refuses_another_host_name(server):
    req = urllib.request.Request(f"{server}/hello", headers={"Origin": PAGE, "Host": "rebind.example.net"})
    assert _open(req)[0] == 421
