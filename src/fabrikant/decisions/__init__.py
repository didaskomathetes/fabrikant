"""Decision requests (ADR proposal 0078): one mechanism for everything a human decides.

- :mod:`.model` — the request, the actor rule and the errors;
- :mod:`.store` — the requests in the run-store database (SQL only);
- :mod:`.kinds` — the kind registry (subject validation, review, stale check, effect);
- :mod:`.git_push` — the first kind: a patch pushed as the project's push identity;
- :mod:`.service` — create, list, respond, withdraw: what the API, the CLI and MCP call;
- :mod:`.staleness` — a pending request whose subject no longer applies becomes ``stale`` (read, response, reconcile).
"""
