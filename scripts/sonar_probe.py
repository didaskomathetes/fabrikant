"""Stdlib-only HTTP helper for scripts/sonar-scan.sh — the sandbox stands in for curl.

Why this exists: the agent sandbox (ADR 0054) is deliberately curl-free (the bootstrap stage of
`deploy/agent-sandbox/Dockerfile` keeps it out of the image), so sonar-scan.sh must not depend on
curl. Everything else it needs is guaranteed there: POSIX sh, git and python3 (the script itself
already calls `python3 scripts/sonar_report.py`). This helper keeps the curl contract it replaces:

    sonar_probe.py URL [--user USER:PASS] [--method GET] [--max-time SECONDS]
                     [--output FILE] [--write-status]

  - exit 0 on HTTP 2xx, 22 on any other status (curl -f semantics), 6 on connection failure,
    28 on timeout, 2 on bad usage;
  - the response body goes to --output (default: stdout); --output is truncated before the
    request, so a failed request never leaves a stale body behind;
  - --write-status appends the numeric status as the last stdout line (curl -w '%{http_code}');
    on connection failure/timeout there is no status (curl would print 000).

Only what sonar-scan.sh needs is implemented — no redirects, no retries, no TLS options
(SonarQube in the loop runs plain HTTP behind the cluster egress proxy).
"""

from __future__ import annotations

import argparse
import base64
import sys
import urllib.error
import urllib.request

EXIT_OK = 0
EXIT_HTTP = 22  # curl -f: the server answered with an HTTP error status
EXIT_CONN = 6  # curl: could not resolve/connect
EXIT_TIMEOUT = 28


def _basic_auth_header(user_pass: str) -> str:
    return "Basic " + base64.b64encode(user_pass.encode()).decode()


def main(argv: list[str] | None = None) -> int:
    """Fetch `url`; return the curl-compatible exit code (see module docstring)."""
    ap = argparse.ArgumentParser(description="curl-alike for sonar-scan.sh (stdlib only)")
    ap.add_argument("url")
    ap.add_argument("--user", default=None, help="'user:pass' for HTTP basic auth")
    ap.add_argument("--method", default="GET", choices=["GET", "POST"])
    ap.add_argument("--max-time", type=float, default=30.0, help="timeout in seconds")
    ap.add_argument("--output", default=None, help="write the response body here (default: stdout)")
    ap.add_argument("--write-status", action="store_true", help="append the numeric status code to stdout (curl -w)")
    args = ap.parse_args(argv)

    req = urllib.request.Request(args.url, method=args.method)
    if args.user is not None:
        req.add_header("Authorization", _basic_auth_header(args.user))
    if args.output:
        with open(args.output, "wb"):
            pass  # truncate up front: no stale body on a failed request

    try:
        with urllib.request.urlopen(req, timeout=args.max_time) as resp:
            status, body = resp.status, resp.read()
    except urllib.error.HTTPError as exc:  # server answered with an error status
        status = exc.code
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001 — the body is irrelevant for the exit code
            body = b""
    except TimeoutError:
        sys.stderr.write(f"sonar_probe: timeout after {args.max_time:g}s\n")
        return EXIT_TIMEOUT
    except urllib.error.URLError as exc:
        sys.stderr.write(f"sonar_probe: connection failed: {getattr(exc, 'reason', exc)}\n")
        return EXIT_CONN

    if args.output:
        with open(args.output, "wb") as fh:
            fh.write(body)
    else:
        sys.stdout.buffer.write(body)
    if args.write_status:
        sys.stdout.buffer.write(f"{status}\n".encode())
    return EXIT_OK if 200 <= status < 300 else EXIT_HTTP


if __name__ == "__main__":
    raise SystemExit(main())
