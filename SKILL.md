---
name: skill2workflow
description: Convert Agent Skills, Claude Code skills, and legacy command Markdown into validated Claude Code Dynamic Workflow JavaScript. Use when asked to turn a SKILL.md or .claude/commands/*.md procedure into .claude/workflows/*.js, choose a multi-agent orchestration pattern, port skill arguments/resources/hooks/tool constraints, or review and repair a generated dynamic workflow.
---

# Convert Skills to Claude Code Dynamic Workflows

Create a real orchestration script, not a one-agent wrapper. Preserve behavior where possible, identify lossy mappings, and leave execution to the user unless they explicitly request a run.

## Resolve paths and references

Treat the directory containing this `SKILL.md` as `<skill-root>`. Invoke bundled scripts with absolute paths under `<skill-root>/scripts/`.

Accept a source skill directory, a `SKILL.md` path, or a legacy command `.md` path. Default the target to the current project's `.claude/workflows/<name>.js`. Use a personal or plugin location only when requested.

When a registered plugin skill is converted to a project or personal workflow, its `/plugin-name:command` namespace becomes `/command`. Mark that invocation change `WARN/LOSSY`. Preserve the namespace only by generating a workflow in the plugin's registered workflow path and reporting the plugin-qualified invocation.

Read these references before converting:

- Read [conversion-guide.md](references/conversion-guide.md) for suitability, mapping, packaging, and fidelity rules.
- Read [workflow-api.md](references/workflow-api.md) before authoring or validating JavaScript.

## Inspect the source

Run:

```bash
python3 <skill-root>/scripts/inspect_skill.py <source> --pretty
```

Then read the complete source Markdown. Read every directly referenced normative file and every resource the task needs. Do not execute source `!command` injections while converting; record them as work an agent must perform at runtime.

Use the inspection report to identify:

- the invocation name, description, arguments, and orchestration signals;
- missing or external resources;
- hooks, tool grants/restrictions, dynamic context, custom agents, model/effort choices, and path scope;
- features that require a companion agent, permission rule, hook file, plugin component, or explicit loss warning.

## Apply the suitability gate

Generate a workflow only when JavaScript control flow adds repeatable value: fan-out, a dynamic work list, cross-checking, bounded convergence, deterministic branching, or multi-agent scale.

If the source is mainly knowledge, style guidance, a short single-agent procedure, or requires mid-run human decisions, recommend keeping it as a skill or using a hybrid. Do not disguise an unsuitable conversion by putting the entire body into one `agent()` call.

Assign an initial fidelity status:

- `PASS` for a preservable, self-contained conversion.
- `WARN/LOSSY` when permissions, hooks, resources, visibility, or invocation semantics need external configuration.
- `FAIL` when required behavior cannot be preserved safely.

## Design the orchestration

Choose the smallest fitting pattern:

- `sequence` for dependent plan/execute/verify stages;
- `pipeline` for per-item work with item-local downstream stages;
- `map-reduce` for discovery, independent work, then global synthesis;
- `parallel-review` for independent lenses followed by cross-checking;
- `loop-until-dry` for unknown-size discovery with explicit convergence and hard caps;
- custom JavaScript when none of these exactly preserves the source.

Define before writing:

1. The structured `args` contract and defaults.
2. Phase titles and agent boundaries.
3. Structured-output schemas used by script logic.
4. Null/error behavior for every agent branch.
5. Concurrency, iteration, item, and token-budget bounds.
6. Resource mode: embedded, linked to the installed skill, or packaged with companion files.
7. Mapping for every `${CLAUDE_*}` runtime substitution; require missing values through `args.skillContext` rather than leaving literal tokens behind.
8. Permission, hook, tool, MCP, custom-agent, and worktree requirements.

Keep critical source requirements in every worker prompt that must follow them. Do not assume agents share prompts or context.

## Scaffold and customize

Generate a starting file with the chosen pattern:

```bash
python3 <skill-root>/scripts/scaffold_workflow.py <source> \
  --pattern <sequence|pipeline|map-reduce|parallel-review|loop-until-dry> \
  --mode <embed|link> \
  --output .claude/workflows/<name>.js
```

The command refuses to overwrite by default. Use `--force` only when replacement is explicitly intended. Use `--dry-run` to inspect without writing.

Edit the scaffold substantially enough to reflect the source:

- Keep `export const meta = {...}` as the first statement and a pure literal.
- Replace generic prompts, schemas, phases, lenses, stop rules, and result shapes.
- Convert skill argument substitutions to real `args` access.
- Resolve `${CLAUDE_SKILL_DIR}`, `${CLAUDE_PROJECT_DIR}`, `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}`, `${CLAUDE_SESSION_ID}`, and `${CLAUDE_EFFORT}` to stable packaged paths or documented `args.skillContext` fields. Mark unavailable equivalents lossy.
- Delegate filesystem, shell, web, and MCP work to agents; never perform it in the orchestrator.
- Prefer `pipeline()` over staged barriers when downstream work is item-local.
- Pass thunks to `parallel()`, not already-started promises. Inline them, use an obvious `.map()`, `Array.from()`, or `Array.of()` producer, or bind a simple `const` thunk array. The validator warns on opaque dynamic collections it cannot prove safe.
- Assign `phase` explicitly inside concurrent callbacks.
- Filter or branch on `null` agent results.
- Add hard loop caps even when checking `budget.remaining()`.
- Use worktree isolation or serialization for overlapping edits. Isolation does not merge changes: editing agents must return their worktree plus branch or commit, followed by explicit verification, merge, and post-merge verification. When current commits matter, require the external Claude settings entry `{ "worktree": { "baseRef": "head" } }` in project `.claude/settings.json` or an authorized user settings file; never emit `worktree` as an `agent()` option. The default `fresh` base follows the remote default branch, and neither base includes uncommitted caller changes.
- Log any truncation, sampling, or coverage limit.

If the source needs extra files, create only the companion configuration the user authorized. Never claim `allowed-tools` was preserved by mapping it to an agent `tools` list; generate permission prerequisites or mark it lossy.

Before validation, apply a semantic completion gate. The scaffold is not a deliverable merely because it parses:

- every source discovery, fan-out, verification, aggregation, and stop rule has a concrete stage or an explicit fidelity loss;
- `$ARGUMENTS`, indexed/positional forms, and declared named placeholders are read from the documented `args` shape and do not reach worker prompts as unexplained literals;
- every dynamic `!command` is either a structured agent task or an explicitly reported loss;
- every required reference is embedded, packaged, or available at a stable path an agent can read;
- partial coverage, rejected verification, truncation, and `null` results cannot return `complete`;
- generic scaffold wording and schemas have been replaced wherever the source requires more specific behavior.

## Validate

Run strict static validation:

```bash
python3 <skill-root>/scripts/validate_workflow.py .claude/workflows/<name>.js --strict
```

Fix every error. Investigate every warning; either fix it or rerun without `--strict` and document why it is intentional. If producing a plugin, also run `claude plugin validate <plugin-path> --strict` when available, but do not treat plugin validation as a substitute for workflow validation.

Check `claude --version` when available. Dynamic workflows require Claude Code 2.1.154 or newer; call out a lower or unavailable version rather than pretending runtime validation occurred.

## Hand off

Report:

- source and output paths;
- selected pattern and `args` shape with an invocation example;
- fidelity status and all companion dependencies or losses;
- validator result and version requirement;
- whether the workflow was generated only or actually executed.

Do not execute the workflow unless the user explicitly opted into a workflow run or multi-agent orchestration. Generation and static validation do not imply execution approval.
