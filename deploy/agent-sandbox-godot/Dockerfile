# Godot+MCP variant of the per-run agent sandbox image (ADR 0054) — for the Godot game
# project ONLY. Base: the standard agent sandbox image (agent CLIs, uv, Python). Adds the
# Godot engine, software Vulkan (mesa lavapipe) + Vulkan loader, Xvfb, the godot-ai MCP
# server, and a stack-start script.
#
#   docker build --build-arg BASE_IMAGE=<registry>/fabrikant-sandbox:<tag> \
#     -t <registry>/fabrikant-sandbox-godot:<tag> deploy/agent-sandbox-godot
#
# Pull the image on the host before use (`docker pull <image>`): fabrikant runs the
# sandbox container with `--pull never`, so it never pulls from a registry itself.
#
# Why a separate image: the Godot stack is ~1 GB and only the game project needs it. The
# project spec pins it with the `sandbox:` override (image/memory/cpus — see
# fabrikant-spec.schema.json), so every other project stays on the lightweight image.
#
# The agent starts the stack on demand with `godot-mcp-stack`: fabrikant's sandbox
# entrypoint is fixed, so nothing here runs automatically. The script generates fresh
# per-run capability tokens (no rotation/token-sync problems), starts Xvfb + the godot-ai
# HTTP MCP server + the Godot editor, waits until the MCP endpoint is up, and writes the
# token for the agent to read. The agent then drives the editor over HTTP (loopback only).
#
# What fabrikant requires (unchanged from the base image): POSIX sh + git, read-only root
# FS (writables are tmpfs/mounts), arbitrary uid, no network except the egress proxy. The
# Godot stack binds loopback only and needs no outbound network at runtime.

# Base: the standard agent sandbox image. Point BASE_IMAGE at the registry tag you built
# and pushed (default: the same name as the standard image); bump it with the base.
ARG BASE_IMAGE=fabrikant/agent-sandbox:latest
FROM ${BASE_IMAGE}
ARG TARGETARCH

USER root

# pipefail (hadolint DL4006): the checksum pipe of the Godot download must fail the build.
# The base image is Debian-based, so bash is present (as in the agent sandbox).
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG GODOT_VERSION=4.7.2-stable
# Official release zip Godot_v<version>_linux.<arch>.zip, verified by SHA-256 (the
# extracted binary's sha256 is 8d106cbe…, pinned via the zip below). Same pattern as opencode.
# arm64 builds need the arm64 zip checksum passed as GODOT_ARM64_ZIP_SHA256.
ARG GODOT_ZIP_SHA256=cadd3204e728a35d3f13adb7fd0d7902636b79f6b95c40c265eb73b6c35329e4
ARG GODOT_ARM64_ZIP_SHA256=

# Godot runtime deps: X11 client libs + fonts + audio for the editor; Vulkan loader +
# mesa's lavapipe (software Vulkan — the sandbox has no GPU); Xvfb (virtual display);
# curl (build-time Godot download only); unzip.
# Deliberately unpinned (hadolint DL3008): the base image tag floats (BASE_IMAGE), so a concrete
# `=version` would break on the next base bump; the packages resolve to the base archive's candidate.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb x11-common xauth unzip curl \
        libvulkan1 mesa-vulkan-drivers \
        libx11-6 libxcursor1 libxinerama1 libxrandr2 libxi6 libxext6 libxfixes3 libxrender1 libgl1 \
        fontconfig libfreetype6 libasound2 \
    && rm -rf /var/lib/apt/lists/*

# Godot engine from the official release zip, verified by SHA-256.
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
        amd64) arch=x86_64; sha="${GODOT_ZIP_SHA256}" ;; \
        arm64) arch=arm64; sha="${GODOT_ARM64_ZIP_SHA256:-${GODOT_ZIP_SHA256}}"; \
            [ -n "${GODOT_ARM64_ZIP_SHA256}" ] || { echo "set GODOT_ARM64_ZIP_SHA256 for arm64" >&2; exit 1; } ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/godot.zip \
        "https://github.com/godotengine/godot/releases/download/${GODOT_VERSION}/Godot_v${GODOT_VERSION}_linux.${arch}.zip"; \
    echo "${sha}  /tmp/godot.zip" | sha256sum -c -; \
    unzip -q /tmp/godot.zip -d /tmp/godot; \
    install -m 0755 "/tmp/godot/Godot_v${GODOT_VERSION}_linux.${arch}" /usr/local/bin/godot; \
    rm -rf /tmp/godot /tmp/godot.zip

# godot-ai MCP server (PyPI) in a system venv, so the arbitrary sandbox uid can run it
# (uv tool install would place it under the building user's HOME). Uses the base image's
# baked Python (UV_PYTHON_INSTALL_DIR=/opt/uv/python, UV_PYTHON_DOWNLOADS=never).
COPY requirements.txt /tmp/godot-ai-requirements.txt
RUN uv venv --python 3.13 /opt/godot-ai \
    && uv pip install --python /opt/godot-ai/bin/python --require-hashes -r /tmp/godot-ai-requirements.txt \
    && rm /tmp/godot-ai-requirements.txt \
    && chmod -R a+rX /opt/godot-ai

# Stack-start script (the agent runs it on demand; see header).
COPY godot-mcp-stack /usr/local/bin/godot-mcp-stack
RUN chmod 0755 /usr/local/bin/godot-mcp-stack

# Back to the unprivileged default user (fabrikant overrides it with -u anyway).
USER 10001:10001
WORKDIR /work

# Without fabrikant: show versions (mirrors the base image's CMD).
CMD ["sh", "-c", "godot --version && /opt/godot-ai/bin/python -m godot_ai --help >/dev/null 2>&1 && echo 'godot-ai ok — run: godot-mcp-stack'"]
