"""Unit tests for the Cathedral confidential sandbox provider."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from sandbox_bench import providers as _providers  # noqa: F401
from sandbox_bench.cli import load_api_keys
from sandbox_bench.pricing import PROVIDER_RATES, estimate_sandbox_cost
from sandbox_bench.provider import get_provider, list_providers
from sandbox_bench.providers.cathedral import (
    _INLINE_WRITE_SCRIPT,
    _SMART_READ_SCRIPT,
    DEFAULT_BASE_URL,
    DEFAULT_HARDWARE,
    DEFAULT_TEMPLATE,
    CathedralAPIError,
    CathedralProvider,
    _compute_max_spend_usd,
)


def test_embedded_helper_scripts_compile() -> None:
    """Embedded guest helper scripts are valid Python."""
    compile(_INLINE_WRITE_SCRIPT, "<inline_write>", "exec")
    compile(_SMART_READ_SCRIPT, "<smart_read>", "exec")


def test_registration_metadata_and_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider is registered with full discoverability metadata and $0.01/hr pricing."""
    assert "cathedral" in list_providers()
    cls = get_provider("cathedral")
    assert cls is CathedralProvider

    provider = cls()
    assert provider.name == "cathedral"
    assert provider.info.name == "Cathedral"
    assert provider.info.docs_url == "https://cathedral.computer/docs/"
    assert provider.info.pricing_url == "https://cathedral.computer/docs/pricing/"
    assert provider.info.mcp_server is True
    assert provider.info.openapi_spec is True
    assert provider.info.llms_txt is True
    assert provider.get_discoverability_score() == 5.0

    assert PROVIDER_RATES["cathedral"] == pytest.approx(0.0000028)
    assert estimate_sandbox_cost("cathedral", 3600.0) == pytest.approx(0.01008, rel=1e-3)

    monkeypatch.setenv("CATHEDRAL_API_KEY", "test-key-placeholder")
    keys = load_api_keys()
    assert keys["cathedral"] == "test-key-placeholder"


def test_compute_max_spend_usd() -> None:
    """max_spend_usd always covers the create hold across lifetimes and templates."""
    assert float(_compute_max_spend_usd("sealed-2x4", 300)) >= 0.02
    assert float(_compute_max_spend_usd("sealed-2x4", 86400)) >= 0.24
    assert float(_compute_max_spend_usd("sealed-4x8", 3600)) >= 0.02


