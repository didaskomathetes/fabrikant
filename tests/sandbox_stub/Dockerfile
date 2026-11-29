# Minimal agent sandbox image for integration tests: what the sandbox entrypoint needs (sh, git)
# plus a stand-in `claude`. Not for real agents (see deploy/agent-sandbox/).
FROM alpine:3.22
RUN apk add --no-cache git
COPY --chmod=0755 claude /usr/local/bin/claude
