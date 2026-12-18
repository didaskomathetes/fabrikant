# ADR 0103: Explicit `helpers:` step key for sandboxed shell companion scripts

Status: Accepted (2026-12-18)

## Context

A sandboxed shell step mounted only the script files named literally in its `cmd`
(`scripts/...`, the `resolve_script_references` rule). A script that calls companion
files next to itself (e.g. `scripts/sonar-scan.sh` calling `sonar_probe.py`) failed in
the container because those companions were not mounted, even though the spec shipped
them.

## Decision

Add an explicit, template-only step key `helpers:` for sandboxed shell steps: a list of
non-empty script paths. Each entry is resolved like a `scripts/...` reference in `cmd`
(the trusted spec directory wins over a same-named worktree file when the step has a
`github_identity`; in worktree-first mode a worktree file needs no mount; absolute paths,
paths with `..` and missing paths never select mounts) and is mounted read-only next to
the referenced scripts. Helper entries are literal: substituted runtime values never
add mounts. The spec snapshot stores explicit helpers like named script references.
No detection from script contents.

Validation rejects `helpers:` on anything but a sandboxed shell step and requires a list
of non-empty strings. Effective only with `sandboxed: true`, matching the mount path of
`cmd` references.
