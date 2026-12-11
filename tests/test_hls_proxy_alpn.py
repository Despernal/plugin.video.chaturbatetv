"""v0.7.67: the pooled edge connection must offer ALPN in its TLS ClientHello.

Observed live 2026-12-11 03:51 (CST): every TV-mode prefetch of a fresh master
playlist answered ``403 Forbidden`` (``X-Reason: w3: Forbidden``) while the
very same URL fetched by curl answered 200. Byte-identical HTTP requests split
200/403 on ONE variable: the TLS ClientHello. ``http.client`` adds an ALPN
``http/1.1`` extension only when it builds its OWN context; v0.7.61's pool
passes ``ssl.create_default_context()``, which offers NO ALPN, and the CDN
started refusing ALPN-less handshakes. Proven 6/6 on the live edge (no ALPN ->
403, ALPN http/1.1 -> 200, cbtv code and bare stdlib alike).

These tests read the real ClientHello bytes the pool's context would put on the
wire (an in-memory BIO, no server, no cert), so they check what the CDN sees.
"""

from __future__ import annotations

import http.client
import ssl
from typing import Any

import pytest

_SNI = "edge1.live.mmcdn.com"


def _client_hello_alpn(ctx: ssl.SSLContext) -> list[bytes] | None:
    """The ALPN protocol list in ``ctx``'s ClientHello, or None if absent."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(incoming, outgoing, server_hostname=_SNI)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()  # writes the ClientHello, then waits for a reply
    data = outgoing.read()
    assert data[0] == 0x16, "not a TLS handshake record"
    hs = data[5:]  # skip the record header: type(1) version(2) length(2)
    assert hs[0] == 0x01, "first handshake message is not a ClientHello"
    p = 4 + 2 + 32  # msg type(1) + length(3), legacy_version(2), random(32)
    p += 1 + hs[p]  # session id
    p += 2 + int.from_bytes(hs[p:p + 2], "big")  # cipher suites
    p += 1 + hs[p]  # compression methods
    end = p + 2 + int.from_bytes(hs[p:p + 2], "big")
    p += 2
    while p < end:
        etype = int.from_bytes(hs[p:p + 2], "big")
        elen = int.from_bytes(hs[p + 2:p + 4], "big")
        p += 4
        if etype == 0x0010:  # application_layer_protocol_negotiation
            body = hs[p:p + elen]
            protos: list[bytes] = []
            q = 2  # skip the protocol-list length
            while q < len(body):
                n = body[q]
                protos.append(bytes(body[q + 1:q + 1 + n]))
                q += 1 + n
            return protos
        p += elen
    return None


def test_parser_control_sees_no_alpn_on_a_plain_default_context() -> None:
    """Negative control: a bare create_default_context() offers no ALPN, so a
    parser that always says 'present' cannot pass the real test."""
    assert _client_hello_alpn(ssl.create_default_context()) is None


def test_parser_control_sees_alpn_when_it_is_set() -> None:
    """Positive control: the parser finds ALPN when it IS on the wire."""
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    assert _client_hello_alpn(ctx) == [b"http/1.1"]


def test_pooled_edge_connection_offers_alpn_http11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The context _pool_get hands to HTTPSConnection (the call site every
    master / chunklist / segment fetch goes through) must offer ALPN, or the
    CDN answers 403 to every fresh stream."""
    from resources.lib import hls_proxy as hp

    captured: dict[str, Any] = {}

    class _Recorder:
        def __init__(self, *_a: Any, **kw: Any) -> None:
            captured.update(kw)

    monkeypatch.setattr(http.client, "HTTPSConnection", _Recorder)
    hp._pool_clear()
    hp._pool_get("https", _SNI, 443, 5.0)
    ctx = captured.get("context")
    assert isinstance(ctx, ssl.SSLContext), "pool must pass an explicit context"
    assert _client_hello_alpn(ctx) == [b"http/1.1"]


def test_pooled_context_never_offers_h2() -> None:
    """http.client speaks HTTP/1.1 only. Offering h2 would let the edge pick
    it and every fetch would then fail to parse, so ALPN must be http/1.1
    ALONE -- exactly what the stdlib offers for its own contexts."""
    from resources.lib import hls_proxy as hp

    assert _client_hello_alpn(hp._SSL_CTX) == [b"http/1.1"]


def test_pooled_context_still_verifies_certificates() -> None:
    """Adding ALPN must not weaken TLS: hostname check + CERT_REQUIRED stay."""
    from resources.lib import hls_proxy as hp

    assert hp._SSL_CTX.verify_mode == ssl.CERT_REQUIRED
    assert hp._SSL_CTX.check_hostname is True
