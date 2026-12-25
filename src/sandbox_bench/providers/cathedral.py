"""Cathedral confidential sandbox provider implementation (AMD SEV-SNP)."""

from __future__ import annotations

import asyncio
import base64
import os
import posixpath
import uuid
from typing import Any, Optional

import httpx

from ..provider import ProviderInfo, SandboxProvider, register_provider

DEFAULT_BASE_URL = "https://cathedral.computer"
DEFAULT_TEMPLATE = "sealed-2x4"
DEFAULT_HARDWARE = "amd_sev_snp"
DEFAULT_NETWORK = "internet"

MIN_LIFETIME_SECONDS = 60
MAX_LIFETIME_SECONDS = 86400
SYNC_EXEC_MAX_TIMEOUT_SECONDS = 45
MAX_BACKGROUND_EXEC_TIMEOUT_SECONDS = 14400
INLINE_WRITE_LIMIT_BYTES = 64 * 1024
INLINE_READ_LIMIT_BYTES = 48 * 1024

TEMPLATE_HOURLY_RATES: dict[str, float] = {
    "sealed-1x2": 0.005,
    "sealed-2x4": 0.01,
    "sealed-4x8": 0.02,
    "sealed-6x12": 0.03,
    "sealed-8x16": 0.04,
    "sealed-12x24": 0.06,
}

_INLINE_WRITE_SCRIPT = (
    "import base64, os, sys; "
    "p = sys.argv[1]; "
    "d = os.path.dirname(p); "
    "d and os.makedirs(d, exist_ok=True); "
    "open(p, 'wb').write(base64.b64decode(sys.stdin.read()))"
)

_SMART_READ_SCRIPT = (
    "import base64, os, shutil, sys\n"
    "p, stage, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
    "if not os.path.exists(p):\n"
    "    sys.exit(44)\n"
    "if os.path.getsize(p) <= limit:\n"
    "    sys.stdout.write('INLINE:' + base64.b64encode(open(p, 'rb').read()).decode('ascii'))\n"
    "else:\n"
    "    os.makedirs(os.path.dirname(stage), exist_ok=True)\n"
    "    shutil.copyfile(p, stage)\n"
    "    sys.stdout.write('STAGED:' + stage)\n"
)