@pytest.mark.asyncio
async def test_authenticate_success_and_validation() -> None:
    """authenticate validates Bearer auth, checks scopes, and handles failures cleanly."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("Authorization") == "Bearer bad-key":
            return httpx.Response(
                401,
                json={"error": "Not signed in", "failed_by": "you", "billed": False},
            )
        if request.headers.get("Authorization") == "Bearer limited-key":
            return httpx.Response(200, json={"scopes": ["billing:read"]})
        return httpx.Response(
            200,
            json={"scopes": ["sandboxes:control", "billing:read"]},
        )

    provider = CathedralProvider(transport=httpx.MockTransport(handler))

    with pytest.raises(ValueError):
        await provider.authenticate("")

    with pytest.raises(CathedralAPIError) as exc_info:
        await provider.authenticate("bad-key")
    assert exc_info.value.status_code == 401
    assert exc_info.value.failed_by == "you"
    assert exc_info.value.billed is False

    with pytest.raises(CathedralAPIError) as scope_exc:
        await provider.authenticate("limited-key")
    assert scope_exc.value.status_code == 403
    assert scope_exc.value.error_code == "insufficient_scope"

    provider.reset_api_calls()
    await provider.authenticate("valid-key")
    assert provider.api_calls == 1
    assert seen[-1].url == httpx.URL(f"{DEFAULT_BASE_URL}/v1/account")
    assert seen[-1].headers["Authorization"] == "Bearer valid-key"
    assert "sandbox-bench" in seen[-1].headers["User-Agent"]
    await provider.aclose()


@pytest.mark.asyncio
async def test_create_sandbox_immediate_and_polled() -> None:
    """create_sandbox sends amd_sev_snp + sealed-2x4 and polls when state is creating."""
    create_bodies: list[dict[str, Any]] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"scopes": ["sandboxes:control"]})
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            assert request.headers.get("Idempotency-Key")
            body = json.loads(request.content.decode("utf-8"))
            create_bodies.append(body)
            if len(create_bodies) == 1:
                return httpx.Response(
                    202,
                    json={"id": "sbx-instant", "state": "running", "template": body["template"]},
                )
            return httpx.Response(
                202,
                json={"id": "sbx-polled", "state": "creating", "template": body["template"]},
            )
        if request.method == "GET" and request.url.path == "/v1/sandboxes/sbx-polled":
            poll_count += 1
            state = "running" if poll_count >= 2 else "creating"
            return httpx.Response(200, json={"id": "sbx-polled", "state": state})
        return httpx.Response(404, json={"error": "not_found"})

    provider = CathedralProvider(
        transport=httpx.MockTransport(handler),
        poll_interval_seconds=0.01,
    )
    await provider.authenticate("valid-key")

    sbx1 = await provider.create_sandbox(timeout_seconds=300)
    assert sbx1 == "sbx-instant"
    assert create_bodies[0]["required_hardware"] == DEFAULT_HARDWARE
    assert create_bodies[0]["template"] == DEFAULT_TEMPLATE
    assert create_bodies[0]["network"] == "internet"
    assert create_bodies[0]["lifetime_seconds"] == 300
    assert float(create_bodies[0]["max_spend_usd"]) >= 0.02

    sbx2 = await provider.create_sandbox(image="ghcr.io/example/custom:1", timeout_seconds=600)
    assert sbx2 == "sbx-polled"
    assert poll_count == 2
    assert create_bodies[1]["image"] == "ghcr.io/example/custom:1"
    assert create_bodies[1]["template"] == DEFAULT_TEMPLATE

    await provider.aclose()


@pytest.mark.asyncio
async def test_execute_sync_and_background() -> None:
    """execute uses sync /exec for <=45s and background /execs + poll for >45s."""
    requests_seen: list[tuple[str, str, dict[str, Any] | None]] = []
    bg_polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal bg_polls
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        requests_seen.append((request.method, str(request.url.path), body))

        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"scopes": ["sandboxes:control"]})
        if request.url.path == "/v1/sandboxes/sbx-1/exec":
            assert request.headers.get("X-Cathedral-Unsealed") == "1"
            cmd = body["command"]
            if cmd[0] == "python3":
                return httpx.Response(
                    200,
                    json={"stdout": "hi\n", "stderr": "", "exit_code": 0, "timed_out": False},
                )
            return httpx.Response(
                200,
                json={"stdout": "", "stderr": "boom", "exit_code": 2, "timed_out": False},
            )
        if request.method == "POST" and request.url.path == "/v1/sandboxes/sbx-1/execs":
            assert request.headers.get("Idempotency-Key")
            assert request.headers.get("X-Cathedral-Unsealed") == "1"
            return httpx.Response(
                202,
                json={"exec_id": "exec-99", "state": "running", "poll_after_s": 0.01},
            )
        if request.method == "GET" and request.url.path == "/v1/sandboxes/sbx-1/execs/exec-99":
            bg_polls += 1
            if bg_polls == 1:
                return httpx.Response(200, json={"state": "running", "poll_after_s": 0.01})
            return httpx.Response(
                200,
                json={"state": "exited", "stdout": "done\n", "stderr": "", "exit_code": 0},
            )
        return httpx.Response(404)

    provider = CathedralProvider(transport=httpx.MockTransport(handler))
    await provider.authenticate("valid-key")

    stdout, stderr, rc = await provider.execute("sbx-1", "print('hi')", language="python")
    assert (stdout, stderr, rc) == ("hi\n", "", 0)

    stdout2, stderr2, rc2 = await provider.execute_command("sbx-1", "false")
    assert (stdout2, stderr2, rc2) == ("", "boom", 2)

    stdout3, stderr3, rc3 = await provider.execute_command(
        "sbx-1", "sleep 1 && echo done", timeout_seconds=120
    )
    assert (stdout3, stderr3, rc3) == ("done\n", "", 0)
    assert bg_polls == 2

    await provider.aclose()


@pytest.mark.asyncio
async def test_file_io_work_inline_and_staged() -> None:
    """write_file/read_file support native /work, small /tmp inline, and large /tmp staging."""
    work_store: dict[str, bytes] = {}
    tmp_store: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"scopes": ["sandboxes:control"]})

        if request.url.path == "/v1/sandboxes/sbx-1/files":
            assert request.headers.get("X-Cathedral-Unsealed") == "1"
            path = request.url.params["path"]
            if request.method == "PUT":
                work_store[path] = request.content
                return httpx.Response(204)
            if request.method == "GET":
                if path not in work_store:
                    return httpx.Response(404, json={"error": "file_not_found"})
                return httpx.Response(200, content=work_store[path])

        if request.url.path == "/v1/sandboxes/sbx-1/exec":
            body = json.loads(request.content.decode("utf-8"))
            cmd = body["command"]
            # Inline write
            if cmd[0] == "python3" and body.get("stdin") is not None:
                target = cmd[3]
                tmp_store[target] = base64.b64decode(body["stdin"])
                return httpx.Response(200, json={"stdout": "", "stderr": "", "exit_code": 0})
            # Staged move
            if cmd[0] == "sh" and "mv -f" in cmd[2]:
                stage_path, target = cmd[4], cmd[5]
                tmp_store[target] = work_store.pop(stage_path)
                return httpx.Response(200, json={"stdout": "", "stderr": "", "exit_code": 0})
            # Smart read
            if cmd[0] == "python3" and len(cmd) >= 6:
                target, stage_path, limit = cmd[3], cmd[4], int(cmd[5])
                if target not in tmp_store:
                    return httpx.Response(200, json={"stdout": "", "stderr": "", "exit_code": 44})
                data = tmp_store[target]
                if len(data) <= limit:
                    out = "INLINE:" + base64.b64encode(data).decode("ascii")
                else:
                    work_store[stage_path] = data
                    out = "STAGED:" + stage_path
                return httpx.Response(200, json={"stdout": out, "stderr": "", "exit_code": 0})
            # Cleanup rm
            if cmd[0] == "rm":
                work_store.pop(cmd[3], None)
                return httpx.Response(200, json={"stdout": "", "stderr": "", "exit_code": 0})

        return httpx.Response(404)

    provider = CathedralProvider(transport=httpx.MockTransport(handler))
    await provider.authenticate("valid-key")

    # 1. Native /work text + binary
    await provider.write_file("sbx-1", "/work/hello.txt", "hello cathedral")
    assert await provider.read_file("sbx-1", "/work/hello.txt") == "hello cathedral"

    binary_payload = b"\x80\x81\xfe\xff"
    await provider.write_file("sbx-1", "/work/blob.bin", binary_payload)
    assert await provider.read_file("sbx-1", "/work/blob.bin") == binary_payload

    # 2. Small /tmp file (inline 1-call path)
    await provider.write_file("sbx-1", "/tmp/sandbox-bench-test.txt", "small tmp content")
    assert await provider.read_file("sbx-1", "/tmp/sandbox-bench-test.txt") == "small tmp content"

    # 3. Large /tmp file (>64 KiB staged through /work and cleaned up)
    large_text = "x" * (80 * 1024)
    await provider.write_file("sbx-1", "/tmp/large.txt", large_text)
    assert await provider.read_file("sbx-1", "/tmp/large.txt") == large_text
    assert all(not k.startswith("/work/.sandbox-bench-") for k in work_store)

    # 4. Missing file raises FileNotFoundError
    with pytest.raises(FileNotFoundError):
        await provider.read_file("sbx-1", "/work/missing.txt")
    with pytest.raises(FileNotFoundError):
        await provider.read_file("sbx-1", "/tmp/missing.txt")

    await provider.aclose()


@pytest.mark.asyncio
async def test_status_destroy_and_edge_errors() -> None:
    """get_status, destroy (idempotent 202/404), and structured/non-JSON error parsing work."""
    deleted = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deleted
        if request.url.path == "/v1/account":
            return httpx.Response(200, json={"scopes": ["sandboxes:control"]})
        if request.method == "GET" and request.url.path == "/v1/sandboxes/sbx-1":
            state = "deleted" if deleted else "running"
            return httpx.Response(200, json={"id": "sbx-1", "state": state})
        if request.method == "DELETE" and request.url.path == "/v1/sandboxes/sbx-1":
            assert request.headers.get("Idempotency-Key")
            if deleted:
                return httpx.Response(404, json={"error": "sandbox_not_found"})
            deleted = True
            return httpx.Response(202, json={"id": "sbx-1", "state": "deleting"})
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(
                503,
                headers={"Retry-After": "12"},
                json={
                    "error": "sealed_capacity_unavailable",
                    "failed_by": "cathedral",
                    "billed": False,
                    "retry_after_s": 12,
                    "detail": {"error": "sealed_capacity_unavailable", "message": "Pool busy"},
                },
            )
        return httpx.Response(502, text="<html>502 Bad Gateway</html>")

    provider = CathedralProvider(transport=httpx.MockTransport(handler))
    await provider.authenticate("valid-key")

    assert await provider.get_status("sbx-1") == "running"
    await provider.destroy("sbx-1")
    assert await provider.get_status("sbx-1") == "deleted"
    # Second destroy is idempotent on 404
    await provider.destroy("sbx-1")

    with pytest.raises(CathedralAPIError) as cap_err:
        await provider.create_sandbox()
    assert cap_err.value.status_code == 503
    assert cap_err.value.error_code == "sealed_capacity_unavailable"
    assert cap_err.value.failed_by == "cathedral"
    assert cap_err.value.billed is False
    assert cap_err.value.retry_after_s == 12

    with pytest.raises(CathedralAPIError) as edge_err:
        await provider.execute_command("sbx-unknown", "echo hi")
    assert edge_err.value.status_code == 502
    assert "502 Bad Gateway" in str(edge_err.value)

    await provider.aclose()
