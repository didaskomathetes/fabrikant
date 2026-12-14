"""Execution of untrusted work (shell commands, agent sessions) behind the sandbox runtime port.

- :mod:`.port`: the contract ("run this command on this workspace"), :class:`ExecutionRequest`.
- :mod:`.registry`: the composition root; the only module that names adapters.
- :mod:`.runner`: runs one execution to its end (shell steps).
- :mod:`.exchange`: the ADR 0054 exchange shared by the isolated adapters.
- Adapters: :mod:`.host`, :mod:`.docker` (and ``fabrikant.k8s``). The core imports none of them.
"""

from .port import Execution, ExecutionRequest, SandboxRuntime
from .registry import create_runtime, known_runtimes, runtime_for

__all__ = ["Execution", "ExecutionRequest", "SandboxRuntime", "create_runtime", "known_runtimes", "runtime_for"]
