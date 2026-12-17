"""Project memory (ADR 0079): approved facts and decisions that runs recall.

- :mod:`.model` — a memory's content, its versions, validation and the content hash;
- :mod:`.store` — the versions in the run-store database (SQL only);
- :mod:`.api` — the read API (list, detail with history), for HTTP, MCP, chat and CLI;
- :mod:`.run_reads`, :mod:`.run_store`, :mod:`.gateway` — what an agent session reads during its run, through the memory
  gateway, and the record of it (ADR 0095);
- :mod:`.run_proposals` — what agent sessions propose, scanned per session and filed after the run (ADR 0095).

Writing goes through ``memory_change`` decision requests only (:mod:`fabrikant.decisions.memory_change`).
"""
