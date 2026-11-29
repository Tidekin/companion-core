"""Transport fragmentation must not multiply private authorization round trips."""

import asyncio

import httpx
import pytest

from companion_meme_sources import DiscoveryLimits, Usage
from companion_meme_sources import fetch as fetch_module
from companion_meme_sources.fetch import PublicFetcher
from companion_onebot_bridge.meme_runtime import MemeRuntime, failure_diagnostic
from companion_onebot_bridge.meme_semantic_http import SemanticHTTP
from tests.conftest import run
from tests.support.meme_runtime import RULE
from tests.support.native_meme import NativeCase
from tests.support.next_memes_discovery import resolver


@pytest.mark.parametrize("case", ["success", "budget", "started", "read_error"])
def test_fallback_only_retries_a_pre_request_connect_failure(case):
    addresses = ["2606:4700:4700::1111", "1.1.1.1"]
    attempted = []

    async def resolve(*args):
        return addresses

    async def check():
        pass

    async def handle(request):
        attempted.append(request.url.host)
        assert request.headers["Host"] == request.extensions["sni_hostname"] == "example.org"
        if len(attempted) == 1:
            if case == "started":
                await request.extensions["trace"]("http11.send_request_headers.started", {})
            if case == "read_error":
                raise httpx.ReadError("mock lost response")
            raise httpx.ConnectError("mock unreachable address")
        return httpx.Response(200, content=b"image")

    usage = Usage()
    fetcher = PublicFetcher(DiscoveryLimits(requests=1 if case == "budget" else 2), usage,
                            check, resolver=resolve, transport=httpx.MockTransport(handle))
    task = fetcher.get("https://example.org/a.png", 64)
    if case == "success":
        result = run(task)
        assert result.data == b"image" and result.evidence.hops[0].address == addresses[1]
        assert attempted == addresses
    else:
        error = {"budget": ValueError, "started": httpx.ConnectError, "read_error": httpx.ReadError}
        with pytest.raises(error[case]):
            run(task)
        assert attempted == addresses[:1]
    assert usage.requests == len(attempted)


def test_fragmented_body_finishes_with_bounded_authorization_latency(monkeypatch):
    original_timeout = asyncio.timeout
    monkeypatch.setattr(fetch_module.asyncio, "timeout", lambda seconds: original_timeout(0.15))
    body = b"a" * 16384
    usage = Usage()

    class Fragments(httpx.AsyncByteStream):
        async def __aiter__(self):
            for start in range(0, len(body), 128):
                yield body[start:start + 128]

    async def private_check():
        await asyncio.sleep(0.005)

    fetcher = PublicFetcher(DiscoveryLimits(), usage, private_check,
        resolver=resolver, transport=httpx.MockTransport(lambda request: httpx.Response(
            200, stream=Fragments(), headers={"content-type": "application/json"})))
    result = run(fetcher.get("https://example.org/listing", 65536))
    assert result.data == body
    assert usage.requests == 1 and usage.download_bytes == len(body)


@pytest.mark.parametrize("failure", ["partial", "cancel", "limit", "withdrawn"])
def test_buffered_reads_retain_observed_usage_and_never_issue_invalid_evidence(failure):
    usage = Usage()
    stopped = False
    closed = False
    observed = 0

    class Fragments(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal stopped, observed
            for index in range(100):
                if index == 3 and failure in {"partial", "cancel"}:
                    if failure == "cancel":
                        raise asyncio.CancelledError()
                    raise httpx.ReadError("synthetic partial body")
                stopped = failure == "withdrawn"
                observed += 128
                yield b"a" * 128

        async def aclose(self):
            nonlocal closed
            closed = True

    async def check():
        if stopped:
            raise ValueError("RECALLED")

    fetcher = PublicFetcher(DiscoveryLimits(), usage, check, resolver=resolver,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Fragments())))
    error = {"partial": httpx.ReadError, "cancel": asyncio.CancelledError,
             "limit": ValueError, "withdrawn": ValueError}[failure]
    with pytest.raises(error):
        run(fetcher.get("https://example.org/listing", 300 if failure == "limit" else 65536))
    assert closed and usage.download_bytes == observed > 0
    assert fetcher._issued == []


def test_native_profile_uses_one_current_authorization_at_dispatch(core, tmp_path):
    fixture = NativeCase(core, tmp_path, rules=(RULE,), semantic=True)
    runtime = MemeRuntime(fixture.owner)
    checks = []

    async def scenario():
        async with fixture.client(runtime) as client:
            async def observe(request):
                if request.url.path == "/internal/v1/owner-authority/check":
                    checks.append(request.url.path)

            client.event_hooks["request"].append(observe)
            result = await SemanticHTTP(runtime.window, client,
                check=runtime._owner_check).profile()
            assert result[0].model_version and result[1].dimensions == 512

    try:
        run(scenario())
        assert len(checks) == 1
    finally:
        fixture.spool.close()


@pytest.mark.parametrize("error,reason", [
    (TimeoutError("secret text"), "TIMEOUT"),
    (httpx.ReadError("secret endpoint"), "HTTP_TRANSPORT"),
    (ValueError("private source"), "CHECK_REJECTED"),
    (RuntimeError("private body"), "INTERNAL_ERROR"),
])
def test_failure_diagnostics_never_export_exception_text(error, reason):
    assert failure_diagnostic(error) == {"reason": reason}


def test_fragmented_acquisition_caption_retrieval_and_native_qq_image(core, tmp_path, monkeypatch):
    from tests.support import meme_semantic_integration as integration

    original = integration.public_transport

    class Fragments(httpx.AsyncByteStream):
        def __init__(self, body):
            self.body = body

        async def __aiter__(self):
            for byte in self.body:
                yield bytes([byte])

    def public_transport(calls, **kwargs):
        delegate = original(calls, **kwargs)

        async def handle(request):
            response = await delegate.handle_async_request(request)
            return httpx.Response(response.status_code, headers=response.headers,
                stream=Fragments(await response.aread()))

        return httpx.MockTransport(handle)

    monkeypatch.setattr(integration, "public_transport", public_transport)
    integration.check_signed_caption_and_delivery(
        core, tmp_path, handoff=False, deferred=False, delayed=False)
