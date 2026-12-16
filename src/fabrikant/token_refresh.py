"""Shared GitHub identity token refresh and ``gh`` wrapper for isolated sandboxes (#573).

Docker and Kubernetes deliver a rotated identity token differently (a host directory mounted read-only
vs. uploads into a memory-backed volume), but both use the same shell wrapper and the same polling
refresher loop. Runtimes subclass :class:`TokenRefresher` and pass the delivery callbacks
(:meth:`TokenRefresher._publish`, optional prepare hook) and their runtime-specific warnings.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

TOKEN_REFRESH_S = 60.0  # how often the source token file is checked for a rotated token (only a change is delivered)
_REFRESH_ERRORS: tuple[type[BaseException], ...] = (OSError, UnicodeError)


def describe_error(error: BaseException) -> str:
    """One-line error detail for token refresh warnings (same format in every runtime)."""
    return f"{type(error).__name__}: {error}"


def gh_wrapper_script(token_file: str, bin_dir: str) -> str:
    """The ``gh`` shell wrapper that reads the refreshed token file on every call.

    The runtime puts ``bin_dir`` first in ``PATH``; the wrapper strips it before executing the real
    ``gh`` and leaves the process environment untouched while the token file does not exist yet."""
    return f"""#!/bin/sh
# fabrikant: gh with the identity token refreshed in {token_file} (1h installation token).
tok=$(cat {token_file} 2>/dev/null)
if [ -n "$tok" ]; then GH_TOKEN=$tok; GITHUB_TOKEN=$tok; export GH_TOKEN GITHUB_TOKEN; fi
PATH=${{PATH#{bin_dir}:}}
export PATH
exec gh "$@"
"""


class TokenRefresher:
    """Polls a role token file and delivers a changed token while the command runs.

    :meth:`start` performs the best-effort initial delivery (and optional prepare hook), then a daemon
    thread repeats it every ``interval`` seconds. A failed refresh is reported through ``warn`` and
    retried at the next check; it never ends the execution."""

    def __init__(
        self,
        source: Path,
        key: str,
        *,
        publish: Callable[[str], None],
        warn: Callable[[BaseException], None],
        interval: float = TOKEN_REFRESH_S,
        extra_errors: tuple[type[BaseException], ...] = (),
        thread_name: str = "gh-token-refresh",
        prepare: Callable[[], None] | None = None,
    ) -> None:
        self._source = source
        self._key = key
        self._publish = publish
        self._warn = warn
        self._interval = interval
        self._errors = (*_REFRESH_ERRORS, *extra_errors)
        self._prepare = prepare
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=thread_name, daemon=True)
        self._last = ""

    def start(self) -> None:
        """Deliver the current token best-effort, then start refreshing."""
        try:
            self._prepare_and_refresh()
        except self._errors as e:
            self._warn(e)
        self._thread.start()

    def stop(self) -> None:
        """End the refreshing (idempotent)."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._interval)

    def refresh(self) -> None:
        """Deliver the token from the token file if it differs from the last delivered one."""
        from .gitops import token_from_env_file  # local: keeps sandbox importable without gitops at module load

        token = token_from_env_file(self._source, self._key)
        if token and token != self._last:
            self._publish(token)
            self._last = token

    def _prepare_and_refresh(self) -> None:
        if self._prepare is not None:
            self._prepare()
        self.refresh()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._prepare_and_refresh()
            except self._errors as e:
                self._warn(e)
