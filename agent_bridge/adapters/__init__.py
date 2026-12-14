from __future__ import annotations

import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent_bridge.behaviors import AccessMode, EffortTier
from agent_bridge.errors import BridgeError

ADAPTER_REGISTRY: dict[str, tuple[str, str]] = {
    "codex": ("agent_bridge.adapters.codex", "CodexAdapter"),
}


@dataclass(frozen=True)
class AdapterRequest:
    cwd: Path
    prompt: str
    behavior: str
    access: AccessMode
    model: str
    effort: EffortTier
    ephemeral: bool
    resume_session: str | None
    timeout_seconds: float
    trace_path: Path
    stderr_path: Path


@dataclass(frozen=True)
class AdapterResponse:
    answer: str
    session_id: str
    model_used: str
    effort_used: str


class AgentAdapter(Protocol):
    name: str
    retired_models: frozenset[str]

    def default_model(self, behavior: str) -> str: ...

    def check_health(self) -> tuple[bool, str]: ...

    def invoke(self, req: AdapterRequest) -> AdapterResponse: ...


def load_adapter(name: str) -> AgentAdapter:
    """Lazily import and instantiate a registered platform adapter."""
    target = ADAPTER_REGISTRY.get(name)
    if target is None:
        known = ", ".join(sorted(ADAPTER_REGISTRY))
        raise BridgeError(f"Unsupported target platform {name!r}; registered adapters: {known}", 1)
    module_name, class_name = target
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name)
    return cls()
