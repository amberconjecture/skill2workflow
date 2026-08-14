# Skill-to-Workflow Conversion Guide

## Contents

1. Suitability gate
2. Semantic mapping
3. Orchestration patterns
4. Resource and permission fidelity
5. Handoff contract

## Suitability gate

Generate a workflow when moving control flow into JavaScript adds real value: a dynamic work list, parallel independent work, cross-checking, deterministic branches, bounded retries, or repeatable multi-agent orchestration.

Keep the source as a skill when it is mainly reference knowledge, style guidance, a short single-agent task, or a process requiring user decisions mid-run. Offer a hybrid when useful: keep the skill as worker instructions and generate a workflow that orchestrates workers around it.

Classify the conversion before writing:

- `PASS`: semantics and dependencies can be preserved in the workflow package.
- `WARN/LOSSY`: the workflow works, but permissions, hooks, resources, visibility, or invocation behavior need external configuration.
- `FAIL`: the source is unreadable, a required resource is missing, the workflow requires mid-run human input, or no bounded orchestration can preserve the behavior.

Do not hide a suitability failure by wrapping the entire skill in one `agent()` call and calling it converted.

## Semantic mapping

| Skill construct | Workflow mapping |
| --- | --- |
| Project/personal skill directory or command filename | `meta.name`; normalize to lowercase hyphen form |
| Registered plugin skill | use frontmatter `name` for the command's final segment; a plugin workflow invokes as `/plugin-name:name` |
| `description` + `when_to_use` | concise `meta.description` + optional `meta.whenToUse` |
| Markdown procedure | focused agent prompts plus JavaScript control flow |
| `$ARGUMENTS`, `$ARGUMENTS[n]`, `$n`, named arguments | structured global `args`; document array/object shape |
| `${CLAUDE_SKILL_DIR}` | stable installed/package path or `args.skillContext.skillDir` |
| `${CLAUDE_PROJECT_DIR}` | caller-provided `args.skillContext.projectDir`; do not assume the converter's current directory |
| `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}` | stable plugin/package paths or corresponding `args.skillContext` fields |
| `${CLAUDE_SESSION_ID}`, `${CLAUDE_EFFORT}` | explicit `args.skillContext.sessionId` / `effort` values when behavior depends on them |
| Ordered dependent steps | sequential `await agent(...)` calls |
| Independent fixed roles | `parallel([() => agent(...), ...])` |
| Dynamic item list | `pipeline(items, ...)` |
| Find, map, aggregate | discovery agent, `pipeline`, synthesis agent |
| Retry or converge | JavaScript loop with a hard iteration cap and explicit stop rule |
| `context: fork` | usually one `agent()` stage, not a nested workflow |
| `agent`, `model`, `effort` | `agentType`, `model`, and `effort` options when supported |
| `!command` context injection | an agent runs the command and returns structured output |
| Path scoping | validate `args` and/or make a discovery agent enforce the scope |

Treat source instructions as invariants, not as orchestration. Repeat critical requirements in every worker prompt that must obey them; a downstream agent does not inherit another agent's prompt.

Prefer structured schemas at discovery, verification, and aggregation boundaries. Use plain text only when the result is directly returned and no script logic depends on its shape.

## Orchestration patterns

Use the smallest pattern that preserves the behavior:

- `sequence`: plan, execute, verify for dependent work that benefits from context isolation.
- `pipeline`: one item per agent, optionally followed immediately by item-local verification. This is the default scalable pattern.
- `map-reduce`: discover a work list, map independently, then synthesize only after all mapped results are available.
- `parallel-review`: several independent lenses followed by a cross-checking synthesis.
- `loop-until-dry`: repeat discovery until consecutive rounds yield nothing new, with both dry-round and total-round caps.

Customize the generated scaffold. Remove generic phases, schemas, or prompts that do not reflect the source. Do not retain placeholder logic merely because it validates.

