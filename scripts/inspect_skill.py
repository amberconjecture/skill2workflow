#!/usr/bin/env python3
"""Inspect a Claude Code skill or legacy command without modifying it.

The inspector intentionally uses only the Python standard library.  It emits a
deterministic report that a human (or a conversion tool) can use before moving
prompt-driven skill behavior into a Claude Code dynamic workflow.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import stat
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit


SCHEMA_VERSION = 1
MAX_PLUGIN_MANIFEST_BYTES = 1_048_576
IGNORED_DIRECTORIES = {
    ".git",
    ".hg",
    ".idea",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".svn",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
}

TOP_LEVEL_KEY_RE = re.compile(
    r"^(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)\s*:\s*(?P<value>.*)$"
)
MARKDOWN_LINK_RE = re.compile(
    r"!?\[[^\]\n]*\]\(\s*(?P<target><[^>]+>|[^)\n]+?)\s*\)"
)
RESOURCE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?P<path>"
    r"(?:(?:\$\{CLAUDE_(?:SKILL_DIR|PROJECT_DIR|PLUGIN_ROOT|PLUGIN_DATA)\}|"
    r"\$CLAUDE_(?:SKILL_DIR|PROJECT_DIR|PLUGIN_ROOT|PLUGIN_DATA)|~)[/\\])?"
    r"(?:\.{1,2}[/\\])?"
    r"(?:scripts|references|assets|agents|examples|templates)"
    r"(?:[/\\][A-Za-z0-9_.@%+={},${}()\[\]*?~-]+)+"
    r")"
)
EXPLICIT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\.}>-])"
    r"(?P<path>"
    r"(?:(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|"
    r"\$[A-Za-z_][A-Za-z0-9_]*|~|\.{1,2})[/\\]"
    r"[A-Za-z0-9_.@%+={},${}()\[\]*?~-]+(?:[/\\][A-Za-z0-9_.@%+={},${}()\[\]*?~-]+)*)"
    r"|(?:/(?:[A-Za-z0-9_.@%+={}$()\[\]*?~-]+/)+[A-Za-z0-9_.@%+={}$()\[\]*?~-]+)"
    r"|(?:[A-Za-z]:[\\/][A-Za-z0-9_.@%+={}$()\[\]*?~-]+"
    r"(?:[\\/][A-Za-z0-9_.@%+={}$()\[\]*?~-]+)*)"
    r")"
)
INLINE_INJECTION_RE = re.compile(r"!`(?P<command>[^`\n]+)`")
FENCE_INJECTION_START_RE = re.compile(r"^\s*`{3,}!\s*$")
FENCE_END_RE = re.compile(r"^\s*`{3,}\s*$")
HEADING_RE = re.compile(r"^(?P<marks>#{1,6})\s+(?P<title>.+?)\s*#*\s*$")
WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")
GLOB_META_RE = re.compile(r"[*?\[]")
PLUGIN_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

ORCHESTRATION_PATTERNS: Sequence[Tuple[str, re.Pattern[str], str]] = (
    (
        "fan_out",
        re.compile(
            r"\b(?:fan[- ]?out|in parallel|parallel(?:ly)?|concurrent(?:ly)?|"
            r"one (?:agent|worker|task) per|for each)\b|并行|每(?:个|项).*(?:代理|任务)",
            re.IGNORECASE,
        ),
        "pipeline() or a bounded Promise.all-style fan-out may fit this step",
    ),
    (
        "iteration",
        re.compile(
            r"\b(?:repeat|retry|iterate|loop|rounds?|until|while|fixed point|"
            r"no (?:new|more) (?:results?|findings?))\b|重复|重试|迭代|循环|直到",
            re.IGNORECASE,
        ),
        "encode the stop condition and a hard round/agent limit in script control flow",
    ),
    (
        "sequence",
        re.compile(
            r"\b(?:first|then|after(?:wards)?|before|next|finally|phase|stage|"
            r"step|sequential(?:ly)?)\b|首先|然后|随后|最后|阶段|步骤",
            re.IGNORECASE,
        ),
        "represent the ordered phases with awaited agent() or pipeline() calls",
    ),
    (
        "verification",
        re.compile(
            r"\b(?:verify|validate|cross[- ]?check|adversarial|review|audit|"
            r"double[- ]?check|quality gate)\b|验证|校验|复核|审查|交叉检查",
            re.IGNORECASE,
        ),
        "preserve this as a separate verifier phase rather than self-review",
    ),
    (
        "aggregation",
        re.compile(
            r"\b(?:aggregate|synthesi[sz]e|merge|combine|deduplicat|rank|"
            r"summari[sz]e|reduce|consensus)\b|汇总|综合|合并|去重|排序|共识",
            re.IGNORECASE,
        ),
        "collect intermediate results in script variables and use a synthesis agent",
    ),
    (
        "delegation",
        re.compile(
            r"\b(?:subagents?|sub-agents?|agent teams?|delegate|delegation|spawn|"
            r"workers?|task tool)\b|子代理|代理团队|委派|分派",
            re.IGNORECASE,
        ),
        "convert conversational delegation into explicit agent() calls",
    ),
    (
        "discovery",
        re.compile(
            r"\b(?:discover|enumerate|list (?:all|every)|find (?:all|every)|"
            r"scan|glob|inventory)\b|发现|枚举|扫描|清单",
            re.IGNORECASE,
        ),
        "use one discovery agent and feed its structured list into pipeline()",
    ),
    (
        "branching",
        re.compile(
            r"\b(?:if|else|otherwise|depending on|condition(?:al|ally)?|branch)\b|"
            r"如果|否则|取决于|条件|分支",
            re.IGNORECASE,
        ),
        "make the branch and fallback behavior explicit in JavaScript",
    ),
)


class InspectionError(Exception):
    """A user-facing input or inspection failure."""


def _indent_width(line: str) -> int:
    """Return a stable indentation width; YAML tabs are expanded to eight."""

    prefix = line[: len(line) - len(line.lstrip(" \t"))]
    return len(prefix.expandtabs(8))


def _remove_yaml_comment(value: str) -> str:
    """Strip an unquoted YAML comment from a scalar."""

    single = False
    double = False
    escaped = False
    depth = 0
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and double:
            escaped = True
            continue
        if char == "'" and not double:
            single = not single
            continue
        if char == '"' and not single:
            double = not double
            continue
        if single or double:
            continue
        if char in "[{(":
            depth += 1
        elif char in "]})" and depth:
            depth -= 1
        elif char == "#" and depth == 0 and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value.rstrip()


def _split_flow_items(value: str, delimiter: str = ",") -> List[str]:
    """Split a YAML flow collection without splitting quoted/nested content."""

    parts: List[str] = []
    start = 0
    single = False
    double = False
    escaped = False
    depth = 0
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and double:
            escaped = True
            continue
        if char == "'" and not double:
            single = not single
            continue
        if char == '"' and not single:
            double = not double
            continue
        if single or double:
            continue
        if char in "[{(":
            depth += 1
        elif char in "]})" and depth:
            depth -= 1
        elif char == delimiter and depth == 0:
            parts.append(value[start:index].strip())
            start = index + 1
    parts.append(value[start:].strip())
    return parts


def _split_flow_pair(value: str) -> Optional[Tuple[str, str]]:
    single = False
    double = False
    escaped = False
    depth = 0
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and double:
            escaped = True
            continue
        if char == "'" and not double:
            single = not single
            continue
        if char == '"' and not single:
            double = not double
            continue
        if single or double:
            continue
        if char in "[{(":
            depth += 1
        elif char in "]})" and depth:
            depth -= 1
        elif char == ":" and depth == 0:
            return value[:index].strip(), value[index + 1 :].strip()
    return None


def _parse_scalar(raw_value: str) -> Any:
    value = _remove_yaml_comment(raw_value).strip()
    if not value:
        return ""

    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'") and len(value) >= 2:
        return value[1:-1].replace("''", "'")

    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_flow_items(inner)]

    if value.startswith("{") and value.endswith("}"):
        inner = value[1:-1].strip()
        if not inner:
            return {}
        result: Dict[str, Any] = {}
        for item in _split_flow_items(inner):
            pair = _split_flow_pair(item)
            if pair is None:
                return value
            key, item_value = pair
            parsed_key = _parse_scalar(key)
            result[str(parsed_key)] = _parse_scalar(item_value)
        return result

    lowered = value.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "~"}:
        return None
    if re.fullmatch(r"[-+]?\d+", value):
        try:
            return int(value, 10)
        except ValueError:
            pass
    if re.fullmatch(
        r"[-+]?(?:(?:\d+\.\d*)|(?:\d*\.\d+)|(?:\d+))(?:[eE][-+]?\d+)?",
        value,
    ) and ("." in value or "e" in lowered):
        try:
            return float(value)
        except ValueError:
            pass
    return value


def _deindent_block(lines: Sequence[str]) -> List[str]:
    nonempty = [line for line in lines if line.strip()]
    if not nonempty:
        return [""] if lines else []
    minimum = min(_indent_width(line) for line in nonempty)
    result: List[str] = []
    for line in lines:
        if not line.strip():
            result.append("")
            continue
        consumed = 0
        index = 0
        while index < len(line) and consumed < minimum and line[index] in " \t":
            consumed += 8 - (consumed % 8) if line[index] == "\t" else 1
            index += 1
        result.append(line[index:].rstrip())
    return result


def _parse_block_scalar(indicator: str, continuation: Sequence[str]) -> str:
    lines = _deindent_block(continuation)
    folded = indicator.startswith(">")
    chomp = indicator[-1:] if indicator[-1:] in {"+", "-"} else ""

    if folded:
        paragraphs: List[str] = []
        current: List[str] = []
        for line in lines:
            if line == "":
                if current:
                    paragraphs.append(" ".join(part.strip() for part in current))
                    current = []
                paragraphs.append("")
            else:
                current.append(line)
        if current:
            paragraphs.append(" ".join(part.strip() for part in current))
        rendered = "\n".join(paragraphs)
    else:
        rendered = "\n".join(lines)

    if chomp == "-":
        return rendered.rstrip("\n")
    if chomp == "+":
        return rendered + ("\n" if continuation else "")
    return rendered.rstrip("\n") + ("\n" if continuation else "")


def _top_level_groups(lines: Sequence[str], list_mode: bool) -> Optional[List[List[str]]]:
    groups: List[List[str]] = []
    for line in lines:
        if not line.strip():
            if groups:
                groups[-1].append(line)
            continue
        if line.lstrip().startswith("#"):
            continue
        if _indent_width(line) == 0:
            content = line.lstrip()
            valid = content.startswith("-") if list_mode else bool(TOP_LEVEL_KEY_RE.match(content))
            if not valid:
                return None
            groups.append([line])
        elif not groups:
            return None
        else:
            groups[-1].append(line)
    return groups


def _parse_indented_block(lines: Sequence[str], warnings: List[str]) -> Any:
    """Best-effort parser for the list/map shapes used by skill frontmatter."""

    normalized = _deindent_block(lines)
    meaningful = [line for line in normalized if line.strip() and not line.lstrip().startswith("#")]
    if not meaningful:
        return None

    first = meaningful[0].lstrip()
    if first.startswith("-"):
        groups = _top_level_groups(normalized, list_mode=True)
        if groups is None:
            warnings.append("complex YAML list preserved as text")
            return "\n".join(normalized).rstrip()
        values: List[Any] = []
        for group in groups:
            head = group[0].lstrip()[1:].strip()
            continuation = group[1:]
            pair = _split_flow_pair(head) if head else None
            if pair is None:
                if continuation:
                    values.append(
                        {
                            "value": _parse_scalar(head) if head else None,
                            "continuation": _parse_indented_block(continuation, warnings),
                        }
                    )
                else:
                    values.append(_parse_scalar(head))
                continue

            key, value = pair
            item: Dict[str, Any] = {}
            if value:
                item[str(_parse_scalar(key))] = _parse_scalar(value)
                if continuation:
                    extra = _parse_indented_block(continuation, warnings)
                    if isinstance(extra, dict):
                        item.update(extra)
                    elif extra is not None:
                        item["continuation"] = extra
            else:
                item[str(_parse_scalar(key))] = (
                    _parse_indented_block(continuation, warnings) if continuation else None
                )
            values.append(item)
        return values

    groups = _top_level_groups(normalized, list_mode=False)
    if groups is None:
        warnings.append("complex YAML block preserved as text")
        return "\n".join(normalized).rstrip()

    result: Dict[str, Any] = {}
    for group in groups:
        match = TOP_LEVEL_KEY_RE.match(group[0].lstrip())
        if match is None:
            continue
        key = match.group("key")
        raw_value = match.group("value")
        continuation = group[1:]
        if raw_value.strip().startswith(("|", ">")):
            parsed = _parse_block_scalar(raw_value.strip().split()[0], continuation)
        elif raw_value.strip():
            parsed = _parse_scalar(raw_value)
            if continuation and any(
                line.strip() and not line.lstrip().startswith("#") for line in continuation
            ):
                warnings.append("indented continuation after scalar key %r preserved as text" % key)
                parsed = str(parsed) + "\n" + "\n".join(_deindent_block(continuation))
        else:
            parsed = _parse_indented_block(continuation, warnings) if continuation else None
        result[key] = parsed
    return result


def _split_frontmatter(text: str) -> Tuple[str, str, bool, int, Optional[Tuple[int, int]], List[str]]:
    """Return raw frontmatter, body, presence, body line, range, warnings."""

    lines = text.splitlines()
    warnings: List[str] = []
    if not lines or lines[0].strip() != "---":
        return "", text, False, 1, None, warnings

    closing_index: Optional[int] = None
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."} and not lines[index].startswith((" ", "\t")):
            closing_index = index
            break
    if closing_index is None:
        warnings.append("opening frontmatter delimiter has no top-level closing delimiter")
        return "", text, False, 1, None, warnings

    frontmatter = "\n".join(lines[1:closing_index])
    body = "\n".join(lines[closing_index + 1 :])
    if text.endswith(("\n", "\r")) and closing_index + 1 < len(lines):
        body += "\n"
    return frontmatter, body, True, closing_index + 2, (1, closing_index + 1), warnings


def _parse_frontmatter(raw: str, base_line: int = 2) -> Tuple[Dict[str, Any], Dict[str, int], List[str]]:
    lines = raw.splitlines()
    fields: Dict[str, Any] = {}
    key_lines: Dict[str, int] = {}
    warnings: List[str] = []
    groups: List[Tuple[str, str, int, List[str]]] = []
    current: Optional[Tuple[str, str, int, List[str]]] = None

    for offset, line in enumerate(lines):
        line_number = base_line + offset
        if not line.strip():
            if current is not None:
                current[3].append(line)  # type: ignore[index]
            continue
        if line.lstrip().startswith("#"):
            if (
                current is not None
                and _indent_width(line) > 0
                and current[1].strip().startswith(("|", ">"))
            ):
                current[3].append(line)  # type: ignore[index]
            continue
        if line.startswith("\t"):
            warnings.append("line %d uses a tab for YAML indentation" % line_number)
        if _indent_width(line) == 0:
            match = TOP_LEVEL_KEY_RE.match(line)
            if match is None:
                warnings.append("line %d is not a supported top-level key" % line_number)
                continue
            if current is not None:
                groups.append(current)
            current = (match.group("key"), match.group("value"), line_number, [])
        elif current is None:
            warnings.append("line %d is indented before any top-level key" % line_number)
        else:
            current[3].append(line)  # type: ignore[index]
    if current is not None:
        groups.append(current)

    for key, raw_value, line_number, continuation in groups:
        if key in fields:
            warnings.append("duplicate top-level key %r at line %d; last value wins" % (key, line_number))
        stripped = raw_value.strip()
        if stripped.startswith(("|", ">")):
            indicator = stripped.split()[0]
            fields[key] = _parse_block_scalar(indicator, continuation)
        elif stripped:
            fields[key] = _parse_scalar(raw_value)
            if continuation and any(
                line.strip() and not line.lstrip().startswith("#") for line in continuation
            ):
                warnings.append(
                    "indented continuation after scalar key %r at line %d preserved as text"
                    % (key, line_number)
                )
                fields[key] = str(fields[key]) + "\n" + "\n".join(
                    _deindent_block(continuation)
                )
        else:
            fields[key] = _parse_indented_block(continuation, warnings) if continuation else None
        key_lines[key] = line_number
    return fields, key_lines, warnings


def _resolve_input(requested: str) -> Tuple[Path, Path, str]:
    candidate = Path(requested).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise InspectionError("input does not exist or cannot be resolved: %s" % candidate) from exc

    if resolved.is_dir():
        source = resolved / "SKILL.md"
        if not source.is_file():
            raise InspectionError("skill directory has no SKILL.md: %s" % resolved)
        return source, resolved, "skill"
    if not resolved.is_file():
        raise InspectionError("input is not a regular file or skill directory: %s" % resolved)
    if resolved.suffix.lower() != ".md":
        raise InspectionError("expected a skill directory, SKILL.md, or legacy command .md file")
    return resolved, resolved.parent, "skill" if resolved.name == "SKILL.md" else "legacy_command"


def _strict_json_object(path: Path) -> Optional[Dict[str, Any]]:
    """Read a small, standards-compliant JSON object without accepting duplicates."""

    try:
        if path.stat().st_size > MAX_PLUGIN_MANIFEST_BYTES:
            return None
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None

    def unique_object(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ValueError("non-finite JSON number: %s" % value)

    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _registered_plugin_component_paths(
    plugin_root: Path,
    manifest: Dict[str, Any],
    field_name: str,
) -> List[Path]:
    """Return conservative, plugin-root-contained component paths."""

    configured = manifest.get(field_name)
    if isinstance(configured, str):
        values = [configured]
    elif isinstance(configured, list) and all(isinstance(value, str) for value in configured):
        values = configured
    else:
        return []

    paths: List[Path] = []
    seen = set()
    for raw_value in values:
        value = raw_value.strip()
        # Claude Code component paths are POSIX-style, plugin-relative, and
        # explicitly begin with "./". Reject variables, globs, traversal, and
        # platform-specific absolute forms instead of guessing their meaning.
        if (
            not value.startswith("./")
            or "\x00" in value
            or "\\" in value
            or "$" in value
            or GLOB_META_RE.search(value)
            or WINDOWS_ABSOLUTE_RE.match(value)
        ):
            continue
        relative_text = value[2:]
        relative = Path(relative_text or ".")
        if relative.is_absolute() or ".." in relative.parts:
            continue
        resolved = (plugin_root / relative).resolve(strict=False)
        try:
            resolved.relative_to(plugin_root)
        except ValueError:
            continue
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            paths.append(resolved)
    return sorted(paths, key=lambda path: str(path))


def _source_is_registered_plugin_skill(
    source: Path,
    plugin_root: Path,
    registered_paths: Sequence[Path],
    include_root_single_skill: bool,
) -> bool:
    if source.name != "SKILL.md":
        return False
    if include_root_single_skill and source == plugin_root / "SKILL.md":
        return True

    default_skills = (plugin_root / "skills").resolve(strict=False)
    try:
        source.relative_to(default_skills)
        return True
    except ValueError:
        pass

    for registered in registered_paths:
        # A manifest path can name an individual SKILL.md or a directory that
        # directly contains / groups skill directories.
        if registered.name == "SKILL.md":
            if source == registered:
                return True
            continue
        try:
            source.relative_to(registered)
            return True
        except ValueError:
            continue
    return False


def _source_is_registered_plugin_command(
    source: Path,
    plugin_root: Path,
    registered_paths: Sequence[Path],
    include_default: bool,
) -> bool:
    if source.name == "SKILL.md" or source.suffix.lower() != ".md":
        return False

    if include_default:
        default_commands = (plugin_root / "commands").resolve(strict=False)
        try:
            source.relative_to(default_commands)
            return True
        except ValueError:
            pass

    for registered in registered_paths:
        if registered.suffix.lower() == ".md":
            if source == registered:
                return True
            continue
        try:
            source.relative_to(registered)
            return True
        except ValueError:
            continue
    return False


def _find_plugin_context(source: Path) -> Tuple[Optional[Path], Optional[str]]:
    """Return plugin identity only for a registered skill or legacy command."""

    if source.name != "SKILL.md" and source.suffix.lower() != ".md":
        return None, None
    for candidate in source.parents:
        manifest_path = candidate / ".claude-plugin" / "plugin.json"
        if not manifest_path.is_file():
            continue

        # The nearest manifest is a component boundary. An invalid manifest or
        # a non-member path must not inherit plugin identity from farther up.
        manifest = _strict_json_object(manifest_path)
        if manifest is None:
            return None, None
        raw_name = manifest.get("name")
        if not isinstance(raw_name, str):
            return None, None
        plugin_name = raw_name.strip()
        if not PLUGIN_NAME_RE.fullmatch(plugin_name):
            return None, None
        registered_skills = _registered_plugin_component_paths(
            candidate, manifest, "skills"
        )
        registered_commands = _registered_plugin_component_paths(
            candidate, manifest, "commands"
        )
        is_plugin_skill = _source_is_registered_plugin_skill(
            source,
            candidate,
            registered_skills,
            include_root_single_skill=(
                "skills" not in manifest and not (candidate / "skills").is_dir()
            ),
        )
        is_plugin_command = _source_is_registered_plugin_command(
            source,
            candidate,
            registered_commands,
            include_default="commands" not in manifest,
        )
        if is_plugin_skill or is_plugin_command:
            return candidate, plugin_name
        return None, None
    return None, None


def _read_source(source: Path) -> Tuple[str, List[str]]:
    warnings: List[str] = []
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise InspectionError("cannot read %s: %s" % (source, exc)) from exc
    if b"\x00" in raw:
        raise InspectionError("source contains NUL bytes and is not a text Markdown file: %s" % source)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("utf-8-sig", errors="replace")
        warnings.append("source is not valid UTF-8; undecodable bytes were replaced in the report")
    return text, warnings


def _role_for(relative: Path, source_relative: Path) -> str:
    if relative == source_relative:
        return "source"
    first = relative.parts[0].lower() if relative.parts else ""
    return {
        "scripts": "script",
        "references": "reference",
        "assets": "asset",
        "agents": "agent_config",
        "examples": "example",
        "templates": "template",
    }.get(first, "supporting")


def _inventory_files(root: Path, source: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    files: List[Dict[str, Any]] = []
    warnings: List[str] = []
    try:
        source_relative = source.relative_to(root)
    except ValueError:
        source_relative = Path(source.name)

    def on_error(exc: OSError) -> None:
        warnings.append("cannot inventory %s: %s" % (getattr(exc, "filename", root), exc))

    for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False, onerror=on_error):
        dirnames[:] = sorted(name for name in dirnames if name not in IGNORED_DIRECTORIES)
        for filename in sorted(filenames):
            path = Path(directory) / filename
            try:
                relative = path.relative_to(root)
                info = path.lstat()
            except OSError as exc:
                warnings.append("cannot stat %s: %s" % (path, exc))
                continue
            is_link = stat.S_ISLNK(info.st_mode)
            entry: Dict[str, Any] = {
                "path": relative.as_posix(),
                "role": _role_for(relative, source_relative),
                "kind": "symlink" if is_link else "file",
                "size_bytes": info.st_size,
                "extension": path.suffix.lower(),
                "executable": bool(info.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)),
                "referenced": False,
                "_absolute": str(path.resolve(strict=False)),
            }
            if is_link:
                try:
                    entry["link_target"] = os.readlink(path)
                except OSError as exc:
                    entry["link_target_error"] = str(exc)
            files.append(entry)
    files.sort(key=lambda item: item["path"])
    return files, sorted(set(warnings))


def _markdown_target(raw: str) -> str:
    target = html.unescape(raw.strip())
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")]
    # Markdown permits an optional quoted title after a whitespace-delimited URL.
    match = re.match(r"^(.*?)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))$", target)
    return (match.group(1) if match else target).strip()


def _trim_resource_token(value: str) -> str:
    return value.strip().rstrip(".,;:!?)]}>'\"")


def _extract_reference_candidates(
    frontmatter_raw: str,
    body: str,
    body_start_line: int,
) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []

    def scan(lines: Sequence[str], start_line: int, source_area: str) -> None:
        for offset, line in enumerate(lines):
            line_number = start_line + offset
            if source_area == "frontmatter" and line.lstrip().startswith("#"):
                continue
            occupied: List[Tuple[int, int]] = []
            for match in MARKDOWN_LINK_RE.finditer(line):
                target = _markdown_target(match.group("target"))
                candidates.append(
                    {
                        "raw": target,
                        "line": line_number,
                        "column": match.start("target") + 1,
                        "source": source_area,
                        "syntax": "markdown_link",
                    }
                )
                occupied.append(match.span("target"))
            # Prefer an explicit anchor such as ${CLAUDE_SKILL_DIR}/... over the
            # shorter supporting-directory token contained inside it.
            for match in EXPLICIT_PATH_RE.finditer(line):
                if any(
                    match.start("path") < end and match.end("path") > start
                    for start, end in occupied
                ):
                    continue
                token = _trim_resource_token(match.group("path"))
                if token:
                    candidates.append(
                        {
                            "raw": token,
                            "line": line_number,
                            "column": match.start("path") + 1,
                            "source": source_area,
                            "syntax": "explicit_path",
                        }
                    )
                    occupied.append(match.span("path"))
            for match in RESOURCE_TOKEN_RE.finditer(line):
                if any(
                    match.start("path") < end and match.end("path") > start
                    for start, end in occupied
                ):
                    continue
                token = _trim_resource_token(match.group("path"))
                if token:
                    candidates.append(
                        {
                            "raw": token,
                            "line": line_number,
                            "column": match.start("path") + 1,
                            "source": source_area,
                            "syntax": "resource_path",
                        }
                    )
                    occupied.append(match.span("path"))

    scan(frontmatter_raw.splitlines(), 2, "frontmatter")
    scan(body.splitlines(), body_start_line, "body")

    priority = {"markdown_link": 0, "explicit_path": 1, "resource_path": 2}
    candidates.sort(
        key=lambda item: (
            item["line"],
            item["column"],
            priority.get(item["syntax"], 9),
            item["raw"],
        )
    )
    deduplicated: List[Dict[str, Any]] = []
    seen: set = set()
    for item in candidates:
        key = (item["line"], item["raw"])
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(item)
    return deduplicated


def _within(path: Path, root: Path) -> bool:
    try:
        common = os.path.commonpath((str(path), str(root)))
    except ValueError:
        return False
    return common == str(root)


def _classify_reference(candidate: Dict[str, Any], root: Path) -> Dict[str, Any]:
    item = dict(candidate)
    raw = unquote(candidate["raw"].strip())
    item["normalized"] = raw.replace("\\", "/")
    item.update(
        {
            "kind": "local",
            "exists": None,
            "target_type": None,
            "outside_root": False,
            "is_absolute": False,
        }
    )

    if not raw:
        item["kind"] = "empty"
        return item
    if raw.startswith("#"):
        item["kind"] = "anchor"
        return item
    if raw.startswith("//"):
        item["kind"] = "remote"
        return item
    if not WINDOWS_ABSOLUTE_RE.match(raw):
        parsed = urlsplit(raw)
        if parsed.scheme:
            item["kind"] = "remote"
            return item

    path_text = raw
    if not WINDOWS_ABSOLUTE_RE.match(path_text):
        path_text = path_text.split("#", 1)[0].split("?", 1)[0]
    skill_dir_tokens = ("${CLAUDE_SKILL_DIR}", "$CLAUDE_SKILL_DIR")
    if path_text.startswith(skill_dir_tokens):
        for token in skill_dir_tokens:
            if path_text.startswith(token):
                path_text = "." + path_text[len(token) :]
                item["uses_skill_dir"] = True
                break

    if re.search(r"CLAUDE_(?:PROJECT_DIR|PLUGIN_ROOT|PLUGIN_DATA)", path_text):
        item["kind"] = "dynamic"
        item["dynamic_reason"] = "runtime root cannot be inferred safely from a standalone skill path"
        return item
    if re.search(r"\$\{|\$[A-Za-z_]", path_text):
        item["kind"] = "dynamic"
        item["dynamic_reason"] = "contains an unresolved variable"
        return item
    if GLOB_META_RE.search(path_text):
        item["kind"] = "glob"
        item["dynamic_reason"] = "glob patterns are not expanded by the inspector"
        return item
    if WINDOWS_ABSOLUTE_RE.match(path_text):
        item["kind"] = "local"
        item["is_absolute"] = True
        item["resolved_path"] = path_text
        item["platform"] = "windows"
        if os.name == "nt":
            path = Path(path_text)
        else:
            item["exists"] = None
            item["outside_root"] = True
            return item
    else:
        path = Path(path_text).expanduser()
        item["is_absolute"] = path.is_absolute() or path_text.startswith("~")
        if not path.is_absolute():
            path = root / path

    resolved = path.resolve(strict=False)
    root_resolved = root.resolve(strict=False)
    item["_absolute"] = str(resolved)
    item["resolved_path"] = str(resolved)
    item["outside_root"] = not _within(resolved, root_resolved)
    try:
        exists = path.exists()
        item["exists"] = exists
        if exists:
            item["target_type"] = "directory" if path.is_dir() else "file"
    except OSError as exc:
        item["exists"] = None
        item["resolution_error"] = str(exc)
    return item


def _extract_injections(body: str, body_start_line: int) -> List[Dict[str, Any]]:
    lines = body.splitlines()
    injections: List[Dict[str, Any]] = []
    in_fence = False
    fence_start = 0
    fence_commands: List[str] = []

    for offset, line in enumerate(lines):
        line_number = body_start_line + offset
        if not in_fence and FENCE_INJECTION_START_RE.match(line):
            in_fence = True
            fence_start = line_number
            fence_commands = []
            continue
        if in_fence:
            if FENCE_END_RE.match(line):
                injections.append(
                    {
                        "kind": "fenced",
                        "line": fence_start,
                        "end_line": line_number,
                        "command": "\n".join(fence_commands).strip(),
                    }
                )
                in_fence = False
                fence_commands = []
            else:
                fence_commands.append(line)
            continue
        for match in INLINE_INJECTION_RE.finditer(line):
            injections.append(
                {
                    "kind": "inline",
                    "line": line_number,
                    "column": match.start() + 1,
                    "command": match.group("command").strip(),
                }
            )
    if in_fence:
        injections.append(
            {
                "kind": "fenced_unclosed",
                "line": fence_start,
                "end_line": body_start_line + len(lines) - 1,
                "command": "\n".join(fence_commands).strip(),
            }
        )
    return injections


def _argument_names(frontmatter: Dict[str, Any]) -> List[str]:
    raw = frontmatter.get("arguments")
    if isinstance(raw, list):
        values = raw
    elif isinstance(raw, str):
        values = re.split(r"[\s,]+", raw.strip()) if raw.strip() else []
    else:
        values = []
    result: List[str] = []
    seen = set()
    for value in values:
        if isinstance(value, dict):
            candidate = value.get("name")
            name = candidate.strip() if isinstance(candidate, str) else ""
        else:
            name = str(value)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name) or name in seen:
            continue
        seen.add(name)
        result.append(name)
    return result


def _extract_placeholders(
    frontmatter: Dict[str, Any], body: str, body_start_line: int
) -> List[Dict[str, Any]]:
    names = _argument_names(frontmatter)
    named_pattern = "|".join(re.escape(name) for name in names)
    core = (
        r"\$ARGUMENTS(?:\[\d+\])?"
        r"|\$\{ARGUMENTS(?:\[\d+\])?\}"
        r"|\$\d+"
        + (r"|\$(?:%s)(?![A-Za-z0-9_-])" % named_pattern if named_pattern else "")
    )
    pattern = re.compile(r"(?<!\\)(?:%s)" % core)
    placeholders: List[Dict[str, Any]] = []
    for offset, line in enumerate(body.splitlines()):
        for match in pattern.finditer(line):
            value = match.group(0)
            if value.startswith("$ARGUMENTS") or value.startswith("${ARGUMENTS"):
                kind = "indexed_arguments" if "[" in value else "all_arguments"
            elif re.fullmatch(r"\$\d+", value):
                kind = "positional_shorthand"
            else:
                kind = "named_argument"
            placeholders.append(
                {
                    "value": value,
                    "kind": kind,
                    "line": body_start_line + offset,
                    "column": match.start() + 1,
                }
            )
    return placeholders


def _extract_substitutions(body: str, body_start_line: int) -> List[Dict[str, Any]]:
    pattern = re.compile(
        r"(?<!\\)(?P<value>\$\{CLAUDE_(?:SESSION_ID|EFFORT|SKILL_DIR|PROJECT_DIR|PLUGIN_ROOT|PLUGIN_DATA)\})"
    )
    substitutions: List[Dict[str, Any]] = []
    for offset, line in enumerate(body.splitlines()):
        for match in pattern.finditer(line):
            substitutions.append(
                {
                    "value": match.group("value"),
                    "line": body_start_line + offset,
                    "column": match.start() + 1,
                }
            )
    return substitutions


def _extract_orchestration(body: str, body_start_line: int) -> List[Dict[str, Any]]:
    signals: List[Dict[str, Any]] = []
    for offset, line in enumerate(body.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        for kind, pattern, guidance in ORCHESTRATION_PATTERNS:
            match = pattern.search(stripped)
            if match:
                signals.append(
                    {
                        "kind": kind,
                        "line": body_start_line + offset,
                        "match": match.group(0),
                        "evidence": stripped[:240],
                        "conversion_guidance": guidance,
                    }
                )
    signals.sort(key=lambda item: (item["line"], item["kind"], item["match"].lower()))
    return signals


def _headings(body: str, body_start_line: int) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for offset, line in enumerate(body.splitlines()):
        match = HEADING_RE.match(line)
        if match:
            result.append(
                {
                    "level": len(match.group("marks")),
                    "title": match.group("title"),
                    "line": body_start_line + offset,
                }
            )
    return result


def _risk(
    code: str,
    severity: str,
    category: str,
    message: str,
    line: Optional[int] = None,
    evidence: Optional[str] = None,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "code": code,
        "severity": severity,
        "category": category,
        "message": message,
    }
    if line is not None:
        result["line"] = line
    if evidence is not None:
        result["evidence"] = evidence
    return result


def _build_risks(
    kind: str,
    frontmatter: Dict[str, Any],
    key_lines: Dict[str, int],
    parse_warnings: Sequence[str],
    references: Sequence[Dict[str, Any]],
    injections: Sequence[Dict[str, Any]],
    placeholders: Sequence[Dict[str, Any]],
    substitutions: Sequence[Dict[str, Any]],
    orchestration: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    risks: List[Dict[str, Any]] = []

    frontmatter_rules = {
        "allowed-tools": (
            "warning",
            "permissions",
            "Skill allowed-tools pre-approval has no workflow-meta equivalent; workflow agents inherit the session allowlist, so re-check permissions and any per-agent tool choices.",
        ),
        "disallowed-tools": (
            "warning",
            "permissions",
            "A tool deny-list has no workflow-meta equivalent; preserve it through a companion agent's disallowedTools or Claude Code settings, then verify every agent phase.",
        ),
        "hooks": (
            "warning",
            "lifecycle",
            "Skill-scoped lifecycle hooks do not map directly to a saved workflow script; retain them outside the workflow or redesign them as explicit agent phases.",
        ),
        "context": (
            "warning",
            "execution_context",
            "Skill context semantics must become explicit agent() calls; a workflow has its own isolated runtime and does not inherit conversational state the same way.",
        ),
        "agent": (
            "warning",
            "agent_configuration",
            "A skill-level agent preset must be mapped to workflow agent options per phase and may not be available in every installation.",
        ),
        "model": (
            "warning",
            "agent_configuration",
            "A skill turn-wide model override is not identical to workflow routing; set or inherit the model for each relevant agent phase.",
        ),
        "effort": (
            "warning",
            "agent_configuration",
            "A skill turn-wide effort override must be translated to per-agent workflow effort or deliberately inherited from the session.",
        ),
        "paths": (
            "warning",
            "invocation",
            "Path-scoped automatic skill activation has no equivalent in an explicitly invoked saved workflow command.",
        ),
        "disable-model-invocation": (
            "info",
            "invocation",
            "Review invocation policy after conversion; saved workflows are commands and do not preserve skill auto-invocation controls verbatim.",
        ),
        "user-invocable": (
            "info",
            "invocation",
            "Workflow command visibility differs from skill user-invocable behavior and needs a manual policy decision.",
        ),
    }
    normalized_keys = {key.lower().replace("_", "-"): key for key in frontmatter}
    for normalized, (severity, category, message) in frontmatter_rules.items():
        if normalized in normalized_keys:
            actual = normalized_keys[normalized]
            risks.append(
                _risk(
                    "frontmatter.%s" % normalized.replace("-", "_"),
                    severity,
                    category,
                    message,
                    key_lines.get(actual),
                    actual,
                )
            )

    for warning in parse_warnings:
        risks.append(
            _risk(
                "frontmatter.parse_warning",
                "warning",
                "frontmatter",
                "Frontmatter could not be interpreted losslessly: %s." % warning.rstrip("."),
            )
        )

    if injections:
        lines = sorted({item["line"] for item in injections})
        risks.append(
            _risk(
                "dynamic_injection.shell",
                "warning",
                "dynamic_injection",
                "Shell dynamic injection runs before a skill is shown to Claude, but a workflow script has no direct shell access; move each command into an agent task and return structured output.",
                lines[0],
                "%d injection(s) at line(s) %s" % (len(injections), ", ".join(map(str, lines))),
            )
        )
    if "shell" in normalized_keys:
        actual = normalized_keys["shell"]
        risks.append(
            _risk(
                "frontmatter.shell",
                "warning",
                "dynamic_injection",
                "The skill shell selection does not configure the workflow runtime; workflow code cannot directly execute shell commands.",
                key_lines.get(actual),
                actual,
            )
        )

    if placeholders or "arguments" in normalized_keys:
        lines = sorted({item["line"] for item in placeholders})
        risks.append(
            _risk(
                "arguments.skill_placeholders",
                "warning",
                "arguments",
                "Skill placeholders are string substitutions, while a saved workflow receives structured input through the global args value; rewrite parsing, defaults, and validation explicitly.",
                lines[0] if lines else key_lines.get(normalized_keys.get("arguments", "")),
                "%d placeholder occurrence(s)" % len(placeholders),
            )
        )

    substitution_values = sorted({item["value"] for item in substitutions})
    non_path_substitutions = [
        value for value in substitution_values if value != "${CLAUDE_SKILL_DIR}"
    ]
    if non_path_substitutions:
        first = min(item["line"] for item in substitutions if item["value"] in non_path_substitutions)
        risks.append(
            _risk(
                "substitutions.runtime_values",
                "warning",
                "runtime_context",
                "Claude skill runtime substitutions are not automatically expanded inside a saved workflow; pass or derive equivalent values deliberately.",
                first,
                ", ".join(non_path_substitutions),
            )
        )

    local_references = [item for item in references if item["kind"] == "local"]
    if local_references:
        risks.append(
            _risk(
                "resources.relocation",
                "warning",
                "resource_paths",
                "Relative resources need an explicit relocation strategy: saved workflows live under .claude/workflows, and only agents—not the orchestration script—can read files.",
                min(item["line"] for item in local_references),
                "%d local reference(s)" % len(local_references),
            )
        )
    for item in references:
        if item["kind"] == "local" and item["exists"] is False:
            risks.append(
                _risk(
                    "resources.missing",
                    "error",
                    "resource_paths",
                    "Referenced local resource does not exist: %s." % item["raw"],
                    item["line"],
                    item.get("resolved_path"),
                )
            )
        if item["kind"] == "local" and item.get("outside_root"):
            risks.append(
                _risk(
                    "resources.outside_root",
                    "warning",
                    "resource_paths",
                    "Reference escapes the skill directory and may not travel with the converted workflow: %s." % item["raw"],
                    item["line"],
                    item.get("resolved_path"),
                )
            )
        if item["kind"] == "local" and item.get("is_absolute"):
            risks.append(
                _risk(
                    "resources.absolute_path",
                    "warning",
                    "resource_paths",
                    "Absolute resource path is machine-specific: %s." % item["raw"],
                    item["line"],
                    item.get("resolved_path"),
                )
            )
        if item["kind"] in {"dynamic", "glob"}:
            risks.append(
                _risk(
                    "resources.%s" % item["kind"],
                    "warning",
                    "resource_paths",
                    "Resource reference needs runtime resolution during conversion: %s." % item["raw"],
                    item["line"],
                    item.get("dynamic_reason"),
                )
            )

    if not orchestration:
        risks.append(
            _risk(
                "fit.no_orchestration_signal",
                "info",
                "workflow_fit",
                "No strong fan-out, iteration, delegation, verification, or aggregation signal was detected; a prompt skill may remain a better fit than a dynamic workflow.",
            )
        )
    if kind == "legacy_command":
        risks.append(
            _risk(
                "source.legacy_command",
                "info",
                "source_format",
                "Legacy command input has no supporting-directory contract; choose explicitly which adjacent files belong with the workflow.",
            )
        )

    severity_order = {"error": 0, "warning": 1, "info": 2}
    risks.sort(
        key=lambda item: (
            severity_order[item["severity"]],
            item["category"],
            item["code"],
            item.get("line", 0),
            item.get("evidence", ""),
        )
    )
    for index, item in enumerate(risks, 1):
        item["risk_id"] = "risk-%03d" % index
    return risks


def inspect(requested: str) -> Dict[str, Any]:
    source, root, kind = _resolve_input(requested)
    plugin_root, plugin_name = _find_plugin_context(source)
    text, read_warnings = _read_source(source)
    frontmatter_raw, body, present, body_start, line_range, split_warnings = _split_frontmatter(text)
    frontmatter, key_lines, parse_warnings = _parse_frontmatter(frontmatter_raw) if present else ({}, {}, [])
    all_parse_warnings = sorted(set(read_warnings + split_warnings + parse_warnings))

    candidates = _extract_reference_candidates(frontmatter_raw, body, body_start)
    references = [_classify_reference(candidate, root) for candidate in candidates]
    references.sort(key=lambda item: (item["line"], item["column"], item["raw"], item["syntax"]))
    for index, item in enumerate(references, 1):
        item["reference_id"] = "ref-%03d" % index

    inventory_files, inventory_warnings = _inventory_files(root, source)
    referenced_paths = {
        item["_absolute"]
        for item in references
        if item.get("_absolute") and item.get("exists") is True
    }
    for item in inventory_files:
        item["referenced"] = item["_absolute"] in referenced_paths
        item.pop("_absolute", None)

    injections = _extract_injections(body, body_start)
    placeholders = _extract_placeholders(frontmatter, body, body_start)
    substitutions = _extract_substitutions(body, body_start)
    orchestration = _extract_orchestration(body, body_start)
    risks = _build_risks(
        kind,
        frontmatter,
        key_lines,
        all_parse_warnings,
        references,
        injections,
        placeholders,
        substitutions,
        orchestration,
    )

    missing = [
        {
            "reference_id": item["reference_id"],
            "raw": item["raw"],
            "line": item["line"],
            "resolved_path": item.get("resolved_path"),
        }
        for item in references
        if item["kind"] == "local" and item["exists"] is False
    ]
    for item in references:
        item.pop("_absolute", None)

    roles = Counter(item["role"] for item in inventory_files)
    unreferenced_support = [
        item["path"]
        for item in inventory_files
        if item["role"] != "source" and not item["referenced"]
    ]
    severity_counts = Counter(item["severity"] for item in risks)
    orchestration_counts = Counter(item["kind"] for item in orchestration)
    if severity_counts["error"]:
        readiness = "manual_redesign_required"
    elif severity_counts["warning"]:
        readiness = "manual_review_required"
    elif orchestration:
        readiness = "straightforward_candidate"
    else:
        readiness = "weak_workflow_fit"

    source_stat = source.stat()
    declared_name = frontmatter.get("name")
    derived_name = root.name if kind == "skill" else source.stem
    invocation_name = derived_name
    if (
        kind == "skill"
        and plugin_root is not None
        and isinstance(declared_name, str)
        and declared_name.strip()
    ):
        invocation_name = declared_name.strip()
    result: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "input": {
            "path": str(source),
            "root": str(root),
            "kind": kind,
            "size_bytes": source_stat.st_size,
            "declared_name": declared_name if isinstance(declared_name, str) else None,
            "derived_name": derived_name,
            "invocation_name": invocation_name,
            "plugin_root": str(plugin_root) if plugin_root is not None else None,
            "plugin_name": plugin_name,
        },
        "frontmatter": frontmatter,
        "frontmatter_info": {
            "present": present,
            "line_range": list(line_range) if line_range else None,
            "key_lines": dict(sorted(key_lines.items())),
            "parse_warnings": all_parse_warnings,
        },
        "body": {
            "start_line": body_start,
            "line_count": len(body.splitlines()),
            "character_count": len(body),
            "headings": _headings(body, body_start),
        },
        "inventory": {
            "root": str(root),
            "file_count": len(inventory_files),
            "supporting_file_count": sum(1 for item in inventory_files if item["role"] != "source"),
            "counts_by_role": dict(sorted(roles.items())),
            "unreferenced_supporting_files": unreferenced_support,
            "warnings": inventory_warnings,
            "files": inventory_files,
        },
        "references": references,
        "missing_references": missing,
        "signals": {
            "orchestration": orchestration,
            "orchestration_counts": dict(sorted(orchestration_counts.items())),
            "argument_placeholders": placeholders,
            "declared_arguments": _argument_names(frontmatter),
            "runtime_substitutions": substitutions,
            "dynamic_injections": injections,
        },
        "risks": risks,
        "summary": {
            "conversion_readiness": readiness,
            "error_count": severity_counts["error"],
            "warning_count": severity_counts["warning"],
            "info_count": severity_counts["info"],
            "missing_reference_count": len(missing),
            "orchestration_signal_count": len(orchestration),
            "argument_placeholder_count": len(placeholders),
            "dynamic_injection_count": len(injections),
        },
    }
    return result


def _inline_code(value: Any) -> str:
    text = str(value).replace("`", "\\`")
    return "`%s`" % text


def render_markdown(report: Dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# Skill inspection: %s" % Path(report["input"]["path"]).name,
        "",
        "- Source: %s" % _inline_code(report["input"]["path"]),
        "- Kind: %s" % _inline_code(report["input"]["kind"]),
        "- Conversion readiness: %s" % _inline_code(summary["conversion_readiness"]),
        "- Risks: %d error(s), %d warning(s), %d info item(s)"
        % (summary["error_count"], summary["warning_count"], summary["info_count"]),
        "- References: %d total, %d missing"
        % (len(report["references"]), summary["missing_reference_count"]),
        "- Orchestration signals: %d" % summary["orchestration_signal_count"],
        "",
        "## Frontmatter",
        "",
        "```json",
        json.dumps(report["frontmatter"], ensure_ascii=False, indent=2, sort_keys=True),
        "```",
    ]
    plugin_name = report["input"].get("plugin_name")
    if plugin_name:
        lines[4:4] = [
            "- Plugin namespace: %s" % _inline_code(plugin_name),
            "- Plugin root: %s" % _inline_code(report["input"]["plugin_root"]),
            "- Namespaced invocation: %s"
            % _inline_code(
                "/%s:%s" % (plugin_name, report["input"]["invocation_name"])
            ),
        ]

    if report["risks"]:
        lines.extend(["", "## Portability and lossiness risks", ""])
        for risk in report["risks"]:
            location = " (line %s)" % risk["line"] if "line" in risk else ""
            lines.append(
                "- **%s** %s%s — %s"
                % (risk["severity"].upper(), _inline_code(risk["code"]), location, risk["message"])
            )

    signals = report["signals"]["orchestration"]
    if signals:
        lines.extend(["", "## Orchestration signals", ""])
        for signal in signals:
            lines.append(
                "- %s (line %d): %s"
                % (_inline_code(signal["kind"]), signal["line"], signal["evidence"])
            )

    if report["signals"]["argument_placeholders"]:
        lines.extend(["", "## Argument placeholders", ""])
        for placeholder in report["signals"]["argument_placeholders"]:
            lines.append(
                "- %s — %s at line %d, column %d"
                % (
                    _inline_code(placeholder["value"]),
                    placeholder["kind"],
                    placeholder["line"],
                    placeholder["column"],
                )
            )

    if report["references"]:
        lines.extend(["", "## References", ""])
        for reference in report["references"]:
            if reference["exists"] is True:
                status = "exists"
            elif reference["exists"] is False:
                status = "missing"
            else:
                status = reference["kind"]
            lines.append(
                "- %s — %s, line %d, %s"
                % (
                    _inline_code(reference["raw"]),
                    reference["syntax"],
                    reference["line"],
                    status,
                )
            )

    lines.extend(["", "## File inventory", ""])
    for item in report["inventory"]["files"]:
        marker = "referenced" if item["referenced"] else "not referenced"
        lines.append(
            "- %s — %s, %d bytes, %s"
            % (_inline_code(item["path"]), item["role"], item["size_bytes"], marker)
        )
    if not report["inventory"]["files"]:
        lines.append("- No files found.")
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inspect_skill.py",
        description=(
            "Read-only inspection of a Claude Code skill directory, SKILL.md, or legacy "
            "command .md before conversion to a dynamic workflow."
        ),
        epilog=(
            "Examples:\n"
            "  python3 scripts/inspect_skill.py path/to/my-skill\n"
            "  python3 scripts/inspect_skill.py .claude/commands/review.md --format markdown\n"
            "  python3 scripts/inspect_skill.py SKILL.md --compact --strict\n\n"
            "The command never executes dynamic injections and never writes to the inspected source."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="skill directory, SKILL.md, or legacy command .md (default: current directory)",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="report format written to stdout (default: json)",
    )
    json_style = parser.add_mutually_exclusive_group()
    json_style.add_argument(
        "--pretty",
        action="store_true",
        help="emit indented JSON (the default; accepted for explicit script usage)",
    )
    json_style.add_argument(
        "--compact",
        action="store_true",
        help="emit compact single-line JSON (ignored for markdown)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit with status 1 when the report contains an error-level risk",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="%%(prog)s schema %d" % SCHEMA_VERSION,
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = inspect(args.path)
    except InspectionError as exc:
        print("inspect_skill.py: error: %s" % exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print("inspect_skill.py: error: %s" % exc, file=sys.stderr)
        return 2

    if args.format == "markdown":
        sys.stdout.write(render_markdown(report))
    elif args.compact:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    else:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    if args.strict and report["summary"]["error_count"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
