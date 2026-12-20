"""
cairn-log :: Unified YAML Read/Write Helpers
============================================

Uses ``PyYAML`` when installed and provides one compact, shared pure-Python
fallback for reading/writing ``config.yml``, ``trip.yml``, ``sources.yml``,
Markdown frontmatter, and ``_resolved_config.yml`` snapshots.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


def strip_inline_yaml_comment(raw: str) -> str:
    """Strip an unquoted trailing ``# comment`` from a YAML value string."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.strip()


def parse_yaml_scalar(raw: str) -> Any:
    """Parse a YAML scalar value (str, int, float, bool, None, ``{}``, or inline list)."""
    val = strip_inline_yaml_comment(raw).strip()
    if not val or val.lower() in {"null", "~"}:
        return None
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        inner = val[1:-1]
        if val[0] == '"':
            return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        return inner.replace("''", "'")
    if val == "{}":
        return {}
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [parse_yaml_scalar(part) for part in inner.split(",") if part.strip()]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", val):
        return float(val)
    return val


def _strip_key_quotes(raw_key: str) -> str:
    """Unquote a YAML mapping key if wrapped in single or double quotes."""
    k = raw_key.strip()
    if len(k) >= 2 and ((k[0] == '"' and k[-1] == '"') or (k[0] == "'" and k[-1] == "'")):
        return k[1:-1]
    return k


def _parse_yaml_fallback(yaml_text: str) -> Any:
    """Compact pure-Python fallback supporting nested mappings, block lists, and list-of-mappings."""
    lines: list[tuple[int, str]] = []
    for raw_line in yaml_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        lines.append((indent, raw_line.strip()))

    if not lines:
        return None

    if lines[0][1].startswith("- ") or lines[0][1] == "-":
        return [parse_yaml_scalar(s[2:] if s.startswith("- ") else "") for _, s in lines]

    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for idx, (indent, stripped) in enumerate(lines):
        is_list_item = stripped.startswith("- ") or stripped == "-"
        while len(stack) > 1:
            top_indent, top_obj = stack[-1]
            if isinstance(top_obj, list) and is_list_item and indent >= top_indent:
                break
            if indent <= top_indent:
                stack.pop()
            else:
                break

        parent = stack[-1][1]

        if is_list_item:
            if not isinstance(parent, list):
                raise ValueError(f"Unexpected YAML list item without parent key: {stripped}")
            item_body = stripped[2:].strip() if stripped.startswith("- ") else ""
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*:(?:\s|$)", item_body):
                mk, _, mv = item_body.partition(":")
                mk = _strip_key_quotes(mk)
                mv_clean = strip_inline_yaml_comment(mv).strip()
                entry: dict[str, Any] = {}
                parent.append(entry)
                stack.append((indent + 1, entry))
                if not mv_clean:
                    new_sub: list[Any] = []
                    entry[mk] = new_sub
                    stack.append((indent + 2, new_sub))
                else:
                    entry[mk] = parse_yaml_scalar(mv_clean)
            else:
                parent.append(parse_yaml_scalar(item_body))
            continue

        if ":" not in stripped:
            raise ValueError(f"Invalid YAML line: {stripped}")

        key_part, _, val_part = stripped.partition(":")
        key = _strip_key_quotes(key_part)
        val_clean = strip_inline_yaml_comment(val_part).strip()
        if not isinstance(parent, dict):
            raise ValueError(f"YAML key '{key}' cannot appear directly inside a list.")

        if not val_clean:
            if idx + 1 < len(lines):
                next_indent, next_stripped = lines[idx + 1]
                next_is_list = next_stripped.startswith("- ") or next_stripped == "-"
                if next_is_list and next_indent >= indent:
                    new_list: list[Any] = []
                    parent[key] = new_list
                    stack.append((indent, new_list))
                elif next_indent > indent:
                    new_dict: dict[str, Any] = {}
                    parent[key] = new_dict
                    stack.append((indent, new_dict))
                else:
                    parent[key] = None
            else:
                parent[key] = None
        else:
            parent[key] = parse_yaml_scalar(val_clean)

    return root


def load_yaml_text(yaml_text: str, source_name: str = "<yaml>") -> Any:
    """Parse YAML text via PyYAML (preferred) or the unified pure-Python fallback."""
    if YAML_AVAILABLE:
        try:
            return yaml.safe_load(yaml_text)
        except Exception as exc:
            hint = ""
            if re.search(r'"[^"\n]*\\[A-Za-z0-9]', yaml_text):
                hint = (
                    "\n\nHint: Windows paths inside double quotes (e.g. \"C:\\Users\\...\") "
                    "fail in YAML because \\U is parsed as a Unicode escape.\n"
                    "Use unquoted paths, single quotes ('C:\\Users\\...'), or forward slashes (C:/Users/...)."
                )
            raise ValueError(f"Failed to parse {source_name}: {exc}{hint}") from exc
    return _parse_yaml_fallback(yaml_text)


def load_yaml_file(path: Path) -> Any:
    """Read UTF-8 (with optional BOM) YAML file and parse it."""
    return load_yaml_text(path.read_text(encoding="utf-8-sig"), source_name=str(path))


def _format_scalar_fallback(val: Any) -> str:
    """Format a Python scalar into valid YAML text when PyYAML is absent."""
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    escaped = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _dump_yaml_fallback(obj: Any, indent: int = 0) -> list[str]:
    """Serialize nested dicts/lists/scalars into clean YAML lines."""
    pad = " " * indent
    lines: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_s = f'"{k}"' if re.search(r"[:\s#]", str(k)) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(k)) else str(k)
            if isinstance(v, dict):
                if not v:
                    lines.append(f"{pad}{key_s}: {{}}")
                else:
                    lines.append(f"{pad}{key_s}:")
                    lines.extend(_dump_yaml_fallback(v, indent + 2))
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{key_s}: []")
                else:
                    lines.append(f"{pad}{key_s}:")
                    for item in v:
                        if isinstance(item, (dict, list)):
                            sub = _dump_yaml_fallback(item, indent + 4)
                            if sub:
                                lines.append(f"{pad}  - {sub[0].lstrip()}")
                                lines.extend(sub[1:])
                        else:
                            lines.append(f"{pad}  - {_format_scalar_fallback(item)}")
            else:
                lines.append(f"{pad}{key_s}: {_format_scalar_fallback(v)}")
    elif isinstance(obj, list):
        for item in obj:
            lines.append(f"{pad}- {_format_scalar_fallback(item)}")
    else:
        lines.append(f"{pad}{_format_scalar_fallback(obj)}")
    return lines


def dump_yaml_text(data: dict[str, Any]) -> str:
    """Serialize a mapping to clean, readable UTF-8 YAML text."""
    if YAML_AVAILABLE:
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return "\n".join(_dump_yaml_fallback(data)) + "\n"
