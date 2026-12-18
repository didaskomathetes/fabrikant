# ADR 0100: Refuse a run `--var` that names a spec variable

**Status:** Accepted (2026-12-18: implemented; proposed 2026-12-18)
**Amends:** ADR 0047 (spec sources, vars & templates)

## Context

`expand_spec` (ADR 0047) substitutes the spec's top-level `vars:` into every loop when the spec
loads, so `{name}` placeholders are already literal before a run starts. A `fabrikant run
<project> <loop> --var build_model=X` whose key is also a spec `vars:` key therefore has no effect:
`run_loop` puts the CLI var (`initial_vars`) into the context, but the loop text already carries the
spec value. The run silently starts with the spec value and nothing tells the operator — observed
when a develop run started with `--var build_model=<local model>` ran its `changes` step on the
spec's default builder. The same silent ignore applies to the `vars` payload of the run-start API
(`POST /api/runs`).

## Decision

1. **Hard fail, no silent ignore.** Before anything starts, `cmd_run` (CLI) and the run-start API
   endpoint compare the requested run-var keys with the spec's `vars:` keys. If any key is a spec
   variable, the run is refused: the CLI exits non-zero, the API answers `400`, with a message
   naming the variable and saying spec variables are fixed when the spec loads.
2. **No claim, no run record.** The refusal happens before the run claim is taken and before the
   run record is written, so a refused start leaves no trace in the run store.
3. **No `--force`.** A value that would be ignored is never what the operator meant; there is no
   override flag. Overriding spec vars per run is a separate feature and out of scope — it would
   change the meaning of `vars:` and of `spec_hash` (ADR 0047).

## Consequences

- Operators get an immediate, actionable error instead of a run that quietly uses the wrong value.
- The CLI `--var` help text and `docs/cli.md` state that spec variables cannot be overridden.
- The check is shared (`run_var_conflict` in `specs.py`) so CLI and API stay consistent.
- `vars:` keeps its ADR 0047 meaning: fixed per spec, not per run.
