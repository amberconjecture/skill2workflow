# Claude Code Dynamic Workflow Runtime

This is a compact conversion reference, not a replacement for the official docs. It was checked against Claude Code 2.1.226 on 2026-08-14. If a newer local runtime disagrees, follow its validation error and the current official documentation.

Official sources:

- [Dynamic workflows](https://code.claude.com/docs/en/workflows)
- [Workflow tool reference](https://code.claude.com/docs/en/agent-sdk/typescript#workflow)
- [Claude Code skills](https://code.claude.com/docs/en/skills)
- [Custom subagents](https://code.claude.com/docs/en/sub-agents)
- [Hooks reference](https://code.claude.com/docs/en/hooks)
- [Plugins reference](https://code.claude.com/docs/en/plugins-reference)
- [Worktrees](https://code.claude.com/docs/en/worktrees)

## Contents

1. File and metadata contract
2. Runtime globals
3. Limits and resume safety
4. Placement, arguments, and permissions

## File and metadata contract

Use a `.js` file containing plain JavaScript with top-level `await` and `return`. The first statement must be a pure-literal metadata export:

```js
export const meta = {
  name: 'audit-routes',
  description: 'Audit route handlers and verify findings',
  whenToUse: 'Use for a repository-wide route security audit',
  phases: [
    { title: 'Discover', detail: 'Find route handlers' },
    { title: 'Audit' },
    { title: 'Verify', model: 'opus' },
  ],
}
```

`name` and `description` are required non-empty strings. `whenToUse` and `phases` are optional. A phase recognizes `title` and optional `detail` and `model`. Do not use variables, calls, spread, computed keys, methods, accessors, or interpolated template literals inside `meta`.

## Runtime globals

### `agent(prompt, options?)`

Spawn one subagent. Without `schema`, return its final text. With a JSON Schema, force structured output and return the validated object.

Supported current options include:

```js
{
  label: 'audit:users.ts',
  phase: 'Audit',
  schema: { type: 'object', required: ['findings'], properties: {} },
  model: 'sonnet',
  effort: 'high',
  isolation: 'worktree',
  agentType: 'security-reviewer',
}
```

Omit model and effort overrides unless the task warrants them. Use the agent option `isolation: 'worktree'` when parallel agents may edit overlapping working-tree state. Worktrees use the external Claude setting `worktree.baseRef`, defaulting to `fresh` from the remote default branch. Put `{ "worktree": { "baseRef": "head" } }` in project `.claude/settings.json` or an authorized user settings file when current commits matter; `worktree` is not an `agent()` option. Neither mode includes uncommitted caller changes. Isolation does not merge edits: require each editing agent to commit and return its worktree plus branch or commit identifier, verify there, merge explicitly, then verify the merged checkout. A stopped agent or terminal API failure can produce `null`; branch or filter explicitly.

### `pipeline(items, stage1, stage2, ...)`

Run each item through all stage callbacks independently. Each callback receives `(previousResult, originalItem, index)`. There is no barrier between stages: item A may reach verification while item B is still executing. A thrown stage drops that item to `null` and skips its remaining stages. Prefer this for item-local multi-stage work.

```js
const results = await pipeline(
  items,
  item => agent(makePrompt(item), { phase: 'Execute' }),
  (draft, item) => draft == null ? null : agent(verifyPrompt(item, draft), { phase: 'Verify' }),
)
return results.filter(Boolean)
```

### `parallel(thunks)`

Run a barrier over functions, not promises. A failed thunk becomes `null`; the call itself does not reject for that slot.

```js
const reviews = (await parallel([
  () => agent('Review correctness'),
  () => agent('Review security'),
])).filter(Boolean)
```

Use a barrier only when the next stage needs the complete prior result set, such as global deduplication or cross-item comparison.

The bundled static validator accepts inline thunk arrays, simple prior `const` bindings, and obvious thunk-producing `.map()`, `Array.from()`, or `Array.of()` expressions. It warns when a dynamic collection cannot be proven; inline or simplify that construction before strict validation.

### Other globals

- `phase(title)`: start a progress group. Keep titles identical to `meta.phases[].title`.
- `log(message)`: show a progress narration line.
- `args`: invocation input as a real JavaScript value; it is `undefined` when omitted.
- `budget`: `{ total, spent(), remaining() }`. `remaining()` is `Infinity` when `total` is null, so never use it as the only loop bound.
- `workflow(nameOrRef, args?)`: run a saved workflow or `{scriptPath}` as a child. Nesting is limited to one level.

Assign `phase` explicitly in `pipeline` and `parallel` agent options; relying on mutable global phase state inside concurrent callbacks can group agents incorrectly.

## Limits and resume safety

- Claude Code 2.1.154 or newer is required.
- The orchestrator has no direct filesystem, shell, web, or Node API access. Delegate that work to agents.
- Module loading, including `import()`, is forbidden.
- Direct `fetch()`, `with (...)`, and `await using` declarations are unavailable, and identifiers beginning with `__wRg$` are reserved by the current runtime.
- Mid-run user input is unavailable. Split human approval gates into separate workflows.
- Concurrency is at most 16 agents and may be lower on CPU-constrained systems.
- A run is capped at 1,000 agent calls. Current 2.1.226 runtime separately accepts at most 4,096 items in one `pipeline` or `parallel` call; that array bound does not raise the agent-call budget. Size dynamic work as `fixed agent calls + item count * agent calls per item <= 1,000`.
- Current 2.1.226 loader rejects scripts over 524,288 bytes.
- `Date.now()`, `Math.random()`, and argumentless `new Date()` are unavailable because they break deterministic resume. Pass time or seeds through `args`.
- Resume works only in the same session. Agent calls before the first changed call may replay from cache; preserve stable call order and inputs.
- Log any sampling, truncation, retry cap, or coverage limit. Silent caps misrepresent completeness.

## Placement, arguments, and permissions

Save project workflows under `.claude/workflows/<name>.js` and personal workflows under `~/.claude/workflows/<name>.js` (or the configured `CLAUDE_CONFIG_DIR/workflows`). Plugin workflows live under `<plugin>/workflows/` unless the plugin manifest overrides `workflows`.

Saved workflows run as `/<name>`. Pass arrays and objects as actual structured `args`, never JSON-encoded strings. Document the accepted shape at handoff.

Workers inherit the session's permission environment and run in `acceptEdits`; Bash, web, and MCP calls outside the allow rules may still prompt. A skill's `allowed-tools` grant does not become a workflow or agent visibility list. Generate permission prerequisites or mark that mapping lossy. Restrictive `disallowed-tools` behavior can be preserved with a companion custom agent and `agentType`.
