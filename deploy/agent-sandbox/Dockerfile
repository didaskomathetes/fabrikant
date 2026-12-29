# Image for the per-run agent sandbox (ADR 0054): one-shot CLI agents (claude-code, codex,
# copilot, opencode) run inside it with `FABRIKANT_SANDBOX=1`.
#
#   docker build -t fabrikant/agent-sandbox:latest deploy/agent-sandbox
#
# What fabrikant requires (sandbox.render_docker_cmd / entrypoint_script):
#   - POSIX `sh` and `git` (exchange via git bundle), the agent CLIs on PATH;
#   - read-only root FS: everything writable comes as tmpfs (`/tmp`, HOME `/home/agent`, `/work`)
#     or mount (`/in` ro, `/out`) — the image only creates the mount points;
#   - arbitrary uid (`-u` = host uid or 10001): nothing in the image may assume a particular user;
#     fabrikant sets HOME via `-e HOME=/home/agent`;
#   - no network except the egress proxy (ADR 0051): nothing is installed at runtime.
#
# Updates: the npm agent CLIs track package.json and package-lock.json (Dependabot opens the
# updates). The remaining tool pins below are bumped deliberately (`--build-arg` to try them
# out) and rebuilt; fabrikant starts the image with `--pull never`.

# opencode 2.x is not on npm (only 1.x there): release binary from GitHub, verified by SHA-256.
# Separate stage so curl does not end up in the agent image. Base pinned by digest.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS opencode

# pipefail (hadolint DL4006): the checksum pipe below must fail the build, not pass silently.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG OPENCODE_VERSION=2.2.5
ARG OPENCODE_SHA256=09f44302c10fd036912f59c81fd1aef5df45dd06f649197f9dfc9bbe2a79614e
ARG OPENCODE_ARM64_SHA256=5a528f42caf576c6cdece6a191eb273d3db54effa5518e0402684d8f8026aeb6
# Deliberately unpinned (hadolint DL3008): the base is digest-pinned but the Debian archive moves
# (bookworm point releases), so a concrete `=version` would break on every base bump (Dependabot
# updates the digest); the packages resolve to the archive's candidate at build time.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && case "$(dpkg --print-architecture)" in \
        amd64) arch=x64; checksum="${OPENCODE_SHA256}" ;; \
        arm64) arch=arm64; checksum="${OPENCODE_ARM64_SHA256}" ;; \
        *) echo "Unsupported OpenCode architecture" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/opencode.tar.gz \
        "https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/opencode-linux-${arch}.tar.gz" \
    && echo "${checksum}  /tmp/opencode.tar.gz" | sha256sum -c - \
    && mkdir /opt/opencode && tar -xzf /tmp/opencode.tar.gz -C /opt/opencode \
    && find /opt/opencode -maxdepth 2 -type f -name opencode -exec install -m 0755 {} /usr/local/bin/opencode \;

# GitHub CLI from its official release: Debian's package (2.46) predates `gh api --slurp` (2.48),
# which project helper scripts use. Pinned version + SHA-256 per architecture.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS gh

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG GH_VERSION=2.108.0
ARG GH_AMD64_SHA256=09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e
ARG GH_ARM64_SHA256=46bb1b078dc84ce817b6a14dc1eeb3e1d7c7e6c16f61a84b73ed8a2f4466df02
# Deliberately unpinned (hadolint DL3008), as in the build-tool stages above.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && case "$(dpkg --print-architecture)" in \
        amd64) arch=amd64; checksum="${GH_AMD64_SHA256}" ;; \
        arm64) arch=arm64; checksum="${GH_ARM64_SHA256}" ;; \
        *) echo "Unsupported GitHub CLI architecture" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/gh.tar.gz \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.tar.gz" \
    && echo "${checksum}  /tmp/gh.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/gh.tar.gz -C /tmp \
    && install -m 0755 "/tmp/gh_${GH_VERSION}_linux_${arch}/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.tar.gz "/tmp/gh_${GH_VERSION}_linux_${arch}"

# Base: Node (agent CLIs are npm packages), pinned by digest. Node 26 images ship without yarn and corepack;
# a target repo that needs them adds them in its own image.
FROM node:26-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214

# Python for target repos with `requires-python` beyond Debian's python3 (e.g. 3.13).
ARG PYTHON_VERSION=3.13.13

# Tools agents typically need in target repos: git (mandatory), gh, ripgrep,
# Python 3 for tests/scripts. `ca-certificates` for TLS through the proxy (CONNECT, no MITM).
# Deliberately unpinned (hadolint DL3008), as in the opencode stage above.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git ripgrep python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

# uv (Python projects), pinned by digest.
COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /uvx /usr/local/bin/

# Bake the interpreter into the image instead of downloading it at runtime (the downloads are not on the
# egress allowlist). Location outside HOME (tmpfs) and readable by every uid.
ENV UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_PYTHON_DOWNLOADS=never
RUN UV_PYTHON_DOWNLOADS=automatic uv python install "${PYTHON_VERSION}" \
    && chmod -R a+rX /opt/uv

# Install the agent CLIs globally from the committed npm lockfile.
COPY package.json package-lock.json /opt/agent-cli/
RUN npm ci --prefix /opt/agent-cli --omit=dev --no-fund --no-audit \
    && ln -s /opt/agent-cli/node_modules/.bin/claude /usr/local/bin/claude \
    && ln -s /opt/agent-cli/node_modules/.bin/codex /usr/local/bin/codex \
    && ln -s /opt/agent-cli/node_modules/.bin/copilot /usr/local/bin/copilot \
    && npm cache clean --force

# copilot unpacks about 260 MB into its cache on first run. In the sandbox HOME is a small, empty tmpfs per run,
# so unpack once here into a read-only directory the CLI then loads from.
ENV COPILOT_PKG_CACHE_HOME=/opt/copilot-pkg
RUN HOME=/tmp/copilot-unpack copilot --version \
    && rm -rf /tmp/copilot-unpack \
    && test -n "$(ls -A "$COPILOT_PKG_CACHE_HOME")" \
    && chmod -R a+rX,go-w "$COPILOT_PKG_CACHE_HOME"

COPY --from=opencode /usr/local/bin/opencode /usr/local/bin/opencode
COPY --from=gh /usr/local/bin/gh /usr/local/bin/gh

# Mount points (read-only root FS: docker would otherwise create them at runtime; explicit here).
# /home/agent and /work are tmpfs with mode=1777 (render_docker_cmd), /out is 0777 on the host.
RUN mkdir -p /in /out /work /home/agent \
    && chmod 1777 /work /home/agent

# No auto-update/telemetry from the sandbox (no network for it, read-only FS).
ENV DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    COPILOT_AUTO_UPDATE=false \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_DISABLE_MODELS_FETCH=1

# A numeric uid has no passwd home. Use the same writable directory as the runtime.
ENV HOME=/home/agent

# Default user; fabrikant overrides it with `-u` (host uid or 10001).
USER 10001:10001
WORKDIR /work

# fabrikant sets `--entrypoint sh` and the exchange entrypoint itself; without fabrikant: show versions.
CMD ["sh", "-c", "git --version && gh --version && claude --version && codex --version && copilot --version && opencode --version"]
