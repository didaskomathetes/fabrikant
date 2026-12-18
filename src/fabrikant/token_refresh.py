"""Shared GitHub identity token refresh and ``gh`` wrapper for isolated sandboxes (#573).

Docker and Kubernetes deliver a rotated identity token differently (a host directory mounted read-only
vs. uploads into a memory-backed volume), but both use the same shell wrapper and the same polling
refresher loop. Runtimes subclass :class:`TokenRefresher` and pass the delivery callbacks
(:meth:`TokenRefresher._publish`, optional prepare hook) and their runtime-specific warnings.
"""

from __future__ import annotations

import shlex
import threading
from collections.abc import Callable
from pathlib import Path

TOKEN_REFRESH_S = 60.0  # how often the source token file is checked for a rotated token (only a change is delivered)
_REFRESH_ERRORS: tuple[type[BaseException], ...] = (OSError, UnicodeError)
_GH_WRAPPER_GUARD = "FABRIKANT_GH_WRAPPER_ACTIVE"  # env marker: a re-entered wrapper exits 127 instead of looping


def describe_error(error: BaseException) -> str:
    """One-line error detail for token refresh warnings (same format in every runtime)."""
    return f"{type(error).__name__}: {error}"


def gh_wrapper_script(token_file: str, bin_dir: str) -> str:
    """The ``gh`` shell wrapper that reads the refreshed token file on every call.

    The wrapper runs inside the sandbox image and resolves the real ``gh`` at runtime: it removes every
    ``PATH`` entry equal to ``bin_dir`` (so ``command -v gh`` cannot resolve the wrapper itself, even when
    another directory precedes ``bin_dir``), then execs the result with that stripped ``PATH``. Empty
    ``PATH`` entries are preserved and globbing is disabled while parsing it. It leaves the token environment
    untouched while the token file does not exist yet, and an environment marker makes a re-entered wrapper
    exit 127 with a clear message instead of looping.
    """
    token = shlex.quote(token_file)
    strip_dir = shlex.quote(bin_dir)
    guard = _GH_WRAPPER_GUARD
    missing = shlex.quote(f"fabrikant: gh wrapper: no executable gh found in PATH outside {bin_dir}")
    return f"""#!/bin/sh
# fabrikant: gh with the identity token refreshed in {token_file} (1h installation token).
if [ "${{{guard}:-}}" = "1" ]; then
  echo "fabrikant: gh wrapper recursion detected ({guard} is already set)" >&2
  exit 127
fi
tok=
if [ -r {token} ]; then
  IFS= read -r tok < {token} || :
fi
if [ -n "$tok" ]; then GH_TOKEN=$tok; GITHUB_TOKEN=$tok; export GH_TOKEN GITHUB_TOKEN; fi
_new_path=
_sep=
_rest=$PATH
_last=
_noglob=
case $- in *f*) _noglob=1 ;; esac
set -f
while :; do
  case "$_rest" in
    *:*) _dir=${{_rest%%:*}}; _rest=${{_rest#*:}} ;;
    *) _dir=$_rest; _last=1 ;;
  esac
  if [ "$_dir" != {strip_dir} ]; then
    _new_path="${{_new_path}}${{_sep}}$_dir"
    _sep=:
  fi
  if [ -n "$_last" ]; then break; fi
done
if [ -z "$_noglob" ]; then set +f; fi
PATH=$_new_path
export PATH
if ! _gh=$(command -v gh); then
  echo {missing} >&2
  exit 127
fi
{guard}=1
export {guard}
exec "$_gh" "$@"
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
