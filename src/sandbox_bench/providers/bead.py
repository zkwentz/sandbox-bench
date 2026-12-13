"""bead provider using the public E2B-compatible API."""

from __future__ import annotations

from ..provider import ProviderInfo, register_provider
from .e2b import E2BProvider


class BeadProvider(E2BProvider):
    """Use the E2B provider's plain command and filesystem paths with bead."""

    name = "bead"
    info = ProviderInfo(
        name="bead",
        description="Managed Linux microVM sandboxes for AI agents",
        docs_url="https://docs.bead.run/e2b-compatibility",
        pricing_url="https://bead.run/pricing.json",
        mcp_server=True,
        openapi_spec=True,
        llms_txt=True,
    )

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
            from e2b import Sandbox
        except ImportError as exc:
            raise ImportError("Install the bead extra: pip install sandbox-bench[bead]") from exc
        sandbox = Sandbox.create(
            image or "base",
            timeout=timeout_seconds,
            api_key=self._api_key,
            domain="bead.run",
        )
        self._count_api_call()
        self._sandboxes[sandbox.sandbox_id] = sandbox
        return sandbox.sandbox_id


register_provider(BeadProvider)
