#!/usr/bin/env python3
"""Validate a Claude Code dynamic-workflow JavaScript file.

The validator intentionally uses only the Python standard library.  It does
not try to be a complete JavaScript parser: it statically parses the one part
Claude Code requires to be literal (``export const meta = {...}``) and asks
Node.js to syntax-check the executable body when Node is installed.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


MAX_WORKFLOW_BYTES = 524_288
_IDENTIFIER_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_RESERVED_META_KEYS = {"__proto__", "constructor", "prototype"}


@dataclass(frozen=True)
class Diagnostic:
    severity: str
    code: str
    message: str
    line: int | None = None
    column: int | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
        }
        if self.line is not None:
            result["line"] = self.line
        if self.column is not None:
            result["column"] = self.column
        return result


class LiteralSyntaxError(ValueError):
    def __init__(self, message: str, position: int) -> None:
        super().__init__(message)
        self.position = position


class LiteralParser:
    """Small, deliberately conservative parser for JavaScript literals."""

    def __init__(self, source: str, position: int = 0) -> None:
        self.source = source
        self.position = position
        self.length = len(source)

    def fail(self, message: str, position: int | None = None) -> None:
        raise LiteralSyntaxError(message, self.position if position is None else position)

    def skip_trivia(self) -> bool:
        """Skip whitespace/comments and report whether a line break occurred."""
        saw_newline = False
        while self.position < self.length:
            char = self.source[self.position]
            if char.isspace() or char == "\ufeff":
                saw_newline = saw_newline or char in "\r\n\u2028\u2029"
                self.position += 1
                continue
            if self.source.startswith("//", self.position):
                self.position += 2
                while self.position < self.length and self.source[self.position] not in "\r\n\u2028\u2029":
                    self.position += 1
                if self.position < self.length:
                    saw_newline = True
                continue
            if self.source.startswith("/*", self.position):
                start = self.position
                end = self.source.find("*/", self.position + 2)
                if end < 0:
                    self.fail("unterminated block comment", start)
                comment = self.source[self.position : end + 2]
                saw_newline = saw_newline or any(c in comment for c in "\r\n\u2028\u2029")
                self.position = end + 2
                continue
            break
        return saw_newline

    def consume_word(self, expected: str) -> None:
        self.skip_trivia()
        match = _IDENTIFIER_RE.match(self.source, self.position)
        if not match or match.group(0) != expected:
            self.fail(f"expected {expected!r}")
        self.position = match.end()

    def consume_char(self, expected: str) -> None:
        self.skip_trivia()
        if self.position >= self.length or self.source[self.position] != expected:
            self.fail(f"expected {expected!r}")
        self.position += 1

    def parse_value(self) -> Any:
        self.skip_trivia()
        if self.position >= self.length:
            self.fail("expected a literal value")
        char = self.source[self.position]
        if char == "{":
            return self.parse_object()
        if char == "[":
            return self.parse_array()
        if char in "'\"`":
            return self.parse_string()
        if char == "-":
            minus_at = self.position
            self.position += 1
            self.skip_trivia()
            value = self.parse_number()
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                self.fail("only a negative number may follow '-'", minus_at)
            return -value
        if char.isdigit() or char == ".":
            return self.parse_number()
        match = _IDENTIFIER_RE.match(self.source, self.position)
        if match:
            word = match.group(0)
            self.position = match.end()
            if word == "true":
                return True
            if word == "false":
                return False
            if word == "null":
                return None
            self.fail(f"non-literal value {word!r} is not allowed", match.start())
        if self.source.startswith("...", self.position):
            self.fail("spread syntax is not allowed in meta")
        self.fail(f"unsupported literal syntax beginning with {char!r}")

    def parse_object(self) -> dict[str, Any]:
        self.consume_char("{")
        result: dict[str, Any] = {}
        self.skip_trivia()
        if self.position < self.length and self.source[self.position] == "}":
            self.position += 1
            return result

        while True:
            self.skip_trivia()
            key_at = self.position
            if self.source.startswith("...", self.position):
                self.fail("spread properties are not allowed in meta")
            if self.position < self.length and self.source[self.position] == "[":
                self.fail("computed property keys are not allowed in meta")
            if self.position < self.length and self.source[self.position] == "*":
                self.fail("methods and accessors are not allowed in meta")

            key = self.parse_key()
            if key in _RESERVED_META_KEYS:
                self.fail(f"reserved property key {key!r} is not allowed in meta", key_at)

            self.skip_trivia()
            if self.position >= self.length or self.source[self.position] != ":":
                if self.position < self.length and self.source[self.position] == "(":
                    self.fail("methods and accessors are not allowed in meta", key_at)
                self.fail("meta properties must use 'key: literal' (no shorthand, methods, or accessors)", key_at)
            self.position += 1
            result[key] = self.parse_value()

            self.skip_trivia()
            if self.position >= self.length:
                self.fail("unterminated object literal", key_at)
            char = self.source[self.position]
            if char == "}":
                self.position += 1
                return result
            if char != ",":
                self.fail("expected ',' or '}' after object property")
            self.position += 1
            self.skip_trivia()
            if self.position < self.length and self.source[self.position] == "}":
                self.position += 1
                return result

    def parse_key(self) -> str:
        if self.position >= self.length:
            self.fail("expected an object property key")
        char = self.source[self.position]
        if char in "'\"":
            value = self.parse_string()
            return value
        if char == "`":
            self.fail("template literals are not supported as property keys")
        match = _IDENTIFIER_RE.match(self.source, self.position)
        if match:
            self.position = match.end()
            return match.group(0)
        if char.isdigit() or char == ".":
            number = self.parse_number()
            if isinstance(number, float) and number.is_integer():
                return str(int(number))
            return str(number)
        self.fail("property keys must be quoted strings, identifiers, or numbers")

    def parse_array(self) -> list[Any]:
        self.consume_char("[")
        result: list[Any] = []
        self.skip_trivia()
        if self.position < self.length and self.source[self.position] == "]":
            self.position += 1
            return result
        while True:
            self.skip_trivia()
            if self.position < self.length and self.source[self.position] == ",":
                self.fail("sparse arrays are not allowed in meta")
            if self.source.startswith("...", self.position):
                self.fail("spread elements are not allowed in meta")
            result.append(self.parse_value())
            self.skip_trivia()
            if self.position >= self.length:
                self.fail("unterminated array literal")
            char = self.source[self.position]
            if char == "]":
                self.position += 1
                return result
            if char != ",":
                self.fail("expected ',' or ']' after array element")
            self.position += 1
            self.skip_trivia()
            if self.position < self.length and self.source[self.position] == "]":
                self.position += 1
                return result

    def parse_string(self) -> str:
        start = self.position
        delimiter = self.source[self.position]
        is_template = delimiter == "`"
        self.position += 1
        pieces: list[str] = []

        while self.position < self.length:
            char = self.source[self.position]
            if char == delimiter:
                self.position += 1
                return "".join(pieces)
            if is_template and self.source.startswith("${", self.position):
                self.fail("template interpolation is not allowed in meta", self.position)
            if char == "\\":
                pieces.append(self.parse_escape(is_template))
                continue
            if not is_template and char in "\r\n\u2028\u2029":
                self.fail("unescaped line break in string literal")
            pieces.append(char)
            self.position += 1
        self.fail("unterminated template literal" if is_template else "unterminated string literal", start)

    def parse_escape(self, is_template: bool) -> str:
        slash_at = self.position
        self.position += 1
        if self.position >= self.length:
            self.fail("unterminated escape sequence", slash_at)
        char = self.source[self.position]
        self.position += 1
        simple = {
            "b": "\b",
            "f": "\f",
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "v": "\v",
            "0": "\0",
            "\\": "\\",
            "'": "'",
            '"': '"',
            "`": "`",
            "$": "$",
        }
        if char in simple:
            if char == "0" and self.position < self.length and self.source[self.position].isdigit():
                self.fail("legacy octal escapes are not allowed", slash_at)
            return simple[char]
        if char in "\r\n\u2028\u2029":
            if char == "\r" and self.position < self.length and self.source[self.position] == "\n":
                self.position += 1
            return ""
        if char == "x":
            return chr(self.parse_hex_digits(2, slash_at))
        if char == "u":
            if self.position < self.length and self.source[self.position] == "{":
                self.position += 1
                end = self.source.find("}", self.position)
                if end < 0:
                    self.fail("unterminated Unicode code-point escape", slash_at)
                digits = self.source[self.position : end]
                if not digits or not re.fullmatch(r"[0-9A-Fa-f]+", digits):
                    self.fail("invalid Unicode code-point escape", slash_at)
                value = int(digits, 16)
                if value > 0x10FFFF:
                    self.fail("Unicode code point is out of range", slash_at)
                self.position = end + 1
                return chr(value)
            return chr(self.parse_hex_digits(4, slash_at))
        if char.isdigit():
            self.fail("legacy octal escapes are not allowed", slash_at)
        # JavaScript treats an escaped non-special character as that character.
        # Keeping that behavior allows common escaped slashes without evaluation.
        return char

    def parse_hex_digits(self, count: int, escape_at: int) -> int:
        end = self.position + count
        digits = self.source[self.position : end]
        if len(digits) != count or not re.fullmatch(r"[0-9A-Fa-f]+", digits):
            self.fail("invalid hexadecimal escape", escape_at)
        self.position = end
        return int(digits, 16)

    def parse_number(self) -> int | float:
        start = self.position
        tail = self.source[start:]
        patterns: tuple[tuple[re.Pattern[str], int], ...] = (
            (re.compile(r"0[xX][0-9A-Fa-f](?:_?[0-9A-Fa-f])*"), 16),
            (re.compile(r"0[bB][01](?:_?[01])*"), 2),
            (re.compile(r"0[oO][0-7](?:_?[0-7])*"), 8),
        )
        for pattern, base in patterns:
            match = pattern.match(tail)
            if match:
                token = match.group(0)
                self.position += len(token)
                self.reject_number_suffix(start)
                return int(token.replace("_", ""), base)

        decimal = re.match(
            r"(?:(?:[0-9](?:_?[0-9])*)(?:\.(?:[0-9](?:_?[0-9])*)?)?|\.(?:[0-9](?:_?[0-9])*))(?:[eE][+-]?[0-9](?:_?[0-9])*)?",
            tail,
        )
        if not decimal:
            self.fail("invalid numeric literal", start)
        token = decimal.group(0)
        self.position += len(token)
        self.reject_number_suffix(start)
        normalized = token.replace("_", "")
        if re.match(r"^0[0-9]", normalized):
            self.fail("legacy leading-zero numbers are not allowed in meta", start)
        try:
            value: int | float = float(normalized) if any(c in normalized for c in ".eE") else int(normalized, 10)
        except ValueError:
            self.fail("invalid numeric literal", start)
        if isinstance(value, float) and not math.isfinite(value):
            self.fail("non-finite numbers are not allowed in meta", start)
        return value

    def reject_number_suffix(self, start: int) -> None:
        if self.position >= self.length:
            return
        char = self.source[self.position]
        if char == "n":
            self.fail("BigInt literals are not supported in meta", start)
        if char.isalnum() or char in "_$.":
            self.fail("invalid numeric literal", start)


def _line_column(source: str, position: int) -> tuple[int, int]:
    line = source.count("\n", 0, position) + 1
    last_newline = source.rfind("\n", 0, position)
    column = position + 1 if last_newline < 0 else position - last_newline
    return line, column


def _diag_from_literal_error(source: str, error: LiteralSyntaxError) -> Diagnostic:
    line, column = _line_column(source, error.position)
    return Diagnostic("error", "meta-syntax", str(error), line, column)


def parse_meta(source: str) -> tuple[dict[str, Any] | None, str | None, list[Diagnostic]]:
    parser = LiteralParser(source)
    try:
        parser.skip_trivia()
        first_token = parser.position
        parser.consume_word("export")
        parser.consume_word("const")
        parser.consume_word("meta")
        parser.consume_char("=")
        parser.skip_trivia()
        if parser.position >= parser.length or parser.source[parser.position] != "{":
            parser.fail("meta must be a pure object literal")
        meta = parser.parse_object()
        object_end = parser.position

        # A semicolon or an automatic-semicolon-insertion line break must end
        # the declaration.  Otherwise text such as ``{} + expression`` could
        # be mistaken for a valid literal declaration.
        saw_newline = parser.skip_trivia()
        if parser.position < parser.length and parser.source[parser.position] == ";":
            parser.position += 1
            body_start = parser.position
        elif parser.position >= parser.length:
            body_start = parser.position
        elif saw_newline:
            continuation = parser.source[parser.position]
            word = _IDENTIFIER_RE.match(parser.source, parser.position)
            if continuation in "([.`+-*/%<>=!&|^?," or (word and word.group(0) in {"in", "instanceof"}):
                parser.fail("meta must be a standalone pure-literal declaration", parser.position)
            body_start = object_end
        else:
            parser.fail("meta declaration must end with ';' or a line break")

        raw_body = source[body_start:]
        body = raw_body.lstrip()
        absolute_body_start = body_start + (len(raw_body) - len(body))
        # Preserve original file line numbers while still removing indentation
        # before wrapping the body for Node.js.
        body = "\n" * source.count("\n", 0, absolute_body_start) + body
        return meta, body, []
    except LiteralSyntaxError as error:
        # Prefix failures all mean the required declaration was not the first
        # AST-like statement, which is more actionable than "expected export".
        diagnostic = _diag_from_literal_error(source, error)
        if error.position <= locals().get("first_token", 0) + 6 and "expected 'export'" in str(error):
            line, column = _line_column(source, locals().get("first_token", 0))
            diagnostic = Diagnostic(
                "error",
                "meta-first",
                "the first statement must be 'export const meta = { ... }'",
                line,
                column,
            )
        return None, None, [diagnostic]


def validate_meta(meta: dict[str, Any], source: str) -> list[Diagnostic]:
    errors: list[Diagnostic] = []
    name = meta.get("name")
    description = meta.get("description")
    if not isinstance(name, str) or not name.strip():
        errors.append(Diagnostic("error", "meta-name", "meta.name must be a non-empty string"))
    if not isinstance(description, str) or not description.strip():
        errors.append(Diagnostic("error", "meta-description", "meta.description must be a non-empty string"))

    if "phases" not in meta:
        return errors
    phases = meta["phases"]
    if not isinstance(phases, list):
        errors.append(Diagnostic("error", "meta-phases", "meta.phases must be an array when present"))
        return errors

    titles: set[str] = set()
    for index, phase in enumerate(phases):
        prefix = f"meta.phases[{index}]"
        if not isinstance(phase, dict):
            errors.append(Diagnostic("error", "meta-phase", f"{prefix} must be an object"))
            continue
        title = phase.get("title")
        if not isinstance(title, str) or not title.strip():
            errors.append(Diagnostic("error", "meta-phase-title", f"{prefix}.title must be a non-empty string"))
        elif title in titles:
            errors.append(Diagnostic("error", "meta-phase-title", f"{prefix}.title duplicates {title!r}"))
        else:
            titles.add(title)
        for field in ("detail", "model"):
            if field in phase and (not isinstance(phase[field], str) or not phase[field].strip()):
                errors.append(
                    Diagnostic("error", f"meta-phase-{field}", f"{prefix}.{field} must be a non-empty string when present")
                )
    return errors


def _blank_range(mask: list[str], source: str, start: int, end: int) -> None:
    for index in range(start, min(end, len(mask))):
        if source[index] not in "\r\n\u2028\u2029":
            mask[index] = " "


def code_mask(source: str) -> str:
    """Return source with comments and literal text blanked, preserving offsets.

    Code inside ``${...}`` remains visible because it executes.  The scanner is
    intentionally lexical; Node performs the authoritative syntax check.
    """
    mask = list(source)
    length = len(source)

    def scan_string(position: int, delimiter: str) -> int:
        start = position
        position += 1
        while position < length:
            char = source[position]
            if char == "\\":
                position += 2
                continue
            position += 1
            if char == delimiter:
                break
            if delimiter != "`" and char in "\r\n\u2028\u2029":
                break
        _blank_range(mask, source, start, position)
        return position

    def scan_template(position: int) -> int:
        opening = position
        _blank_range(mask, source, opening, opening + 1)
        position += 1
        quasi_start = position
        while position < length:
            if source[position] == "\\":
                position += 2
                continue
            if source[position] == "`":
                _blank_range(mask, source, quasi_start, position + 1)
                return position + 1
            if source.startswith("${", position):
                _blank_range(mask, source, quasi_start, position + 2)
                position = scan_code(position + 2, stop_at_brace=True)
                quasi_start = position
                continue
            position += 1
        _blank_range(mask, source, quasi_start, position)
        return position

    def scan_regex(position: int) -> int:
        start = position
        position += 1
        in_class = False
        while position < length:
            char = source[position]
            if char == "\\":
                position += 2
                continue
            if char in "\r\n\u2028\u2029":
                break
            if char == "[":
                in_class = True
            elif char == "]":
                in_class = False
            elif char == "/" and not in_class:
                position += 1
                while position < length and (source[position].isalpha() or source[position].isdigit()):
                    position += 1
                break
            position += 1
        _blank_range(mask, source, start, position)
        return position

    def scan_code(position: int, stop_at_brace: bool = False) -> int:
        brace_depth = 0
        previous_significant = ""
        while position < length:
            char = source[position]
            if source.startswith("//", position):
                start = position
                newline = re.search(r"[\r\n\u2028\u2029]", source[position + 2 :])
                position = length if newline is None else position + 2 + newline.start()
                _blank_range(mask, source, start, position)
                continue
            if source.startswith("/*", position):
                start = position
                end = source.find("*/", position + 2)
                position = length if end < 0 else end + 2
                _blank_range(mask, source, start, position)
                continue
            if char in "'\"":
                position = scan_string(position, char)
                previous_significant = "literal"
                continue
            if char == "`":
                position = scan_template(position)
                previous_significant = "literal"
                continue
            if char == "{":
                brace_depth += 1
            elif char == "}":
                if stop_at_brace and brace_depth == 0:
                    _blank_range(mask, source, position, position + 1)
                    return position + 1
                brace_depth = max(0, brace_depth - 1)
            elif char == "/" and not source.startswith(("//", "/*"), position):
                # Division and regex literals share a token.  This covers the
                # common expression-leading positions without pretending to be
                # a complete JavaScript lexer.
                if previous_significant in {"", "(", "[", "{", "=", ":", ",", ";", "!", "?", "=>", "return", "case"}:
                    position = scan_regex(position)
                    previous_significant = "literal"
                    continue

            if not char.isspace():
                match = _IDENTIFIER_RE.match(source, position)
                if match:
                    previous_significant = match.group(0)
                    position = match.end()
                    continue
                if source.startswith("=>", position):
                    previous_significant = "=>"
                    position += 2
                    continue
                previous_significant = char
            position += 1
        return position

    scan_code(0)
    return "".join(mask)


def _first_nonempty_line(text: str) -> str:
    syntax_error = re.search(r"(?:SyntaxError|TypeError):[^\r\n]+", text)
    if syntax_error:
        return syntax_error.group(0).strip()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return "Node.js rejected the wrapped workflow body"


def syntax_check_with_node(body: str) -> tuple[bool, Diagnostic | None]:
    node = shutil.which("node")
    if node is None:
        return False, Diagnostic(
            "warning",
            "node-check",
            "Node.js was not found; the workflow body could not be syntax-checked",
        )
    wrapped = "async function __validateClaudeWorkflow__() {\n" + body + "\n}\n"
    try:
        completed = subprocess.run(
            [node, "--check", "-"],
            input=wrapped,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, Diagnostic("warning", "node-check", f"could not run Node.js syntax check: {error}")
    if completed.returncode == 0:
        return True, None

    message = _first_nonempty_line(completed.stderr)
    node_line = re.search(r"\[stdin\]:(\d+)", completed.stderr)
    line = max(1, int(node_line.group(1)) - 1) if node_line else None
    return True, Diagnostic("error", "javascript-syntax", message, line)


def _diagnostic_at(source: str, severity: str, code: str, message: str, position: int) -> Diagnostic:
    line, column = _line_column(source, position)
    return Diagnostic(severity, code, message, line, column)


def _previous_nonspace(source: str, position: int) -> str:
    position -= 1
    while position >= 0 and source[position].isspace():
        position -= 1
    return source[position] if position >= 0 else ""


def _iter_direct_call_matches(mask: str, name: str) -> Iterable[re.Match[str]]:
    pattern = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(")
    for match in pattern.finditer(mask):
        if _previous_nonspace(mask, match.start()) != ".":
            yield match


def _find_calls(mask: str, names: Iterable[str]) -> list[tuple[str, int]]:
    calls: list[tuple[str, int]] = []
    for name in names:
        calls.extend((name, match.start()) for match in _iter_direct_call_matches(mask, name))
    return sorted(calls, key=lambda call: call[1])


def _skip_masked_space(mask: str, position: int) -> int:
    while position < len(mask) and mask[position].isspace():
        position += 1
    return position


def security_diagnostics(body: str, mask: str) -> list[Diagnostic]:
    errors: list[Diagnostic] = []

    with_match = next(iter(_iter_direct_call_matches(mask, "with")), None)
    if with_match:
        errors.append(
            _diagnostic_at(
                body,
                "error",
                "runtime-syntax",
                "with (...) is unavailable in the strict workflow runtime",
                with_match.start(),
            )
        )

    await_using_match = re.search(
        r"(?<![\w$.])await\s+using\s+[A-Za-z_$][\w$]*\s*=",
        mask,
    )
    if await_using_match:
        errors.append(
            _diagnostic_at(
                body,
                "error",
                "runtime-syntax",
                "'await using' declarations are not supported in workflow scripts",
                await_using_match.start(),
            )
        )

    reserved_match = re.search(r"(?<![A-Za-z0-9_$])__wRg\$[A-Za-z0-9_$]*", mask)
    if reserved_match:
        errors.append(
            _diagnostic_at(
                body,
                "error",
                "reserved-identifier",
                "identifiers beginning with '__wRg$' are reserved by the workflow runtime",
                reserved_match.start(),
            )
        )

    import_match = re.search(r"(?<![\w$.])import\b", mask)
    if import_match:
        errors.append(
            _diagnostic_at(body, "error", "module-loading", "import and import() are unavailable in workflow scripts", import_match.start())
        )

    require_match = re.search(r"(?<![\w$.])require\s*\(", mask)
    if require_match:
        errors.append(
            _diagnostic_at(body, "error", "module-loading", "require() is unavailable in workflow scripts", require_match.start())
        )

    fetch_match = next(iter(_iter_direct_call_matches(mask, "fetch")), None)
    if fetch_match:
        errors.append(
            _diagnostic_at(
                body,
                "error",
                "host-api",
                "direct fetch() is unavailable; delegate web access to agent()",
                fetch_match.start(),
            )
        )

    node_patterns: tuple[tuple[str, str], ...] = (
        (r"(?<![\w$.])process\s*[.[]", "process"),
        (r"(?<![\w$.])Buffer\s*[.([]", "Buffer"),
        (r"(?<![\w$.])globalThis\s*[.[]", "globalThis"),
        (r"(?<![\w$.])global\s*[.[]", "global"),
        (r"(?<![\w$])__(?:dirname|filename)\b", "__dirname/__filename"),
        (r"(?<![\w$.])module\s*\.\s*exports\b", "module.exports"),
        (r"(?<![\w$.])exports\s*[.[]", "exports"),
        (r"(?<![\w$.])(?:node:)?fs\s*\.", "filesystem API"),
        (r"(?<![\w$.])(?:child_process|childProcess)\s*[.[]", "child_process"),
        (r"(?<![\w$.])(?:Bun|Deno)\s*\.", "host filesystem/shell API"),
    )
    for pattern, label in node_patterns:
        match = re.search(pattern, mask)
        if match:
            errors.append(
                _diagnostic_at(
                    body,
                    "error",
                    "host-api",
                    f"direct {label} access is unavailable; delegate filesystem and shell work to agent()",
                    match.start(),
                )
            )

    deterministic_patterns: tuple[tuple[str, str], ...] = (
        (r"(?<![\w$.])Date\s*\.\s*now\s*\(", "Date.now()"),
        (r"(?<![\w$.])Math\s*\.\s*random\s*\(", "Math.random()"),
    )
    for pattern, label in deterministic_patterns:
        match = re.search(pattern, mask)
        if match:
            errors.append(
                _diagnostic_at(
                    body,
                    "error",
                    "nondeterminism",
                    f"{label} is nondeterministic and cannot be resumed safely",
                    match.start(),
                )
            )

    for match in re.finditer(r"(?<![\w$.])new\s+Date\b", mask):
        position = _skip_masked_space(mask, match.end())
        argless = position >= len(mask) or mask[position] != "("
        if not argless:
            first_argument = _skip_masked_space(mask, position + 1)
            argless = first_argument < len(mask) and mask[first_argument] == ")"
        if argless:
            errors.append(
                _diagnostic_at(
                    body,
                    "error",
                    "nondeterminism",
                    "argless new Date() is nondeterministic; pass an explicit value",
                    match.start(),
                )
            )
            break
    return errors


def _parse_static_string(source: str, position: int) -> tuple[str, int] | None:
    parser = LiteralParser(source, position)
    try:
        parser.skip_trivia()
        if parser.position >= parser.length or parser.source[parser.position] not in "'\"`":
            return None
        value = parser.parse_string()
        return value, parser.position
    except LiteralSyntaxError:
        return None


def _phase_references(body: str, mask: str) -> set[str]:
    references: set[str] = set()
    for match in re.finditer(r"(?<![\w$.])phase\s*\(", mask):
        parsed = _parse_static_string(body, match.end())
        if parsed is not None:
            references.add(parsed[0])
    for match in re.finditer(r"\bphase\s*:", mask):
        parsed = _parse_static_string(body, match.end())
        if parsed is not None:
            references.add(parsed[0])
    return references


def _find_matching(mask: str, opening: int, left: str = "(", right: str = ")") -> int | None:
    depth = 0
    for position in range(opening, len(mask)):
        char = mask[position]
        if char == left:
            depth += 1
        elif char == right:
            depth -= 1
            if depth == 0:
                return position
    return None


def _strip_outer_parentheses(expression: str) -> str:
    expression = expression.strip()
    while expression.startswith("("):
        closing = _find_matching(expression, 0)
        if closing != len(expression) - 1:
            break
        expression = expression[1:-1].strip()
    return expression


def _split_top_level(expression: str) -> list[str]:
    parts: list[str] = []
    start = 0
    stack: list[str] = []
    matching = {")": "(", "]": "[", "}": "{"}
    for position, char in enumerate(expression):
        if char in "([{":
            stack.append(char)
        elif char in ")]}":
            if stack and stack[-1] == matching[char]:
                stack.pop()
        elif char == "," and not stack:
            parts.append(expression[start:position])
            start = position + 1
    parts.append(expression[start:])
    return parts


def _top_level_arrow(expression: str) -> int | None:
    stack: list[str] = []
    matching = {")": "(", "]": "[", "}": "{"}
    position = 0
    while position < len(expression) - 1:
        char = expression[position]
        if char in "([{":
            stack.append(char)
        elif char in ")]}":
            if stack and stack[-1] == matching[char]:
                stack.pop()
        elif not stack and expression.startswith("=>", position):
            return position
        position += 1
    return None


def _is_clear_thunk(expression: str) -> bool:
    expression = _strip_outer_parentheses(expression)
    if re.match(r"^(?:async\s+)?function(?:\s+[A-Za-z_$][\w$]*)?\s*\(", expression):
        return True
    return bool(
        re.match(
            r"^(?:(?:async\s+)?[A-Za-z_$][\w$]*|(?:async\s*)?\([^)]*\))\s*=>",
            expression,
        )
    )


_THUNK_COLLECTION = "thunks"
_INVALID_COLLECTION = "invalid"
_UNKNOWN_COLLECTION = "unknown"


def _classify_collection_element(expression: str) -> str:
    expression = _strip_outer_parentheses(expression)
    if _is_clear_thunk(expression):
        return _THUNK_COLLECTION
    if re.match(
        r"^(?:await\s+)?(?:agent|workflow|parallel|pipeline)\s*\(",
        expression,
    ):
        return _INVALID_COLLECTION
    if re.match(
        r"^(?:await\s+)?Promise\s*\.\s*(?:all|allSettled|any|race|resolve|reject)\s*\(",
        expression,
    ) or re.match(r"^new\s+Promise\s*\(", expression):
        return _INVALID_COLLECTION
    if re.match(r"^(?:null|undefined|true|false|NaN|Infinity)\b", expression):
        return _INVALID_COLLECTION
    if re.match(r"^[+-]?(?:\d|\.\d)", expression) or expression.startswith(("{", "[")):
        return _INVALID_COLLECTION
    return _UNKNOWN_COLLECTION


def _classify_block_returns(block: str) -> str:
    kinds: list[str] = []
    for match in re.finditer(r"\breturn\b", block):
        tail = block[match.end():]
        leading = tail[: len(tail) - len(tail.lstrip())]
        if "\n" in leading or "\r" in leading:
            kinds.append(_INVALID_COLLECTION)
        else:
            kinds.append(_classify_collection_element(tail))
    if _INVALID_COLLECTION in kinds:
        return _INVALID_COLLECTION
    if kinds and all(kind == _THUNK_COLLECTION for kind in kinds):
        return _THUNK_COLLECTION
    return _UNKNOWN_COLLECTION


def _classify_mapper(mapper: str) -> str:
    mapper = _strip_outer_parentheses(mapper)
    arrow = _top_level_arrow(mapper)
    if arrow is not None:
        parameters = mapper[:arrow].strip()
        if re.match(r"^async(?:\s|\()", parameters):
            return _INVALID_COLLECTION
        if not re.fullmatch(r"(?:[A-Za-z_$][\w$]*|\([^)]*\))", parameters):
            return _UNKNOWN_COLLECTION
        result = mapper[arrow + 2:].strip()
        if result.startswith("{"):
            return _classify_block_returns(result[1:])
        return _classify_collection_element(result)

    if re.match(r"^async\s+function\b", mapper):
        return _INVALID_COLLECTION
    if re.match(r"^function(?:\s+[A-Za-z_$][\w$]*)?\s*\(", mapper):
        opening = mapper.find("{")
        return _classify_block_returns(mapper[opening + 1:]) if opening >= 0 else _UNKNOWN_COLLECTION
    return _UNKNOWN_COLLECTION


def _combine_collection_kinds(kinds: Iterable[str]) -> str:
    materialized = list(kinds)
    if _INVALID_COLLECTION in materialized:
        return _INVALID_COLLECTION
    if _UNKNOWN_COLLECTION in materialized:
        return _UNKNOWN_COLLECTION
    return _THUNK_COLLECTION


def _classify_thunk_collection(expression: str) -> str:
    expression = _strip_outer_parentheses(expression)

    # A literal receiver such as ``[1, 2].map(x => () => agent(...))``
    # begins with "[" but is not itself an array literal expression.  Check
    # terminal map calls first so that these obvious thunk-producing forms do
    # not get rejected by the stricter literal-array branch below.
    for match in reversed(list(re.finditer(r"\.\s*map\s*\(", expression))):
        opening = expression.find("(", match.start(), match.end())
        closing = _find_matching(expression, opening) if opening >= 0 else None
        if closing is None or expression[closing + 1:].strip():
            continue
        arguments = _split_top_level(expression[opening + 1:closing])
        if not arguments or not arguments[0].strip():
            return _INVALID_COLLECTION
        return _classify_mapper(arguments[0])

    if expression.startswith("["):
        closing = _find_matching(expression, 0, "[", "]")
        if closing != len(expression) - 1:
            return _UNKNOWN_COLLECTION
        elements = _split_top_level(expression[1:-1])
        if len(elements) == 1 and not elements[0].strip():
            return _THUNK_COLLECTION
        kinds: list[str] = []
        for index, element in enumerate(elements):
            element = element.strip()
            if not element:
                if index == len(elements) - 1:
                    continue
                kinds.append(_INVALID_COLLECTION)
                continue
            if element.startswith("..."):
                kinds.append(_classify_thunk_collection(element[3:]))
            else:
                kinds.append(_classify_collection_element(element))
        return _combine_collection_kinds(kinds)

    array_from = re.match(r"^Array\s*\.\s*from\s*\(", expression)
    if array_from:
        opening = expression.find("(", array_from.start(), array_from.end())
        closing = _find_matching(expression, opening)
        if closing == len(expression) - 1:
            arguments = _split_top_level(expression[opening + 1:closing])
            if len(arguments) < 2 or not arguments[1].strip():
                return _UNKNOWN_COLLECTION
            return _classify_mapper(arguments[1])

    array_of = re.match(r"^Array\s*\.\s*of\s*\(", expression)
    if array_of:
        opening = expression.find("(", array_of.start(), array_of.end())
        closing = _find_matching(expression, opening)
        if closing == len(expression) - 1:
            arguments = [argument.strip() for argument in _split_top_level(expression[opening + 1:closing])]
            if len(arguments) == 1 and not arguments[0]:
                return _THUNK_COLLECTION
            return _combine_collection_kinds(_classify_collection_element(argument) for argument in arguments)

    if _is_clear_thunk(expression):
        return _INVALID_COLLECTION
    if _classify_collection_element(expression) == _INVALID_COLLECTION:
        return _INVALID_COLLECTION
    return _UNKNOWN_COLLECTION


def _brace_stack_at(mask: str, position: int) -> tuple[int, ...]:
    stack: list[int] = []
    for index, char in enumerate(mask[:position]):
        if char == "{":
            stack.append(index)
        elif char == "}" and stack:
            stack.pop()
    return tuple(stack)


def _initializer_end(mask: str, start: int, limit: int) -> int | None:
    stack: list[str] = []
    matching = {")": "(", "]": "[", "}": "{"}
    for position in range(start, limit):
        char = mask[position]
        if char in "([{":
            stack.append(char)
        elif char in ")]}" and stack and stack[-1] == matching[char]:
            stack.pop()
        elif char == ";" and not stack:
            return position
        elif char in "\r\n\u2028\u2029" and not stack:
            previous = _previous_nonspace(mask, position)
            following = _skip_masked_space(mask, position + 1)
            next_char = mask[following] if following < limit else ""
            if previous and previous not in "=,+-*/%&|^!<>?:.(" and next_char not in "([.`+-*/%&|^?:":
                return position
    return None


def _find_prior_const_initializer(mask: str, name: str, before: int) -> tuple[str, int] | None:
    declaration = re.compile(
        rf"(?<![\w$.])(?P<kind>const|let|var)\s+{re.escape(name)}\b"
    )
    call_scope = _brace_stack_at(mask, before)
    for match in reversed(list(declaration.finditer(mask, 0, before))):
        binding_scope = _brace_stack_at(mask, match.start())
        if call_scope[: len(binding_scope)] != binding_scope:
            continue
        position = _skip_masked_space(mask, match.end())
        if match.group("kind") != "const" or position >= before or mask[position] != "=":
            return None
        initializer_start = _skip_masked_space(mask, position + 1)
        initializer_end = _initializer_end(mask, initializer_start, before)
        if initializer_end is None:
            return None
        initializer = mask[initializer_start:initializer_end].strip()
        if not initializer or len(_split_top_level(initializer)) != 1:
            return None
        return initializer, match.start()
    return None


def _classify_parallel_argument(
    mask: str,
    expression: str,
    before: int,
    seen_bindings: set[str] | None = None,
) -> str:
    expression = _strip_outer_parentheses(expression)
    identifier = re.fullmatch(r"[A-Za-z_$][\w$]*", expression)
    if not identifier:
        return _classify_thunk_collection(expression)

    name = identifier.group(0)
    seen = set() if seen_bindings is None else set(seen_bindings)
    if name in seen:
        return _UNKNOWN_COLLECTION
    seen.add(name)
    binding = _find_prior_const_initializer(mask, name, before)
    if binding is None:
        return _UNKNOWN_COLLECTION
    initializer, declaration_start = binding
    if re.fullmatch(r"[A-Za-z_$][\w$]*", _strip_outer_parentheses(initializer)):
        return _classify_parallel_argument(mask, initializer, declaration_start, seen)
    return _classify_thunk_collection(initializer)


def parallel_argument_diagnostics(body: str, mask: str) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    for match in _iter_direct_call_matches(mask, "parallel"):
        opening = mask.find("(", match.start(), match.end())
        closing = _find_matching(mask, opening) if opening >= 0 else None
        if closing is None:
            continue
        arguments = _split_top_level(mask[opening + 1:closing])
        while arguments and not arguments[-1].strip():
            arguments.pop()
        if len(arguments) != 1:
            diagnostics.append(
                _diagnostic_at(
                    body,
                    "error",
                    "parallel-argument",
                    "parallel() must receive exactly one array of thunk functions",
                    match.start(),
                )
            )
            continue

        kind = _classify_parallel_argument(mask, arguments[0], match.start())
        if kind == _INVALID_COLLECTION:
            diagnostics.append(
                _diagnostic_at(
                    body,
                    "error",
                    "parallel-argument",
                    "parallel() received a value that is clearly not an array of thunk functions",
                    match.start(),
                )
            )
        elif kind == _UNKNOWN_COLLECTION:
            diagnostics.append(
                _diagnostic_at(
                    body,
                    "warning",
                    "parallel-argument",
                    "could not verify that parallel() receives an array of thunk functions",
                    match.start(),
                )
            )
    return diagnostics


def _has_obvious_cap(condition: str, nearby_body: str = "") -> bool:
    budget_call = re.compile(r"\bbudget\s*\.\s*(?:remaining|spent)\s*\(")
    budget_total = re.compile(r"\bbudget\s*\.\s*total\b")
    if budget_call.search(condition) and "||" not in condition and "?" not in condition:
        conjuncts = re.split(r"&&", condition)
        finite_guard = re.compile(
            r"(?:"
            r"budget\s*\.\s*total\s*!={1,2}\s*(?:null|undefined)"
            r"|(?:null|undefined)\s*!={1,2}\s*budget\s*\.\s*total"
            r"|Number\s*\.\s*isFinite\s*\(\s*budget\s*\.\s*total\s*\)"
            r"|budget\s*\.\s*total\s*(?:>|>=)\s*0\b"
            r")"
        )
        bare_total_guard = re.compile(r"^\s*\(*\s*budget\s*\.\s*total\s*\)*\s*$")
        if any(finite_guard.search(clause) or bare_total_guard.match(clause) for clause in conjuncts):
            return True

    # budget.remaining() may be Infinity when no total budget is configured,
    # so a threshold on that call alone is not a hard cap.  Ignore clauses
    # driven solely by budget accounting, while preserving a separate round
    # count such as ``round < MAX_ROUNDS``.
    clauses = re.split(r"&&|\|\|", condition)
    non_budget_condition = " ".join(
        clause for clause in clauses if not budget_call.search(clause) and not budget_total.search(clause)
    )
    if "||" in condition or "?" in condition:
        non_budget_condition = ""
    bound = r"(?:\d[\d_]*(?:\.\d+)?|[A-Za-z_$][\w$]*(?:MAX|LIMIT|CAP)[\w$]*|(?:MAX|LIMIT|CAP)[A-Za-z0-9_$]*)"
    comparison = re.compile(rf"(?:<|<=|>|>=)\s*{bound}\b|\b{bound}\s*(?:<|<=|>|>=)", re.I)
    if comparison.search(non_budget_condition):
        return True

    # Also recognize an explicit capped break near the start of the body.
    for break_match in re.finditer(r"\bbreak\b", nearby_body):
        if comparison.search(nearby_body[max(0, break_match.start() - 240) : break_match.end()]):
            return True
    return False


def loop_warnings(body: str, mask: str) -> list[Diagnostic]:
    warnings: list[Diagnostic] = []

    for match in re.finditer(r"\bwhile\s*\(", mask):
        closing = _find_matching(mask, match.end() - 1)
        if closing is None:
            continue
        condition = mask[match.end() : closing]
        nearby = mask[closing + 1 : closing + 500]
        if not _has_obvious_cap(condition, nearby):
            warnings.append(
                _diagnostic_at(
                    body,
                    "warning",
                    "uncapped-loop",
                    "loop has no obvious numeric, MAX/LIMIT/CAP, or budget hard cap",
                    match.start(),
                )
            )

    for match in re.finditer(r"\bfor\s+(?:await\s*)?\(", mask):
        opening = mask.find("(", match.start(), match.end())
        closing = _find_matching(mask, opening) if opening >= 0 else None
        if closing is None:
            continue
        header = mask[opening + 1 : closing]
        if re.search(r"\b(?:of|in)\b", header):
            continue
        pieces = header.split(";")
        condition = pieces[1] if len(pieces) == 3 else ""
        nearby = mask[closing + 1 : closing + 500]
        if not _has_obvious_cap(condition, nearby):
            warnings.append(
                _diagnostic_at(
                    body,
                    "warning",
                    "uncapped-loop",
                    "loop has no obvious numeric, MAX/LIMIT/CAP, or budget hard cap",
                    match.start(),
                )
            )
    return warnings


def quality_warnings(meta: dict[str, Any], body: str, mask: str) -> list[Diagnostic]:
    warnings: list[Diagnostic] = []
    worker_calls = _find_calls(mask, ("agent", "workflow"))
    if not worker_calls:
        warnings.append(
            Diagnostic(
                "warning",
                "no-worker",
                "workflow body does not contain an obvious agent() or workflow() call",
            )
        )

    fanout_calls = _find_calls(mask, ("parallel", "pipeline"))
    if fanout_calls:
        null_handling = (
            re.search(r"\.\s*filter\s*\(\s*Boolean\s*\)", mask)
            or re.search(r"\.\s*filter\s*\(\s*\(?\s*([A-Za-z_$][\w$]*)\s*\)?\s*=>\s*(?:Boolean\s*\(\s*\1\s*\)|\1)\s*\)", mask)
            or re.search(r"\.\s*filter\s*\([^)]*(?:null|undefined|!=|!==)", mask)
            or re.search(r"(?:==|===|!=|!==)\s*null\b", mask)
            or re.search(r"\bnull\s*(?:==|===|!=|!==)", mask)
        )
        if not null_handling:
            name, position = fanout_calls[0]
            warnings.append(
                _diagnostic_at(
                    body,
                    "warning",
                    "fanout-null",
                    f"{name}() can retain null agent results; add explicit null handling such as .filter(Boolean)",
                    position,
                )
            )

    warnings.extend(loop_warnings(body, mask))

    declared: set[str] = set()
    phases = meta.get("phases")
    if isinstance(phases, list):
        declared = {
            phase["title"]
            for phase in phases
            if isinstance(phase, dict) and isinstance(phase.get("title"), str) and phase["title"].strip()
        }
    referenced = _phase_references(body, mask)
    missing = sorted(referenced - declared)
    unused = sorted(declared - referenced)
    if missing or unused:
        parts: list[str] = []
        if missing:
            parts.append("used but not declared: " + ", ".join(repr(item) for item in missing))
        if unused:
            parts.append("declared but not used: " + ", ".join(repr(item) for item in unused))
        warnings.append(Diagnostic("warning", "phase-mismatch", "meta phases and body phase labels differ (" + "; ".join(parts) + ")"))
    return warnings


def validate_source(source: str, byte_count: int) -> dict[str, Any]:
    errors: list[Diagnostic] = []
    warnings: list[Diagnostic] = []
    meta: dict[str, Any] | None = None
    body: str | None = None
    node_checked = False

    if byte_count > MAX_WORKFLOW_BYTES:
        errors.append(
            Diagnostic(
                "error",
                "file-size",
                f"workflow is {byte_count} bytes; maximum is {MAX_WORKFLOW_BYTES} bytes",
            )
        )
        return {
            "meta": None,
            "errors": errors,
            "warnings": warnings,
            "node_checked": node_checked,
        }

    meta, body, parse_errors = parse_meta(source)
    errors.extend(parse_errors)
    if meta is None or body is None:
        return {
            "meta": None,
            "errors": errors,
            "warnings": warnings,
            "node_checked": node_checked,
        }

    errors.extend(validate_meta(meta, source))
    mask = code_mask(body)
    errors.extend(security_diagnostics(body, mask))
    for diagnostic in parallel_argument_diagnostics(body, mask):
        (errors if diagnostic.severity == "error" else warnings).append(diagnostic)
    checked, syntax_diagnostic = syntax_check_with_node(body)
    node_checked = checked
    if syntax_diagnostic is not None:
        (errors if syntax_diagnostic.severity == "error" else warnings).append(syntax_diagnostic)
    warnings.extend(quality_warnings(meta, body, mask))
    return {
        "meta": meta,
        "errors": errors,
        "warnings": warnings,
        "node_checked": node_checked,
    }


def _read_source(path_text: str) -> tuple[str | None, int, Diagnostic | None]:
    if path_text != "-" and Path(path_text).suffix != ".js":
        return None, 0, Diagnostic(
            "error",
            "file-extension",
            "workflow file path must use the lowercase .js extension",
        )
    try:
        data = sys.stdin.buffer.read() if path_text == "-" else Path(path_text).read_bytes()
    except OSError as error:
        return None, 0, Diagnostic("error", "read", f"cannot read workflow: {error}")
    try:
        return data.decode("utf-8"), len(data), None
    except UnicodeDecodeError as error:
        return None, len(data), Diagnostic(
            "error",
            "encoding",
            f"workflow must be UTF-8: invalid byte at offset {error.start}",
        )


def _print_human(path_text: str, result: dict[str, Any], strict: bool) -> None:
    errors: list[Diagnostic] = result["errors"]
    warnings: list[Diagnostic] = result["warnings"]
    for diagnostic in [*errors, *warnings]:
        location = ""
        if diagnostic.line is not None:
            location = f":{diagnostic.line}"
            if diagnostic.column is not None:
                location += f":{diagnostic.column}"
        print(f"{diagnostic.severity.upper()} [{diagnostic.code}] {path_text}{location}: {diagnostic.message}")
    if not errors and (not strict or not warnings):
        suffix = f" ({len(warnings)} warning{'s' if len(warnings) != 1 else ''})" if warnings else ""
        print(f"OK {path_text}: valid Claude Code dynamic workflow{suffix}")


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate a Claude Code dynamic-workflow JavaScript file")
    parser.add_argument("workflow", help="workflow .js path, or '-' to read UTF-8 source from stdin")
    parser.add_argument("--json", action="store_true", dest="json_output", help="emit one JSON result object")
    parser.add_argument("--strict", action="store_true", help="treat warnings as validation failures")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    source, byte_count, read_error = _read_source(args.workflow)
    if read_error is not None:
        result: dict[str, Any] = {
            "meta": None,
            "errors": [read_error],
            "warnings": [],
            "node_checked": False,
        }
    else:
        assert source is not None
        result = validate_source(source, byte_count)

    errors: list[Diagnostic] = result["errors"]
    warnings: list[Diagnostic] = result["warnings"]
    valid = not errors and (not args.strict or not warnings)
    if args.json_output:
        payload = {
            "path": args.workflow,
            "valid": valid,
            "strict": args.strict,
            "bytes": byte_count,
            "node_checked": result["node_checked"],
            "meta": result["meta"],
            "errors": [diagnostic.as_dict() for diagnostic in errors],
            "warnings": [diagnostic.as_dict() for diagnostic in warnings],
        }
        # ensure_ascii also keeps JSON output valid for the legal-but-unusual
        # JavaScript case of a lone UTF-16 surrogate escape in a string.
        print(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True))
    else:
        _print_human(args.workflow, result, args.strict)
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
