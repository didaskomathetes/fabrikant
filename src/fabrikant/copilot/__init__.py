"""The chat copilot's tools (ADR 0078, "Chat copilot"): read-only, one registry, two exposures.

- :mod:`.scope` — the chat agent principal of one chat request and its short-lived token;
- :mod:`.tools` — the tool registry: what the copilot may read, masked and size-limited;
- :mod:`.mcp_http` — the registry as an MCP server over HTTP, for CLI providers in the sandbox;
- :mod:`.fncall` — the registry as OpenAI function calling, for HTTP providers (the tool-call loop).
"""
