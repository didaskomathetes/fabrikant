# ADR 0072: Reference documentation is generated from the code

**Status:** Accepted (2026-11-30; updated 2026-12-01: step and trigger keys and the HTTP API table are generated too, nothing left open)
**Affects:** ADR 0047 (spec sources, templates), ADR 0064 (MCP server). Issue #105.

## Context

Reference tables written by hand drifted from the code: commands and options, MCP tools, template parameters and
environment variables were missing from the docs. The spec reference, generated and checked in CI, did not drift.

## Decision

1. Reference tables are generated from the code into the existing Markdown pages. Explanations stay hand-written.
   There is no documentation site.
2. `cogapp` (development dependency only) fills marked blocks. `scripts/lint.sh` runs `scripts/docgen.py` in check
   mode, so a stale page fails CI. Cog executes code found in the pages, therefore `scripts/docgen.py` refuses every
   block that is not a single call of a known generator function.
3. The source of truth per area: the argument parser (commands), the MCP server's tool list, the `params:` blocks of
   the bundled loop templates including their comments, and for environment variables a registry,
   `fabrikant.config.ENV_VARS`.
4. A registry entry holds the name (or a family such as `FABRIKANT_LLM_<NAME>_KEY`), area, description, default as
   shown in the docs, and whether the value is secret or is set by fabrikant itself or its tests. The registry
   describes variables; it does not read them. Code keeps reading them where they are used. The secret mark only
   labels the docs; it does not drive masking.
5. A `FABRIKANT_*` variable that the code names in a string literal, or in a bundled script, template or deployment
   file, must be registered, and every operator setting — a variable not marked as set by fabrikant itself or its
   tests (item 4) — must appear in `fabrikant.env.example`. Tests enforce both.
6. `docs/spec-reference.md` keeps its own generator.

## Consequences

- A new command, MCP tool, template parameter or literally named variable shows up in the docs, or CI fails.
- Adding a variable means adding a registry entry and, for an operator setting, a line in the example file.
- Descriptions and most defaults are written in the registry and can be wrong; tests compare only a few defaults
  with the code.
- The coverage test cannot see names assembled in other ways, a new ending under an existing prefix, variables of
  step plugins or specs, or variables without the `FABRIKANT_` prefix.
- The check for entries that are no longer read does not cover entries whose name starts with a prefix the code
  builds names from.
- One more development dependency.

## Alternatives considered

- **Read every variable through the registry** (typed accessors). Defaults could then not drift, but it touches
  every module that reads configuration. Can be done later, entry by entry.
- **Only test that each name appears somewhere in the docs.** Cheaper, but says nothing about defaults or meaning.
- **A documentation site generator.** More infrastructure than the problem needs.
- **A hand-written marker replacer instead of cog.** Runs nothing from the pages, but is more code to maintain.

## Later phases

Step and trigger keys per type are tables generated from the spec schema (PR #167).
The HTTP API table is generated from `fabrikant.server.ROUTES`; its role column from `auth.required_role`.
