"""Project memory (ADR 0079): approved facts and decisions that runs recall.

- :mod:`.model` — a memory's content, its versions, validation and the content hash;
- :mod:`.store` — the versions in the run-store database (SQL only);
- :mod:`.api` — the read API (list, detail with history) and the admin's hard delete, for HTTP, MCP, chat and CLI.

Writing goes through ``memory_change`` decision requests only (:mod:`fabrikant.decisions.memory_change`).
"""
