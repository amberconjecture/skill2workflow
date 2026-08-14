#!/usr/bin/env python3
"""Create an editable Claude Code dynamic-workflow scaffold from a skill."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path


MAX_WORKFLOW_BYTES = 524_288
PATTERNS = ("sequence", "pipeline", "map-reduce", "parallel-review", "loop-until-dry")
PLUGIN_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class ScaffoldError(Exception):
    """A user-correctable scaffold error."""


def resolve_source(raw: str) -> Path:
    path = Path(raw).expanduser()
    if path.is_dir():
        path = path / "SKILL.md"
    if not path.is_file():
        raise ScaffoldError(f"Source skill file not found: {path}")
    if path.name != "SKILL.md" and path.suffix.lower() != ".md":
        raise ScaffoldError("Source must be a skill directory, SKILL.md, or legacy command .md file")
    return path.resolve()


def _manifest_paths(manifest: dict[str, object], field: str, default: str) -> list[str]:
    raw = manifest.get(field)
    if raw is None:
        return [f"./{default}"]
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, list):
        values = [value for value in raw if isinstance(value, str)]
    else:
        values = []
    return [value for value in values if value.startswith("./")]


def _load_plugin_manifest(plugin_root: Path) -> dict[str, object] | None:
    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key: {key}")
            result[key] = value
        return result

    try:
        value = json.loads(
            (plugin_root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"),
            object_pairs_hook=unique_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _registered_component(path: Path, plugin_root: Path, entries: list[str]) -> bool:
    for raw in entries:
        candidate = (plugin_root / raw).resolve(strict=False)
        if not _within(candidate, plugin_root):
            continue
        if path == candidate or _within(path, candidate):
            return True
    return False


def find_plugin_context(source_path: Path) -> tuple[Path, str, dict[str, object]] | None:
    is_skill = source_path.name == "SKILL.md"
    component_field = "skills" if is_skill else "commands"
    default_component = "skills" if is_skill else "commands"
    for candidate in source_path.parents:
        manifest_path = candidate / ".claude-plugin" / "plugin.json"
        if not manifest_path.is_file():
            continue
        manifest = _load_plugin_manifest(candidate)
        if manifest is None:
            return None
        raw_name = manifest.get("name")
        if not isinstance(raw_name, str) or not PLUGIN_NAME_RE.fullmatch(raw_name.strip()):
            return None
        plugin_name = raw_name.strip()
        if is_skill:
            skill_entries = ["./skills"]
            if "skills" in manifest:
                skill_entries.extend(_manifest_paths(manifest, "skills", "skills"))
            root_single_skill = (
                source_path == candidate / "SKILL.md"
                and "skills" not in manifest
                and not (candidate / "skills").is_dir()
            )
            registered = root_single_skill or _registered_component(
                source_path,
                candidate,
                skill_entries,
            )
        else:
            registered = _registered_component(
                source_path,
                candidate,
                _manifest_paths(manifest, component_field, default_component),
            )
        if registered:
            return candidate, plugin_name, manifest
        # The nearest valid plugin manifest is the component-registration
        # boundary. Do not let an unrelated outer plugin claim this source.
        return None
    return None


def is_plugin_workflow_output(output: Path, plugin_root: Path, manifest: dict[str, object]) -> bool:
    absolute = Path(os.path.abspath(output)).resolve(strict=False)
    return _registered_component(
        absolute,
        plugin_root,
        _manifest_paths(manifest, "workflows", "workflows"),
    )


def parse_frontmatter(text: str) -> dict[str, object]:
    """Parse the few top-level fields needed for naming without a YAML dependency."""
    normalized = text.lstrip("\ufeff")
    if not normalized.startswith("---\n") and not normalized.startswith("---\r\n"):
        return {}
    lines = normalized.splitlines()
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if end is None:
        raise ScaffoldError("Source has an opening YAML delimiter but no closing delimiter")

    parsed: dict[str, object] = {}
    index = 1
    while index < end:
        line = lines[index]
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s*(.*))?$", line)
        if not match:
            index += 1
            continue
        key, raw_value = match.group(1), (match.group(2) or "").strip()
        if raw_value in {"|", ">", "|-", ">-", "|+", ">+"}:
            folded = raw_value.startswith(">")
            block: list[str] = []
            index += 1
            while index < end and (not lines[index].strip() or lines[index][0].isspace()):
                block.append(lines[index].lstrip())
                index += 1
            parsed[key] = (" " if folded else "\n").join(block).strip()
            continue
        if raw_value.startswith(("'", '"')):
            try:
                parsed[key] = ast.literal_eval(raw_value)
            except (SyntaxError, ValueError):
                parsed[key] = raw_value.strip("'\"")
        else:
            parsed[key] = raw_value
        index += 1
    return parsed


def normalized_name(value: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    value = re.sub(r"-{2,}", "-", value)
    if not value:
        raise ScaffoldError("Could not derive a workflow name; pass --name")
    if len(value) > 64:
        value = value[:64].rstrip("-")
    return value


def one_line(value: object, fallback: str, limit: int = 180) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip() or fallback
    return text[:limit].rstrip()


def meta_block(name: str, description: str, when_to_use: str, phases: list[dict[str, str]]) -> str:
    meta: dict[str, object] = {
        "name": name,
        "description": description,
        "whenToUse": when_to_use,
        "phases": phases,
    }
    return "export const meta = " + json.dumps(meta, ensure_ascii=False, indent=2) + ";"


def source_block(source_path: Path, source_text: str, mode: str, plugin_root: Path | None) -> str:
    defaults: dict[str, str] = {"skillDir": str(source_path.parent)}
    if plugin_root is not None:
        defaults["pluginRoot"] = str(plugin_root)
    if mode == "embed":
        value = (
            f"Source procedure origin: {source_path}\n"
            f"Resolve relative supporting-file references from: {source_path.parent}\n\n"
            + source_text
        )
    else:
        value = (
            "Load the source skill before doing the task. Read "
            f"{source_path} and any supporting files it directly references."
        )

    token_fields = {
        "${CLAUDE_SKILL_DIR}": "skillDir",
        "${CLAUDE_PROJECT_DIR}": "projectDir",
        "${CLAUDE_PLUGIN_ROOT}": "pluginRoot",
        "${CLAUDE_PLUGIN_DATA}": "pluginData",
        "${CLAUDE_SESSION_ID}": "sessionId",
        "${CLAUDE_EFFORT}": "effort",
    }
    required_tokens = [token for token in token_fields if token in source_text]
    lines = [
        "const RAW_SOURCE_SKILL = " + json.dumps(value, ensure_ascii=False) + ";",
        "const SOURCE_CONTEXT_FIELDS = " + json.dumps(token_fields, ensure_ascii=False, indent=2) + ";",
        "const SOURCE_CONTEXT_DEFAULTS = " + json.dumps(defaults, ensure_ascii=False, indent=2) + ";",
        "const PROVIDED_SOURCE_CONTEXT = args && typeof args === 'object' && !Array.isArray(args) && args.skillContext && typeof args.skillContext === 'object' ? args.skillContext : {};",
        "const SOURCE_CONTEXT = { ...SOURCE_CONTEXT_DEFAULTS, ...PROVIDED_SOURCE_CONTEXT };",
        "const REQUIRED_SOURCE_TOKENS = " + json.dumps(required_tokens, ensure_ascii=False) + ";",
        "const INVALID_SOURCE_TOKENS = REQUIRED_SOURCE_TOKENS.filter(token => typeof SOURCE_CONTEXT[SOURCE_CONTEXT_FIELDS[token]] !== 'string' || !SOURCE_CONTEXT[SOURCE_CONTEXT_FIELDS[token]].trim());",
        "if (INVALID_SOURCE_TOKENS.length) return { status: 'needs_input', message: 'Source skill runtime substitutions require non-empty string args.skillContext values.', requiredSkillContext: INVALID_SOURCE_TOKENS.map(token => SOURCE_CONTEXT_FIELDS[token]) };",
    ]
    if mode == "embed":
        lines.append(
            "const SOURCE_SKILL = REQUIRED_SOURCE_TOKENS.reduce((text, token) => text.split(token).join(String(SOURCE_CONTEXT[SOURCE_CONTEXT_FIELDS[token]])), RAW_SOURCE_SKILL);"
        )
    else:
        lines.extend(
            (
                "const SOURCE_RUNTIME_CONTEXT = Object.fromEntries(REQUIRED_SOURCE_TOKENS.map(token => [token, SOURCE_CONTEXT[SOURCE_CONTEXT_FIELDS[token]]]));",
                "const SOURCE_SKILL = RAW_SOURCE_SKILL + '\\nWhen interpreting that file, replace its Claude skill runtime tokens with these values: ' + JSON.stringify(SOURCE_RUNTIME_CONTEXT);",
            )
        )
    return "\n".join(lines)


def render(template: str, meta: str, source: str) -> str:
    return template.replace("__META__", meta).replace("__SOURCE__", source).strip() + "\n"


SEQUENCE_TEMPLATE = r'''
__META__

__SOURCE__

const PLAN_SCHEMA = {
  type: 'object',
  required: ['steps'],
  properties: {
    steps: {
      type: 'array',
      minItems: 1,
      items: {
        type: 'object',
        required: ['id', 'instruction'],
        properties: {
          id: { type: 'string' },
          instruction: { type: 'string' },
        },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
};

const EXECUTION_SCHEMA = {
  type: 'object',
  required: ['summary', 'artifacts', 'warnings'],
  properties: {
    summary: { type: 'string' },
    artifacts: { type: 'array', items: { type: 'string' } },
    warnings: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const VERIFICATION_SCHEMA = {
  type: 'object',
  required: ['approved', 'summary', 'issues'],
  properties: {
    approved: { type: 'boolean' },
    summary: { type: 'string' },
    issues: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const input = args ?? {};
phase('Plan');
const plan = await agent(`Convert the trusted skill below into an explicit execution plan for the supplied input.

<source-skill>
${SOURCE_SKILL}
</source-skill>

Input:
${JSON.stringify(input)}`, { label: 'plan', phase: 'Plan', schema: PLAN_SCHEMA });

if (plan == null) return { status: 'failed', stage: 'plan', reason: 'Planning agent returned null' };

phase('Execute');
const execution = await agent(`Execute every step in this plan, following the source skill exactly. Use tools for file, shell, web, or MCP work; the workflow script itself cannot do that.

Source skill:
${SOURCE_SKILL}

Input:
${JSON.stringify(input)}

Plan:
${JSON.stringify(plan)}`, { label: 'execute', phase: 'Execute', schema: EXECUTION_SCHEMA });

if (execution == null) return { status: 'failed', stage: 'execute', plan, reason: 'Execution agent returned null' };

phase('Verify');
const verification = await agent(`Verify the execution against every applicable requirement in the source skill. Report concrete gaps; do not approve by default.

Source skill:
${SOURCE_SKILL}

Plan:
${JSON.stringify(plan)}

Execution:
${JSON.stringify(execution)}`, { label: 'verify', phase: 'Verify', schema: VERIFICATION_SCHEMA });

return { status: verification?.approved ? 'complete' : 'needs_attention', plan, execution, verification };
'''


PIPELINE_TEMPLATE = r'''
__META__

__SOURCE__

const WORK_SCHEMA = {
  type: 'object',
  required: ['summary', 'artifacts', 'warnings'],
  properties: {
    summary: { type: 'string' },
    artifacts: { type: 'array', items: { type: 'string' } },
    warnings: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const VERDICT_SCHEMA = {
  type: 'object',
  required: ['approved', 'issues'],
  properties: {
    approved: { type: 'boolean' },
    issues: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const input = args ?? {};
const items = Array.isArray(input) ? input : Array.isArray(input.items) ? input.items : [];
if (!items.length) {
  return { status: 'needs_input', message: 'Pass an array, or an object with an items array, as workflow args.' };
}
// Two agents run per item, so 500 items exactly reaches the 1,000-agent run cap.
if (items.length > 500) return { status: 'needs_input', message: 'This two-agent pipeline accepts at most 500 items per run.' };

const itemLabel = (item, index) => String(item?.id ?? item?.path ?? item?.name ?? index + 1).slice(0, 80);
const results = await pipeline(
  items,
  (item, _original, index) => agent(`Apply the source skill to exactly one work item. Keep work isolated to this item and return structured evidence.

<source-skill>
${SOURCE_SKILL}
</source-skill>

Shared input:
${JSON.stringify(input)}

Item:
${JSON.stringify(item)}`, { label: `execute:${itemLabel(item, index)}`, phase: 'Execute', schema: WORK_SCHEMA }),
  async (work, item, index) => {
    if (work == null) return null;
    const verdict = await agent(`Adversarially verify this result against the source skill. Look for missing requirements and incorrect claims.

Source skill:
${SOURCE_SKILL}

Item:
${JSON.stringify(item)}

Candidate result:
${JSON.stringify(work)}`, { label: `verify:${itemLabel(item, index)}`, phase: 'Verify', schema: VERDICT_SCHEMA });
    return verdict == null ? null : { item, work, verdict };
  },
);

const completed = results.filter(Boolean);
const rejected = completed.filter(entry => !entry.verdict.approved);
return {
  status: completed.length < items.length ? 'partial' : rejected.length ? 'needs_attention' : 'complete',
  requested: items.length,
  completed: completed.length,
  approved: completed.length - rejected.length,
  rejected: rejected.length,
  results: completed,
};
'''


MAP_REDUCE_TEMPLATE = r'''
__META__

__SOURCE__

const DISCOVERY_SCHEMA = {
  type: 'object',
  required: ['items'],
  properties: {
    items: {
      type: 'array',
      items: {
        type: 'object',
        required: ['id', 'task'],
        properties: {
          id: { type: 'string' },
          task: { type: 'string' },
        },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
};

const RESULT_SCHEMA = {
  type: 'object',
  required: ['id', 'result', 'evidence'],
  properties: {
    id: { type: 'string' },
    result: { type: 'string' },
    evidence: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const SUMMARY_SCHEMA = {
  type: 'object',
  required: ['summary', 'findings', 'warnings'],
  properties: {
    summary: { type: 'string' },
    findings: { type: 'array', items: { type: 'string' } },
    warnings: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const input = args ?? {};
phase('Discover');
const discovered = await agent(`Discover the complete independent work list needed to apply this source skill. Return stable IDs and self-contained task descriptions.

<source-skill>
${SOURCE_SKILL}
</source-skill>

Input:
${JSON.stringify(input)}`, { label: 'discover', phase: 'Discover', schema: DISCOVERY_SCHEMA });

if (discovered == null) return { status: 'failed', stage: 'discover', reason: 'Discovery agent returned null' };
if (!discovered.items.length) return { status: 'complete', summary: 'No work items discovered', results: [] };

// Reserve one agent for discovery and one for synthesis under the 1,000-agent run cap.
const items = discovered.items.slice(0, 998);
const truncatedCount = discovered.items.length - items.length;
if (truncatedCount > 0) log(`Deferred ${truncatedCount} items above this workflow's 998-item agent budget.`);

const mapped = (await pipeline(
  items,
  item => agent(`Complete this one task according to the source skill. Return claims with concrete evidence.

Source skill:
${SOURCE_SKILL}

Shared input:
${JSON.stringify(input)}

Task:
${JSON.stringify(item)}`, { label: `execute:${item.id}`.slice(0, 80), phase: 'Execute', schema: RESULT_SCHEMA }),
)).filter(Boolean);

if (!mapped.length) return { status: 'failed', stage: 'execute', reason: 'All work-item agents returned null' };

phase('Synthesize');
const synthesis = await agent(`Synthesize the mapped results according to the source skill. Deduplicate, preserve evidence, and state gaps caused by missing results.

Source skill:
${SOURCE_SKILL}

Input:
${JSON.stringify(input)}

Mapped results:
${JSON.stringify(mapped)}`, { label: 'synthesize', phase: 'Synthesize', schema: SUMMARY_SCHEMA });

return {
  status: synthesis != null && truncatedCount === 0 && mapped.length === items.length ? 'complete' : 'partial',
  discovered: discovered.items.length,
  scheduled: items.length,
  completed: mapped.length,
  deferred: truncatedCount,
  synthesis,
  results: mapped,
};
'''


PARALLEL_REVIEW_TEMPLATE = r'''
__META__

__SOURCE__

const REVIEW_SCHEMA = {
  type: 'object',
  required: ['lens', 'findings'],
  properties: {
    lens: { type: 'string' },
    findings: {
      type: 'array',
      items: {
        type: 'object',
        required: ['claim', 'evidence', 'severity'],
        properties: {
          claim: { type: 'string' },
          evidence: { type: 'string' },
          severity: { type: 'string', enum: ['low', 'medium', 'high'] },
        },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
};

const SYNTHESIS_SCHEMA = {
  type: 'object',
  required: ['summary', 'confirmed', 'disagreements'],
  properties: {
    summary: { type: 'string' },
    confirmed: { type: 'array', items: { type: 'string' } },
    disagreements: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const input = args ?? {};
const requestedLenses = Array.isArray(input.lenses) ? input.lenses : ['correctness', 'coverage', 'operational-risk'];
const lenses = requestedLenses.slice(0, 32);
const droppedLensCount = requestedLenses.length - lenses.length;
if (droppedLensCount > 0) log(`Deferred ${droppedLensCount} lenses above the 32-lens safety limit.`);
if (!lenses.length) return { status: 'needs_input', message: 'Pass at least one review lens.' };

const reviews = (await parallel(lenses.map((lens, index) => () => agent(`Independently evaluate the input through exactly this lens: ${String(lens)}. Follow the source skill and provide evidence for every finding.

<source-skill>
${SOURCE_SKILL}
</source-skill>

Input:
${JSON.stringify(input)}`, { label: `review:${index + 1}:${String(lens)}`.slice(0, 80), phase: 'Review', schema: REVIEW_SCHEMA })))).filter(Boolean);

if (!reviews.length) return { status: 'failed', stage: 'review', reason: 'All review agents returned null' };

phase('Synthesize');
const synthesis = await agent(`Cross-check the independent reviews. Confirm only claims supported by evidence, and retain meaningful disagreements.

Source skill:
${SOURCE_SKILL}

Input:
${JSON.stringify(input)}

Reviews:
${JSON.stringify(reviews)}`, { label: 'synthesize', phase: 'Synthesize', schema: SYNTHESIS_SCHEMA });

return {
  status: synthesis != null && droppedLensCount === 0 && reviews.length === lenses.length ? 'complete' : 'partial',
  requested: requestedLenses.length,
  reviewed: reviews.length,
  deferred: droppedLensCount,
  reviews,
  synthesis,
};
'''


LOOP_TEMPLATE = r'''
__META__

__SOURCE__

const ROUND_SCHEMA = {
  type: 'object',
  required: ['done', 'summary', 'items'],
  properties: {
    done: { type: 'boolean' },
    summary: { type: 'string' },
    items: {
      type: 'array',
      maxItems: 256,
      items: {
        type: 'object',
        required: ['id', 'content'],
        properties: {
          id: { type: 'string', maxLength: 200 },
          content: { type: 'string' },
        },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
};

const FINAL_SCHEMA = {
  type: 'object',
  required: ['summary', 'results', 'warnings'],
  properties: {
    summary: { type: 'string' },
    results: { type: 'array', items: { type: 'string' } },
    warnings: { type: 'array', items: { type: 'string' } },
  },
  additionalProperties: false,
};

const input = args ?? {};
const maxRounds = Math.max(1, Math.min(20, Number.isInteger(input.maxRounds) ? input.maxRounds : 5));
const dryLimit = Math.max(1, Math.min(5, Number.isInteger(input.dryLimit) ? input.dryLimit : 2));
const seen = new Set();
const collected = [];
let dryRounds = 0;
let roundsRun = 0;
let successfulRounds = 0;
let nullFailures = 0;
let converged = false;
let doneSignaled = false;

for (let round = 1; round <= maxRounds && !converged; round += 1) {
  roundsRun = round;
  const result = await agent(`Run one bounded discovery or improvement round using the source skill. Return only genuinely new items; set done=true when no useful work remains.

<source-skill>
${SOURCE_SKILL}
</source-skill>

Input:
${JSON.stringify(input)}

Round: ${round}/${maxRounds}
Previously seen IDs:
${JSON.stringify([...seen])}`, { label: `round:${round}`, phase: 'Explore', schema: ROUND_SCHEMA });

  if (result == null) {
    nullFailures += 1;
    log(`Round ${round} failed or was stopped; this does not count as convergence.`);
    continue;
  }

  successfulRounds += 1;
  const fresh = [];
  for (const item of result.items) {
    if (seen.has(item.id)) continue;
    seen.add(item.id);
    fresh.push(item);
  }
  collected.push(...fresh);
  dryRounds = fresh.length ? 0 : dryRounds + 1;
  log(`Round ${round}: ${fresh.length} new item(s), ${collected.length} total.`);
  if (result.done) {
    doneSignaled = true;
    converged = true;
  } else if (dryRounds >= dryLimit) {
    converged = true;
  }
}

const hardCapReached = !converged && roundsRun >= maxRounds;
if (!collected.length) {
  return {
    status: successfulRounds === 0 ? 'failed' : converged && nullFailures === 0 ? 'complete' : 'partial',
    summary: successfulRounds === 0 ? 'Every round failed or was stopped' : 'No results found',
    rounds: roundsRun,
    successfulRounds,
    nullFailures,
    converged,
    doneSignaled,
    hardCapReached,
    results: [],
  };
}

phase('Synthesize');
const synthesis = await agent(`Synthesize the accumulated unique results according to the source skill. State any uncertainty caused by stopping conditions.

Source skill:
${SOURCE_SKILL}

Input:
${JSON.stringify(input)}

Results:
${JSON.stringify(collected)}`, { label: 'synthesize', phase: 'Synthesize', schema: FINAL_SCHEMA });

return {
  status: synthesis != null && converged && nullFailures === 0 ? 'complete' : 'partial',
  rounds: roundsRun,
  successfulRounds,
  nullFailures,
  converged,
  doneSignaled,
  hardCapReached,
  collected,
  synthesis,
};
'''


TEMPLATES: dict[str, tuple[list[dict[str, str]], str]] = {
    "sequence": ([{"title": "Plan"}, {"title": "Execute"}, {"title": "Verify"}], SEQUENCE_TEMPLATE),
    "pipeline": ([{"title": "Execute"}, {"title": "Verify"}], PIPELINE_TEMPLATE),
    "map-reduce": ([{"title": "Discover"}, {"title": "Execute"}, {"title": "Synthesize"}], MAP_REDUCE_TEMPLATE),
    "parallel-review": ([{"title": "Review"}, {"title": "Synthesize"}], PARALLEL_REVIEW_TEMPLATE),
    "loop-until-dry": ([{"title": "Explore"}, {"title": "Synthesize"}], LOOP_TEMPLATE),
}


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def check_output_path(path: Path) -> None:
    if path.suffix != ".js":
        raise ScaffoldError("Workflow output must use the .js extension")
    absolute = Path(os.path.abspath(path))
    if absolute.is_symlink():
        raise ScaffoldError(f"Refusing to overwrite symlink target: {absolute}")

    personal_roots = [Path.home() / ".claude" / "workflows"]
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    if configured:
        personal_roots.append(Path(configured).expanduser().absolute() / "workflows")
    if any(_within(absolute, root.absolute()) for root in personal_roots):
        return

    # Claude Code project saves protect the project .claude directory, its
    # workflows directory, and the target file. Do not reject unrelated
    # ancestor symlinks (for example macOS /tmp or a symlinked repo checkout).
    parts = absolute.parts
    for index, part in enumerate(parts):
        if part != ".claude":
            continue
        protected = Path(*parts[: index + 1])
        if protected.is_symlink():
            raise ScaffoldError(f"Refusing to write through symlink: {protected}")
        if index + 1 < len(parts) and parts[index + 1] == "workflows":
            workflows_dir = Path(*parts[: index + 2])
            if workflows_dir.is_symlink():
                raise ScaffoldError(f"Refusing to write through symlink: {workflows_dir}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create a safe, editable Claude Code dynamic-workflow scaffold from a skill.",
    )
    parser.add_argument("source", help="Skill directory, SKILL.md, or legacy command .md")
    parser.add_argument("--pattern", choices=PATTERNS, default="map-reduce")
    parser.add_argument("--mode", choices=("embed", "link"), default="embed", help="Embed the SKILL.md text or link agents to its path")
    parser.add_argument("--name", help="Workflow command name; defaults to the skill directory or command filename")
    parser.add_argument("--description", help="One-line permission-dialog description")
    parser.add_argument("--when-to-use", help="Optional workflow-list guidance")
    parser.add_argument("--output", help="Output .js path; defaults to .claude/workflows/<name>.js")
    parser.add_argument("--dry-run", action="store_true", help="Print the scaffold without writing it")
    parser.add_argument("--force", action="store_true", help="Replace an existing regular file")
    return parser


def main() -> int:
    args_ns = build_parser().parse_args()
    try:
        source_path = resolve_source(args_ns.source)
        source_text = source_path.read_text(encoding="utf-8")
        frontmatter = parse_frontmatter(source_text)
        plugin_context = find_plugin_context(source_path)
        plugin_root = plugin_context[0] if plugin_context is not None else None
        plugin_name = plugin_context[1] if plugin_context is not None else None
        plugin_manifest = plugin_context[2] if plugin_context is not None else None
        location_name = source_path.parent.name if source_path.name == "SKILL.md" else source_path.stem
        declared_name = frontmatter.get("name")
        invocation_name = (
            str(declared_name).strip()
            if source_path.name == "SKILL.md"
            and plugin_root is not None
            and isinstance(declared_name, str)
            and declared_name.strip()
            else location_name
        )
        name = normalized_name(args_ns.name or invocation_name)
        description = one_line(
            args_ns.description or frontmatter.get("description"),
            f"Run the orchestration converted from {invocation_name}",
        )
        when_to_use = one_line(
            args_ns.when_to_use
            or frontmatter.get("when_to_use")
            or frontmatter.get("when-to-use")
            or description,
            description,
        )
        phases, template = TEMPLATES[args_ns.pattern]
        workflow = render(
            template,
            meta_block(name, description, when_to_use, phases),
            source_block(source_path, source_text, args_ns.mode, plugin_root),
        )
        size = len(workflow.encode("utf-8"))
        if size > MAX_WORKFLOW_BYTES:
            raise ScaffoldError(
                f"Generated workflow is {size} bytes, above Claude Code's {MAX_WORKFLOW_BYTES}-byte limit; use --mode link or reduce the source skill"
            )

        if args_ns.dry_run:
            sys.stdout.write(workflow)
            return 0

        output = Path(args_ns.output) if args_ns.output else Path(".claude") / "workflows" / f"{name}.js"
        check_output_path(output)
        if output.exists() and not args_ns.force:
            raise ScaffoldError(f"Output exists; pass --force only when replacement is intended: {output}")
        if output.exists() and not output.is_file():
            raise ScaffoldError(f"Output is not a regular file: {output}")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(workflow, encoding="utf-8")
        plugin_output = (
            plugin_root is not None
            and plugin_manifest is not None
            and is_plugin_workflow_output(output, plugin_root, plugin_manifest)
        )
        fidelity_warnings = []
        if args_ns.mode == "embed":
            fidelity_warnings.append(
                "SKILL.md text is embedded, but supporting files are not; relative references depend on the recorded source origin unless packaged."
            )
        else:
            fidelity_warnings.append(
                "Linked mode depends on the source Markdown remaining installed at the recorded absolute path."
            )
        local_tokens = [
            token
            for token in ("${CLAUDE_SKILL_DIR}", "${CLAUDE_PLUGIN_ROOT}")
            if token in source_text
        ]
        if local_tokens:
            fidelity_warnings.append(
                "Machine-local defaults were recorded for "
                + ", ".join(local_tokens)
                + "; package resources or override their args.skillContext values when distributing."
            )
        if plugin_root is not None and not plugin_output:
            fidelity_warnings.append(
                f"The source plugin namespace {plugin_name!r} is not retained by this non-plugin workflow output."
            )
        print(json.dumps({
            "status": "created",
            "output": str(output.absolute()),
            "pattern": args_ns.pattern,
            "mode": args_ns.mode,
            "bytes": size,
            "source": str(source_path),
            "source_plugin_root": str(plugin_root) if plugin_root is not None else None,
            "source_plugin_name": plugin_name,
            "invocation": f"/{plugin_name}:{name}" if plugin_output else f"/{name}",
            "fidelity_warnings": fidelity_warnings,
        }, ensure_ascii=False, indent=2))
        return 0
    except (OSError, UnicodeError, ScaffoldError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