class CathedralAPIError(RuntimeError):
    """Structured error raised when a Cathedral API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_code: Optional[str] = None,
        failed_by: Optional[str] = None,
        billed: Optional[bool] = None,
        retry_after_s: Optional[float] = None,
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.failed_by = failed_by
        self.billed = billed
        self.retry_after_s = retry_after_s
        self.detail = detail


def _parse_api_error(response: httpx.Response) -> CathedralAPIError:
    """Parse Cathedral JSON or edge error responses into CathedralAPIError."""
    status = response.status_code
    error_code: Optional[str] = None
    failed_by: Optional[str] = None
    billed: Optional[bool] = None
    retry_after_s: Optional[float] = None
    detail: Any = None
    message = f"Cathedral API error (HTTP {status})"

    retry_header = response.headers.get("Retry-After")
    if retry_header:
        try:
            retry_after_s = float(retry_header)
        except ValueError:
            pass

    try:
        body = response.json()
    except ValueError:
        text = (response.text or "").strip()
        snippet = text[:200] if text else "non-JSON response"
        return CathedralAPIError(
            f"Cathedral API error (HTTP {status}): {snippet}",
            status_code=status,
            retry_after_s=retry_after_s,
            detail=snippet,
        )

    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            error_code = detail.get("error") or body.get("error")
            failed_by = body.get("failed_by", detail.get("failed_by"))
            billed = body.get("billed", detail.get("billed"))
            if body.get("retry_after_s") is not None:
                retry_after_s = body.get("retry_after_s")
            elif detail.get("retry_after_s") is not None:
                retry_after_s = detail.get("retry_after_s")
            msg_text = detail.get("message") or body.get("message") or error_code
        else:
            error_code = body.get("error")
            failed_by = body.get("failed_by")
            billed = body.get("billed")
            if body.get("retry_after_s") is not None:
                retry_after_s = body.get("retry_after_s")
            msg_text = (
                body.get("message")
                or (detail if isinstance(detail, str) else None)
                or error_code
            )

        if error_code and msg_text and msg_text != error_code:
            message = f"Cathedral API error (HTTP {status}, {error_code}): {msg_text}"
        elif msg_text:
            message = f"Cathedral API error (HTTP {status}): {msg_text}"

    return CathedralAPIError(
        message,
        status_code=status,
        error_code=error_code,
        failed_by=failed_by,
        billed=billed,
        retry_after_s=retry_after_s,
        detail=detail,
    )


def _normalize_posix_path(path: str) -> str:
    """Normalize a sandbox file path to an absolute POSIX path."""
    if not path:
        raise ValueError("File path must not be empty")
    if not path.startswith("/"):
        path = posixpath.join("/work", path)
    return posixpath.normpath(path)


def _is_work_path(norm_path: str) -> bool:
    """Return True if normalized POSIX path is inside /work."""
    return norm_path.startswith("/work/")


def _compute_max_spend_usd(template: str, lifetime_seconds: int) -> str:
    """Compute a max_spend_usd cap that covers the create hold with headroom."""
    hourly_rate = TEMPLATE_HOURLY_RATES.get(template, TEMPLATE_HOURLY_RATES[DEFAULT_TEMPLATE])
    estimated_hold = hourly_rate * (lifetime_seconds / 3600.0)
    # Match catalog create_hint floor ($0.02 for sealed-2x4) while covering any valid lifetime.
    floor = max(0.02, round(hourly_rate * 2.0, 4))
    cap = min(1000.0, max(floor, round(estimated_hold * 1.25 + 0.005, 4)))
    return f"{cap:.4f}".rstrip("0").rstrip(".")


class CathedralProvider(SandboxProvider):
    """Cathedral confidential sandbox provider (AMD SEV-SNP)."""

    name = "cathedral"
    info = ProviderInfo(
        name="Cathedral",
        description=(
            "Confidential AMD SEV-SNP sandboxes for AI agents ($0.01/hr for 2 vCPU / 4 GiB)"
        ),
        docs_url="https://cathedral.computer/docs/",
        pricing_url="https://cathedral.computer/docs/pricing/",
        mcp_server=True,
        openapi_spec=True,
        llms_txt=True,
    )

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        template: Optional[str] = None,
        network: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        poll_interval_seconds: float = 0.5,
        ready_timeout_seconds: float = 120.0,
    ) -> None:
        self._base_url = (
            base_url
            or os.environ.get("CATHEDRAL_BASE_URL")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        self._template = (
            template
            or os.environ.get("CATHEDRAL_TEMPLATE")
            or DEFAULT_TEMPLATE
        )
        self._network = (
            network
            or os.environ.get("CATHEDRAL_NETWORK")
            or DEFAULT_NETWORK
        )
        self._transport = transport
        self._poll_interval = poll_interval_seconds
        self._ready_timeout = ready_timeout_seconds
        self._api_key: Optional[str] = None
        self._client: Optional[httpx.AsyncClient] = None
        self._sandboxes: dict[str, dict[str, Any]] = {}

    def _require_client(self) -> httpx.AsyncClient:
        """Return the authenticated httpx client or raise RuntimeError."""
        if self._client is None:
            raise RuntimeError("CathedralProvider is not authenticated; call authenticate() first")
        return self._client

    @staticmethod
    def _new_idempotency_key(prefix: str) -> str:
        """Generate an API-compliant idempotency key (8-128 chars)."""
        return f"sb-{prefix}-{uuid.uuid4().hex}"

    @staticmethod
    def _unsealed_headers(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        """Headers for explicit plaintext API operations on confidential sandboxes."""
        headers = {"X-Cathedral-Unsealed": "1"}
        if extra:
            headers.update(extra)
        return headers

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def authenticate(self, api_key: str) -> None:
        """Authenticate with Cathedral using a Bearer API key."""
        if not api_key or not api_key.strip():
            raise ValueError("Cathedral API key required (CATHEDRAL_API_KEY)")

        if self._client is not None:
            await self._client.aclose()

        self._api_key = api_key.strip()
        client_kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "headers": {
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": "sandbox-bench-cathedral/0.1.0",
                "X-Cathedral-Client": "sandbox-bench/0.1.0",
            },
            "timeout": httpx.Timeout(60.0, connect=15.0),
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        self._client = httpx.AsyncClient(**client_kwargs)

        resp = await self._client.get("/v1/account")
        self._count_api_call()
        if resp.status_code >= 400:
            err = _parse_api_error(resp)
            await self.aclose()
            raise err

        data = resp.json() if resp.content else {}
        scopes = data.get("scopes") if isinstance(data, dict) else None
        if isinstance(scopes, list) and scopes and "sandboxes:control" not in scopes:
            await self.aclose()
            raise CathedralAPIError(
                "Cathedral API key lacks required 'sandboxes:control' scope",
                status_code=403,
                error_code="insufficient_scope",
                failed_by="you",
                billed=False,
            )

    async def create_sandbox(
        self,
        image: Optional[str] = None,
        timeout_seconds: int = 300,
    ) -> str:
        """Create a confidential AMD SEV-SNP sandbox on Cathedral."""
        client = self._require_client()

        lifetime = max(MIN_LIFETIME_SECONDS, min(MAX_LIFETIME_SECONDS, int(timeout_seconds)))
        template = self._template
        custom_image: Optional[str] = None
        if image:
            if image in TEMPLATE_HOURLY_RATES or image.startswith("sealed-"):
                template = image
            else:
                custom_image = image

        payload: dict[str, Any] = {
            "required_hardware": DEFAULT_HARDWARE,
            "template": template,
            "network": self._network,
            "lifetime_seconds": lifetime,
            "max_spend_usd": _compute_max_spend_usd(template, lifetime),
            "labels": {"source": "sandbox-bench"},
        }
        if custom_image:
            payload["image"] = custom_image

        resp = await client.post(
            "/v1/sandboxes",
            json=payload,
            headers={"Idempotency-Key": self._new_idempotency_key("create")},
        )
        self._count_api_call()
        if resp.status_code >= 400:
            raise _parse_api_error(resp)

        data = resp.json()
        sandbox_id = data.get("id")
        if not sandbox_id:
            raise RuntimeError(f"Cathedral create response missing sandbox id: {data}")

        state = data.get("state", "")
        if state != "running":
            data = await self._wait_until_running(sandbox_id, initial_state=state)

        self._sandboxes[sandbox_id] = data
        return sandbox_id

    async def _wait_until_running(
        self,
        sandbox_id: str,
        *,
        initial_state: str,
    ) -> dict[str, Any]:
        """Poll GET /v1/sandboxes/{id} until state becomes 'running'."""
        client = self._require_client()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._ready_timeout
        state = initial_state
        delay = self._poll_interval

        while state != "running":
            if state in ("failed", "deleted", "deleting", "stopped"):
                raise CathedralAPIError(
                    f"Cathedral sandbox {sandbox_id} entered terminal state '{state}'",
                    status_code=500,
                    error_code="sandbox_create_failed",
                )
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for Cathedral sandbox {sandbox_id} to reach 'running' "
                    f"(last state: {state!r})"
                )

            await asyncio.sleep(delay)
            delay = min(2.0, delay * 1.5)

            resp = await client.get(f"/v1/sandboxes/{sandbox_id}")
            self._count_api_call()
            if resp.status_code >= 400:
                raise _parse_api_error(resp)

            data = resp.json()
            state = data.get("state", "")
            if state == "running":
                return data
            if state == "failed":
                err_code = data.get("error_code") or "sandbox_create_failed"
                raise CathedralAPIError(
                    f"Cathedral sandbox {sandbox_id} failed during creation ({err_code})",
                    status_code=500,
                    error_code=err_code,
                    billed=data.get("billed"),
                    detail=data,
                )

        return {"id": sandbox_id, "state": "running"}

    async def _exec_argv(
        self,
        sandbox_id: str,
        command: list[str],
        *,
        timeout_seconds: int = 30,
        stdin: Optional[str] = None,
    ) -> tuple[str, str, int]:
        """Execute an argv command via sync exec (<=45s) or background exec (>45s)."""
        timeout_int = max(1, int(timeout_seconds))
        if timeout_int <= SYNC_EXEC_MAX_TIMEOUT_SECONDS:
            return await self._exec_sync(
                sandbox_id,
                command,
                timeout_seconds=timeout_int,
                stdin=stdin,
            )
        return await self._exec_background(
            sandbox_id,
            command,
            timeout_seconds=min(MAX_BACKGROUND_EXEC_TIMEOUT_SECONDS, timeout_int),
            stdin=stdin,
        )

    async def _exec_sync(
        self,
        sandbox_id: str,
        command: list[str],
        *,
        timeout_seconds: int,
        stdin: Optional[str] = None,
    ) -> tuple[str, str, int]:
        """Run a synchronous command via POST /v1/sandboxes/{id}/exec."""
        client = self._require_client()
        body: dict[str, Any] = {
            "command": command,
            "timeout_seconds": timeout_seconds,
        }
        if stdin is not None:
            body["stdin"] = stdin

        resp = await client.post(
            f"/v1/sandboxes/{sandbox_id}/exec",
            json=body,
            headers=self._unsealed_headers(),
            timeout=httpx.Timeout(float(timeout_seconds) + 20.0, connect=15.0),
        )
        self._count_api_call()
        if resp.status_code >= 400:
            raise _parse_api_error(resp)

        data = resp.json()
        stdout = data.get("stdout") or ""
        stderr = data.get("stderr") or ""
        exit_code = data.get("exit_code")
        if exit_code is None:
            exit_code = 124 if data.get("timed_out") else 0
        return (stdout, stderr, int(exit_code))

    async def _exec_background(
        self,
        sandbox_id: str,
        command: list[str],
        *,
        timeout_seconds: int,
        stdin: Optional[str] = None,
    ) -> tuple[str, str, int]:
        """Run a long command (>45s) via POST /execs and long-poll GET /execs/{exec_id}."""
        client = self._require_client()
        body: dict[str, Any] = {
            "command": command,
            "timeout_seconds": timeout_seconds,
        }
        if stdin is not None:
            body["stdin"] = stdin

        resp = await client.post(
            f"/v1/sandboxes/{sandbox_id}/execs",
            json=body,
            headers=self._unsealed_headers(
                {"Idempotency-Key": self._new_idempotency_key("exec")}
            ),
        )
        self._count_api_call()
        if resp.status_code >= 400:
            raise _parse_api_error(resp)

        start_data = resp.json()
        exec_id = start_data.get("exec_id") or start_data.get("id")
        if not exec_id:
            raise RuntimeError(f"Cathedral background exec missing exec_id: {start_data}")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout_seconds) + 30.0
        state = start_data.get("state", "running")
        data = start_data

        while state in ("running", "queued", "pending"):
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for Cathedral background exec {exec_id}"
                )
            poll_resp = await client.get(
                f"/v1/sandboxes/{sandbox_id}/execs/{exec_id}",
                params={"wait": 25},
                timeout=httpx.Timeout(45.0, connect=15.0),
            )
            self._count_api_call()
            if poll_resp.status_code >= 400:
                raise _parse_api_error(poll_resp)
            data = poll_resp.json()
            state = data.get("state", "")
            if state in ("running", "queued", "pending"):
                poll_after = float(data.get("poll_after_s") or 0.5)
                if poll_after > 0:
                    await asyncio.sleep(min(poll_after, 2.0))

        stdout = data.get("stdout") or ""
        stderr = data.get("stderr") or ""
        exit_code = data.get("exit_code")
        if exit_code is None:
            exit_code = 124 if state in ("timed_out", "timeout") else 1
        return (stdout, stderr, int(exit_code))

    async def execute(
        self,
        sandbox_id: str,
        code: str,
        language: str = "python",
        timeout_seconds: int = 30,
    ) -> tuple[str, str, int]:
        """Execute code in a Cathedral sandbox."""
        if language == "python":
            cmd = ["python3", "-c", code]
        elif language == "sh":
            cmd = ["sh", "-c", code]
        elif language == "bash":
            cmd = ["bash", "-c", code]
        else:
            cmd = [language, "-c", code]

        return await self._exec_argv(sandbox_id, cmd, timeout_seconds=timeout_seconds)

    async def execute_command(
        self,
        sandbox_id: str,
        command: str,
        timeout_seconds: int = 30,
    ) -> tuple[str, str, int]:
        """Execute a shell command in a Cathedral sandbox."""
        return await self._exec_argv(
            sandbox_id,
            ["bash", "-c", command],
            timeout_seconds=timeout_seconds,
        )

    async def _put_work_file(self, sandbox_id: str, work_path: str, raw: bytes) -> None:
        """Upload raw bytes directly to a /work path via PUT /v1/sandboxes/{id}/files."""
        client = self._require_client()
        resp = await client.put(
            f"/v1/sandboxes/{sandbox_id}/files",
            params={"path": work_path},
            content=raw,
            headers=self._unsealed_headers({"Content-Type": "application/octet-stream"}),
            timeout=httpx.Timeout(120.0, connect=15.0),
        )
        self._count_api_call()
        if resp.status_code >= 400:
            raise _parse_api_error(resp)

    async def _get_work_file(self, sandbox_id: str, work_path: str) -> bytes:
        """Download raw bytes directly from a /work path via GET /v1/sandboxes/{id}/files."""
        client = self._require_client()
        resp = await client.get(
            f"/v1/sandboxes/{sandbox_id}/files",
            params={"path": work_path},
            headers=self._unsealed_headers(),
            timeout=httpx.Timeout(120.0, connect=15.0),
        )
        self._count_api_call()
        if resp.status_code == 404:
            raise FileNotFoundError(f"File not found in sandbox {sandbox_id}: {work_path}")
        if resp.status_code >= 400:
            raise _parse_api_error(resp)
        return resp.content

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: str | bytes,
    ) -> None:
        """Write a file to a Cathedral sandbox.

        Paths under /work use the native files API directly. Paths outside /work
        (such as /tmp) are written atomically via inline exec for small files or
        staged through /work for large transfers.
        """
        norm_path = _normalize_posix_path(path)
        raw = content.encode("utf-8") if isinstance(content, str) else content

        if _is_work_path(norm_path):
            await self._put_work_file(sandbox_id, norm_path, raw)
            return

        if len(raw) <= INLINE_WRITE_LIMIT_BYTES:
            encoded = base64.b64encode(raw).decode("ascii")
            _, stderr, exit_code = await self._exec_sync(
                sandbox_id,
                ["python3", "-c", _INLINE_WRITE_SCRIPT, norm_path],
                timeout_seconds=30,
                stdin=encoded,
            )
            if exit_code != 0:
                raise RuntimeError(f"Failed to write {norm_path}: {stderr.strip()}")
            return

        stage_path = f"/work/.sandbox-bench-stage-{uuid.uuid4().hex}"
        await self._put_work_file(sandbox_id, stage_path, raw)
        try:
            _, stderr, exit_code = await self._exec_sync(
                sandbox_id,
                [
                    "sh",
                    "-c",
                    'mkdir -p -- "$(dirname -- "$2")" && mv -f -- "$1" "$2"',
                    "_",
                    stage_path,
                    norm_path,
                ],
                timeout_seconds=30,
            )
            if exit_code != 0:
                raise RuntimeError(f"Failed to move staged file to {norm_path}: {stderr.strip()}")
        except Exception:
            try:
                await self._exec_sync(
                    sandbox_id,
                    ["rm", "-f", "--", stage_path],
                    timeout_seconds=10,
                )
            except Exception:
                pass
            raise

    async def read_file(
        self,
        sandbox_id: str,
        path: str,
    ) -> str | bytes:
        """Read a file from a Cathedral sandbox.

        Returns UTF-8 str when valid UTF-8, or raw bytes for binary files.
        """
        norm_path = _normalize_posix_path(path)

        if _is_work_path(norm_path):
            raw = await self._get_work_file(sandbox_id, norm_path)
        else:
            stage_path = f"/work/.sandbox-bench-read-{uuid.uuid4().hex}"
            stdout, stderr, exit_code = await self._exec_sync(
                sandbox_id,
                [
                    "python3",
                    "-c",
                    _SMART_READ_SCRIPT,
                    norm_path,
                    stage_path,
                    str(INLINE_READ_LIMIT_BYTES),
                ],
                timeout_seconds=30,
            )
            if exit_code == 44:
                raise FileNotFoundError(f"File not found in sandbox {sandbox_id}: {norm_path}")
            if exit_code != 0:
                raise RuntimeError(f"Failed to read {norm_path}: {stderr.strip()}")

            if stdout.startswith("INLINE:"):
                raw = base64.b64decode(stdout[len("INLINE:") :])
            elif stdout.startswith("STAGED:"):
                try:
                    raw = await self._get_work_file(sandbox_id, stage_path)
                finally:
                    try:
                        await self._exec_sync(
                            sandbox_id,
                            ["rm", "-f", "--", stage_path],
                            timeout_seconds=10,
                        )
                    except Exception:
                        pass
            else:
                raise RuntimeError(f"Unexpected read response for {norm_path}: {stdout[:120]!r}")

        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw

    async def get_status(self, sandbox_id: str) -> str:
        """Get the current state of a Cathedral sandbox."""
        client = self._require_client()
        resp = await client.get(f"/v1/sandboxes/{sandbox_id}")
        self._count_api_call()
        if resp.status_code == 404:
            return "deleted"
        if resp.status_code >= 400:
            raise _parse_api_error(resp)
        data = resp.json()
        return str(data.get("state", "unknown"))

    async def destroy(self, sandbox_id: str) -> None:
        """Destroy a Cathedral sandbox and release any unused billing hold."""
        client = self._require_client()
        self._sandboxes.pop(sandbox_id, None)
        resp = await client.delete(
            f"/v1/sandboxes/{sandbox_id}",
            headers={"Idempotency-Key": self._new_idempotency_key("del")},
        )
        self._count_api_call()
        if resp.status_code == 404:
            return
        if resp.status_code >= 400:
            raise _parse_api_error(resp)


register_provider(CathedralProvider)
