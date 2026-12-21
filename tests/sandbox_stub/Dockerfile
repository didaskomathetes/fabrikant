# Minimal agent sandbox image for integration tests: what the sandbox entrypoint needs (sh, git)
# plus stand-in `claude`, `copilot` and `opencode`. Not for real agents (see deploy/agent-sandbox/).
FROM alpine:3.22
# `=*` version glob (hadolint DL3018): apk resolves git to the base image's candidate.
RUN apk add --no-cache git=*
COPY --chmod=0755 claude copilot opencode /usr/local/bin/