For edit-heavy fan-out, decide conflict handling explicitly. Worktree isolation does not merge edits into the caller's checkout. Its default `worktree.baseRef: 'fresh'` starts from the remote default branch. When current commits matter, require `{ "worktree": { "baseRef": "head" } }` as external Claude settings—normally project `.claude/settings.json`, or user settings only when requested—not as an `agent()` option. Neither base includes the caller's uncommitted changes, so prepare a committed base or serialize when those changes matter. Each editing agent must commit and return its worktree plus branch or commit identifier; verify in that isolated state, merge explicitly, then verify the merged result.

## Resource and permission fidelity

Choose a packaging mode deliberately:

- `embed`: inline the source instructions and record their origin directory. This is portable for text-only skills but can enlarge the workflow; assets and references remain origin-path dependencies unless explicitly packaged.
- `link`: tell agents to read the installed source path. This is fast and preserves large resources, but the workflow is not portable without the original skill.
- `package`: copy required short references beside a plugin or companion skill and have agents read stable paths. Use this for team distribution.

Resolve every directly referenced file. Inline small normative text when portability matters; keep large data/assets external and declare their required location. Missing required resources are a conversion failure, not a warning.

Skill runtime substitutions are expanded only during skill invocation, not inside saved workflow JavaScript. Replace every `${CLAUDE_*}` token with a stable packaged path or a documented, non-empty string `args.skillContext` field. Reject objects, booleans, numbers, and empty strings rather than coercing them into paths or identifiers. If the caller cannot supply a required equivalent, stop with `needs_input` or mark the conversion `WARN/LOSSY`; never pass an unexpanded literal token to a worker.

Plugin detection must follow the plugin component rules, not merely the presence of an ancestor `.claude-plugin/plugin.json`: custom `skills` paths add to the default `skills/`, custom `commands` paths replace `commands/`, and a root `SKILL.md` is automatic only for the documented single-skill layout or an explicit `"skills": ["./"]`. If a registered plugin skill is emitted to a project or personal workflow path, its plugin namespace is lost; report `WARN/LOSSY` and the new unqualified invocation. Only a workflow emitted to the plugin's registered workflow path retains `/plugin-name:name`.

Manifestless plugins and marketplace-level component declarations cannot always be distinguished from ordinary directories by a standalone source path. Require the caller or surrounding repository context to identify the plugin name and registered output path; do not invent a namespace from a coincidental `skills/` directory.

Handle special features explicitly:

- `allowed-tools` is a permission grant for the skill invocation. It is not equivalent to a custom agent's `tools` visibility list. Produce required session/project allow rules or mark the conversion lossy.
- `disallowed-tools` can be preserved through a companion agent's `disallowedTools`, then select it with `agentType`.
- Skill hooks do not travel inside workflow JavaScript. Move them to project settings or plugin `hooks/hooks.json`, scope them carefully, and report the extra files.
- Plugin-provided subagents ignore their own `hooks`, `mcpServers`, and `permissionMode` fields. Use a project/user companion agent when those fields are essential, or lift hooks, MCP, and permissions into plugin-level configuration and mark the external dependency `WARN/LOSSY`.
- Dynamic shell injection must execute inside an agent. Never interpolate or execute it during conversion unless the user explicitly requests that side effect.
- A manual-only skill may not be preloadable into a worker. Embed its necessary instructions or report the loss.
- Supporting custom agents, MCP servers, or plugins are dependencies; do not imply that a standalone `.js` file contains them.

## Handoff contract

Report all of the following after conversion:

1. Source and generated workflow paths.
2. Selected pattern and why it matches the source.
3. Invocation name and exact `args` shape with one example.
4. Fidelity result (`PASS`, `WARN/LOSSY`, or `FAIL`) and every unresolved dependency.
5. Validator result and the Claude Code version requirement.
6. Whether the workflow was only generated or also run. Never run it unless the user explicitly requested a workflow execution and accepted its scale/cost.
