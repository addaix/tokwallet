"""The wallet as AI fuel for a web page: byok's public wire ``fuel/1``.

A page that uses ``@addaix/byok`` lists the wallet as one of its AI fuel sources::

    endpointSource({ id: 'wallet', url: 'http://127.0.0.1:8791/fuel' })

and byok asks ``GET {url}/hello`` whether it may use it, then ``POST {url}/complete`` for one
answer (the wire: byok's ``docs/endpoint.md``). This module is the wallet's side of it:
:func:`hello` and :func:`complete` are plain functions (status, headers, body), and
:func:`serve` puts them on a loopback port with the standard library.

The page is the consumer whose grant lists its ``Origin``; that grant's sources, purposes,
models and caps apply as for any consumer, and a source must allow pages. Its hello shows
how much of each cap is used (as byok's ``allowance`` windows), so the page can say "12% of
today's allowance used". Refusals carry byok's code and a fixed sentence, never a source's
own words. What this endpoint does not do, by design: tools, history, pictures, an
OpenAI-compatible route, or any answer to a page whose origin no grant lists.

Known gap (v1): a page that cancels closes the request, but a ``claude -p`` already running
finishes; a plan is not charged per call, and the call was counted when it started.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from tokwallet.sources import SENTENCES, Refused
from tokwallet.wallet import Wallet

FUEL_WIRE = "fuel/1"
MAX_BODY = 256 * 1024
DFLT_PORT = 8791
DFLT_PREFIX = "/fuel"

#: The HTTP status for each refusal code, before a stream starts.
STATUS_OF = {
    "no_source": 403,
    "rate_limit": 429,
    "no_credit": 402,
    "model": 400,
    "busy": 503,
    "failed": 502,
    "declined": 422,
}


def _refusal(e: Refused) -> tuple[int, dict]:
    return STATUS_OF.get(e.code, 502), {"error": SENTENCES.get(e.code, SENTENCES["failed"]), "code": e.code}


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def hello(wallet: Wallet, origin: Optional[str]) -> tuple[int, dict]:
    """``(status, json)`` for ``GET hello`` from a page at ``origin``."""
    try:
        consumer = wallet.consumer_for_origin(origin)
        grant = wallet.grant(consumer)
        src = wallet._pick(grant, None, page=True)
    except Refused as e:
        return _refusal(e)
    caps = wallet.status(consumer)[consumer]["caps"]
    windows = [
        {
            "window": c["per"],
            "used": min(1.0, c["used"] / c["limit"]) if c["limit"] else 1.0,
            "resetsAt": _epoch(c["resets_at"]),
        }
        for c in caps
    ]
    fuel: dict[str, Any] = {
        "wire": FUEL_WIRE,
        "label": src.label,
        "unit": src.unit,
        "allowance": {"asOf": int(wallet.now().timestamp()), "windows": windows},
    }
    return 200, {"fuel": fuel}


def _sse(event: Any) -> bytes:
    data = event if isinstance(event, str) else json.dumps(event, separators=(",", ":"))
    return f"data: {data}\n\n".encode()


def check_body(body: bytes, content_type: Optional[str]) -> dict:
    """The ``complete`` request, checked; :class:`ValueError` names what is wrong."""
    if not (content_type or "").split(";")[0].strip().lower() == "application/json":
        raise ValueError("the body must be application/json")
    if len(body) > MAX_BODY:
        raise ValueError("the body is too large")
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, Mapping) or data.get("wire") != FUEL_WIRE:
        raise ValueError(f"the body must say wire {FUEL_WIRE!r}")
    prompt, system, model = data.get("prompt"), data.get("system"), data.get("model")
    cap = data.get("maxOutputTokens")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if system is not None and not isinstance(system, str):
        raise ValueError("system must be a string")
    if model is not None and not isinstance(model, str):
        raise ValueError("model must be a string")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0):
        raise ValueError("maxOutputTokens must be a positive integer")
    return {"prompt": prompt, "system": system, "model": model, "max_tokens": cap}


def complete(
    wallet: Wallet, origin: Optional[str], body: bytes, content_type: Optional[str]
) -> tuple[int, Optional[dict], Iterable[bytes]]:
    """``(status, json_or_None, stream)`` for ``POST complete``: a refusal is a status and
    JSON before any stream; an answer is ``200`` and the UI message stream's events."""
    try:
        consumer = wallet.consumer_for_origin(origin)
    except Refused as e:
        status, payload = _refusal(e)
        return status, payload, ()
    try:
        req = check_body(body, content_type)
    except (ValueError, UnicodeDecodeError) as e:
        return 400, {"error": f"bad request: {e}", "code": "failed"}, ()
    try:
        try:
            spent = wallet.spend(
                consumer,
                req["prompt"],
                system=req["system"],
                model=req["model"],
                max_tokens=req["max_tokens"],
                origin=origin,
            )
        except Refused as e:
            if e.code != "model" or req["model"] is None:
                raise
            # the page's model is a hint: answer with the grant's own default instead
            spent = wallet.spend(
                consumer, req["prompt"], system=req["system"], max_tokens=req["max_tokens"], origin=origin
            )
    except Refused as e:
        status, payload = _refusal(e)
        return status, payload, ()
    meta: dict[str, Any] = {
        "model": spent.model,
        "usage": {"inputTokens": spent.input_tokens, "outputTokens": spent.output_tokens},
    }
    if spent.cost is not None:
        meta["cost"] = spent.cost
    events = [
        {"type": "start"},
        {"type": "text-start", "id": "t"},
        {"type": "text-delta", "id": "t", "delta": spent.text},
        {"type": "text-end", "id": "t"},
        {"type": "finish", "finishReason": "stop", "messageMetadata": meta},
        "[DONE]",
    ]
    return 200, None, [_sse(e) for e in events]


