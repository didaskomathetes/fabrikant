"""Write the egress proxy's configuration on Kubernetes: ``python -m fabrikant.k8s.proxyconfig DIR`` (from PR #136).

Runs as the init container of the proxy pod of the step namespace chart (``deploy/helm/fabrikant-steps``), so
the filter rules come from the same rendering as the Docker sandbox (:mod:`fabrikant.egress`, ADR 0051) and are
not repeated in templates. The allowlist is read from ``FABRIKANT_EGRESS_ALLOWLIST`` (built-in domains
included), which the chart fills from its one value ``egressProxy.allowlist``. An invalid entry fails the pod.
Needs no Kubernetes library.

``--profile chat`` renders the chat egress proxy (ADR 0078 "Chat copilot"): the chat CLIs' API hosts, the host of
``FABRIKANT_CHAT_MCP_URL`` and ``FABRIKANT_CHAT_EGRESS_ALLOWLIST`` — nothing of the steps' allowlist.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .. import egress


def write(directory: Path, profile: egress.ProxyProfile = egress.AGENT_PROFILE) -> None:
    """``tinyproxy.conf`` and ``filter.txt`` in ``directory``: log to stdout, clients limited by NetworkPolicy.

    Also copies the builtin proxy script (`egress_proxy.py`) alongside: the proxy container is a bare
    python image that runs the mounted script file directly, like the Docker sandbox's proxy."""
    cfg = egress.EgressConfig(allowlist=tuple(egress.load_allowlist(profile=profile)), conf_dir=directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / Path(egress.CONF_PATH).name).write_text(
        egress.render_proxy_config(cfg, log_file=None, client_subnets=())
    )
    (directory / Path(egress.FILTER_PATH).name).write_text(egress.render_filter_file(cfg))
    (directory / egress.PROXY_SCRIPT_NAME).write_bytes(egress.proxy_script_path().read_bytes())


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = sys.argv[1:] if argv is None else argv
    profile = egress.AGENT_PROFILE
    if args[:2] == ["--profile", "chat"]:
        profile, args = egress.CHAT_PROFILE, args[2:]
    if len(args) != 1:
        print("usage: python -m fabrikant.k8s.proxyconfig [--profile chat] DIR", file=sys.stderr)
        return 2
    write(Path(args[0]), profile)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
