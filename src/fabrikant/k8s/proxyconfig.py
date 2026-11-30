"""Write the egress proxy's configuration on Kubernetes: ``python -m fabrikant.k8s.proxyconfig DIR`` (from PR #136).

Runs as the init container of the proxy pod of the step namespace chart (``deploy/helm/fabrikant-steps``), so
the filter rules come from the same rendering as the Docker sandbox (:mod:`fabrikant.egress`, ADR 0051) and are
not repeated in templates. The allowlist is read from ``FABRIKANT_EGRESS_ALLOWLIST`` (built-in domains
included); an invalid entry fails the pod. Needs no Kubernetes library.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .. import egress


def write(directory: Path) -> None:
    """``tinyproxy.conf`` and ``filter.txt`` in ``directory``: log to stdout, clients limited by NetworkPolicy."""
    cfg = egress.EgressConfig(allowlist=tuple(egress.load_allowlist()), conf_dir=directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / Path(egress.CONF_PATH).name).write_text(
        egress.render_proxy_config(cfg, log_file=None, client_subnets=())
    )
    (directory / Path(egress.FILTER_PATH).name).write_text(egress.render_filter_file(cfg))


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m fabrikant.k8s.proxyconfig DIR", file=sys.stderr)
        return 2
    write(Path(args[0]))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