def cors_headers(wallet: Wallet, origin: Optional[str], *, preflight: bool = False) -> dict:
    """CORS for a page whose origin a grant lists; none for any other page."""
    try:
        wallet.consumer_for_origin(origin)
    except Refused:
        return {}
    headers = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
    if preflight:
        headers.update(
            {
                "Access-Control-Allow-Methods": "GET, POST",
                "Access-Control-Allow-Headers": "content-type",
                "Access-Control-Allow-Private-Network": "true",
                "Access-Control-Max-Age": "600",
            }
        )
    return headers


def make_handler(wallet: Wallet, *, port: int, prefix: str = DFLT_PREFIX):
    """The ``http.server`` handler class for :func:`serve` (also used by the tests)."""
    from http.server import BaseHTTPRequestHandler

    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "tokwallet"
        sys_version = ""

        def log_message(self, fmt, *args):  # no prompt, no answer, nothing per call on stderr
            pass

        def _host_ok(self) -> bool:
            # a page on a hostile name that resolves to 127.0.0.1 (DNS rebinding) is refused
            if self.headers.get("Host") in hosts:
                return True
            self._send(421, {"error": "wrong host", "code": "no_source"}, {})
            return False

        def _send(
            self,
            status: int,
            payload: Optional[dict],
            headers: Mapping[str, str],
            stream: Iterable[bytes] = (),
        ) -> None:
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if payload is not None:
                body = json.dumps(payload).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            for chunk in stream:
                self.wfile.write(chunk)

        def do_OPTIONS(self):
            if not self._host_ok():
                return
            origin = self.headers.get("Origin")
            self._send(
                204 if cors_headers(wallet, origin) else 403,
                None,
                {**cors_headers(wallet, origin, preflight=True), "Content-Length": "0"},
            )

        def do_GET(self):
            if not self._host_ok():
                return
            origin = self.headers.get("Origin")
            if self.path.split("?")[0] != f"{prefix}/hello":
                return self._send(404, {"error": "not found", "code": "no_source"}, {})
            status, payload = hello(wallet, origin)
            self._send(status, payload, cors_headers(wallet, origin))

        def do_POST(self):
            if not self._host_ok():
                return
            origin = self.headers.get("Origin")
            if self.path.split("?")[0] != f"{prefix}/complete":
                return self._send(404, {"error": "not found", "code": "no_source"}, {})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._send(
                    413, {"error": "the body is too large", "code": "failed"}, cors_headers(wallet, origin)
                )
            body = self.rfile.read(length)
            status, payload, stream = complete(wallet, origin, body, self.headers.get("Content-Type"))
            self._send(status, payload, cors_headers(wallet, origin), stream)

    return Handler


def serve(wallet: Optional[Wallet] = None, *, port: int = DFLT_PORT, prefix: str = DFLT_PREFIX) -> None:
    """Serve ``fuel/1`` on ``127.0.0.1:port`` until stopped (loopback only, by design)."""
    from http.server import ThreadingHTTPServer

    wallet = wallet or Wallet()
    with ThreadingHTTPServer(("127.0.0.1", port), make_handler(wallet, port=port, prefix=prefix)) as httpd:
        httpd.serve_forever()


__all__ = [
    "FUEL_WIRE",
    "DFLT_PORT",
    "DFLT_PREFIX",
    "hello",
    "complete",
    "check_body",
    "cors_headers",
    "make_handler",
    "serve",
]
