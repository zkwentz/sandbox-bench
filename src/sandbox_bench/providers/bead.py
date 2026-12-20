"""bead provider using the public bead SDK."""

from __future__ import annotations

import shlex

from ..provider import ProviderInfo, SandboxProvider, register_provider


class BeadProvider(SandboxProvider):
    """Use the bead SDK's command and filesystem paths."""

    name = "bead"
    info = ProviderInfo(
        name="bead",
        description="Managed Linux microVM sandboxes for AI agents",
        docs_url="https://docs.bead.run/",
        pricing_url="https://bead.run/pricing.json",
        mcp_server=True,
        openapi_spec=True,
        llms_txt=True,
    )

    def __init__(self):
        self._sandboxes: dict[str, object] = {}
        self._api_key = None

    def _get(self, sandbox_id: str):
        sandbox = self._sandboxes.get(sandbox_id)
        if sandbox is None:
            raise RuntimeError(f"Sandbox {sandbox_id} not found")
        return sandbox

    async def authenticate(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("BEAD_API_KEY is required")
        self._api_key = api_key

    async def create_sandbox(
        self, image: str | None = None, timeout_seconds: int = 300
    ) -> str:
        if not self._api_key:
            raise RuntimeError("Call authenticate() with BEAD_API_KEY first")
        try:
            from beadrun import Sandbox
        except ImportError as exc:
            raise ImportError(
                "Install the bead extra: pip install sandbox-bench[bead]"
            ) from exc
        sandbox = Sandbox.create(
            image or "base",
            timeout=timeout_seconds,
            api_key=self._api_key,
            domain="bead.run",
        )
        self._count_api_call()
        self._sandboxes[sandbox.sandbox_id] = sandbox
        return sandbox.sandbox_id

    async def execute(
        self,
        sandbox_id: str,
        code: str,
        language: str = "python",
        timeout_seconds: int = 30,
    ) -> tuple[str, str, int]:
        sandbox = self._get(sandbox_id)
        if language == "python":
            command = f"python3 -c {shlex.quote(code)}"
        else:
            command = code
        result = sandbox.commands.run(command, timeout=timeout_seconds)
        self._count_api_call()
        return (result.stdout or "", result.stderr or "", result.exit_code)

    async def execute_command(
        self,
        sandbox_id: str,
        command: str,
        timeout_seconds: int = 30,
    ) -> tuple[str, str, int]:
        sandbox = self._get(sandbox_id)
        result = sandbox.commands.run(command, timeout=timeout_seconds)
        self._count_api_call()
        return (result.stdout or "", result.stderr or "", result.exit_code)

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: str | bytes,
    ) -> None:
        sandbox = self._get(sandbox_id)
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        sandbox.files.write(path, content)
        self._count_api_call()

    async def read_file(
        self,
        sandbox_id: str,
        path: str,
    ) -> str | bytes:
        sandbox = self._get(sandbox_id)
        content = sandbox.files.read(path)
        self._count_api_call()
        return content

    async def destroy(self, sandbox_id: str) -> None:
        sandbox = self._sandboxes.pop(sandbox_id, None)
        if sandbox is not None:
            sandbox.kill()
            self._count_api_call()


register_provider(BeadProvider)
