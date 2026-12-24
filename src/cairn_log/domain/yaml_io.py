"""
cairn-log :: YAML Serialization & Markdown Frontmatter Helpers
==============================================================

Provides YAML file loading, text parsing, clean deterministic dumping, and
Markdown ``---`` YAML frontmatter splitting with a pure-Python fallback when
``PyYAML`` is unavailable.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from cairn_log.domain.constants import SECTION_HEADING_RE

try:
    import yaml as _PYYAML
except ImportError:  # pragma: no cover
    _PYYAML = None  # type: ignore[assignment]

FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL)


def _parse_scalar_fallback(token: str) -> Any:
    """Parse a single YAML scalar token using pure-Python rules."""
    val = token.strip()
    if val in ("", "~", "null", "Null", "NULL"):
        return None
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        inner = val[1:-1]
        if val.startswith('"'):
            return inner.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")
        return inner.replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        body = val[1:-1].strip()
        if not body:
            return []
        return [_parse_scalar_fallback(part) for part in body.split(",")]
    if val.startswith("{") and val.endswith("}") and val == "{}":
        return {}
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", val):
        return float(val)
    return val


def _strip_inline_comment(line: str) -> str:
    """Strip unquoted ``# ...`` YAML inline comments while preserving quoted strings."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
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
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _parse_yaml_fallback(text: str) -> Any:
    """Parse common nested mapping/list YAML structures when PyYAML is unavailable."""
    cleaned_lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = _strip_inline_comment(raw)
        if not stripped.strip() or stripped.strip() == "---":
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        cleaned_lines.append((indent, stripped.strip()))

    if not cleaned_lines:
        return {}

    pos = 0

    def _parse_block(min_indent: int) -> Any:
        """Recursively parse an indented YAML mapping or sequence block."""
        nonlocal pos
        if pos >= len(cleaned_lines):
            return {}
        first_indent, first_text = cleaned_lines[pos]
        if first_indent < min_indent:
            return {}

        if first_text.startswith("- ") or first_text == "-":
            items: list[Any] = []
            while pos < len(cleaned_lines):
                ind, txt = cleaned_lines[pos]
                if ind < first_indent or not (txt.startswith("- ") or txt == "-"):
                    break
                rest = txt[1:].strip()
                pos += 1
                if not rest:
                    items.append(_parse_block(ind + 1))
                elif ":" in rest and not rest.startswith(('"', "'")):
                    k_part, v_part = rest.split(":", 1)
                    k_clean = str(_parse_scalar_fallback(k_part))
                    v_clean = v_part.strip()
                    entry: dict[str, Any] = {}
                    if v_clean:
                        entry[k_clean] = _parse_scalar_fallback(v_clean)
                    else:
                        entry[k_clean] = _parse_block(ind + 1)
                    while pos < len(cleaned_lines) and cleaned_lines[pos][0] > ind:
                        sub = _parse_block(cleaned_lines[pos][0])
                        if isinstance(sub, dict):
                            entry.update(sub)
                        else:
                            break
                    items.append(entry)
                else:
                    items.append(_parse_scalar_fallback(rest))
            return items

        mapping: dict[str, Any] = {}
        while pos < len(cleaned_lines):
            ind, txt = cleaned_lines[pos]
            if ind < first_indent or txt.startswith("- ") or txt == "-":
                break
            if ":" not in txt:
                pos += 1
                continue
            k_raw, v_raw = txt.split(":", 1)
            key = str(_parse_scalar_fallback(k_raw))
            val_str = v_raw.strip()
            pos += 1
            if val_str:
                mapping[key] = _parse_scalar_fallback(val_str)
            else:
                if pos < len(cleaned_lines) and cleaned_lines[pos][0] > ind:
                    mapping[key] = _parse_block(cleaned_lines[pos][0])
                else:
                    mapping[key] = None
        return mapping

    return _parse_block(0)


def parse_yaml_text(text: str) -> Any:
    """Parse YAML string content into Python dictionaries, lists, and scalars."""
    if _PYYAML is not None:
        try:
            loaded = _PYYAML.safe_load(text)
        except _PYYAML.YAMLError as exc:
            raise ValueError(f"Invalid YAML syntax: {exc}") from exc
        return {} if loaded is None else loaded
    return _parse_yaml_fallback(text)


def load_yaml_file(path: Path) -> Any:
    """Read and parse a UTF-8 YAML file from disk."""
    raw = path.read_text(encoding="utf-8-sig")
    return parse_yaml_text(raw)


def _dump_yaml_fallback(data: Any, indent: int = 0) -> list[str]:
    """Serialize nested mappings, lists, and scalars to clean block YAML lines."""
    pad = "  " * indent

    def _fmt_scalar(val: Any) -> str:
        """Format a scalar value as safe inline YAML."""
        if val is None:
            return "null"
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, (int, float)):
            return str(val)
        text = str(val)
        if (
            not text
            or text != text.strip()
            or any(ch in text for ch in (":", "#", "{", "}", "[", "]", ",", "&", "*", "?", "|", ">", "'", '"', "%", "@", "`", "\n"))
            or text.lower() in ("null", "true", "false", "~")
        ):
            escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            return f'"{escaped}"'
        return text

    lines: list[str] = []
    if isinstance(data, dict):
        if not data:
            return [f"{pad}{{}}"]
        for key, val in data.items():
            key_s = _fmt_scalar(str(key))
            if isinstance(val, dict):
                if not val:
                    lines.append(f"{pad}{key_s}: {{}}")
                else:
                    lines.append(f"{pad}{key_s}:")
                    lines.extend(_dump_yaml_fallback(val, indent + 1))
            elif isinstance(val, (list, tuple)):
                if not val:
                    lines.append(f"{pad}{key_s}: []")
                else:
                    lines.append(f"{pad}{key_s}:")
                    lines.extend(_dump_yaml_fallback(list(val), indent + 1))
            else:
                lines.append(f"{pad}{key_s}: {_fmt_scalar(val)}")
        return lines

    if isinstance(data, (list, tuple)):
        if not data:
            return [f"{pad}[]"]
        for item in data:
            if isinstance(item, dict) and item:
                sub_lines = _dump_yaml_fallback(item, indent + 1)
                first = sub_lines[0].lstrip(" ")
                lines.append(f"{pad}- {first}")
                lines.extend(sub_lines[1:])
            elif isinstance(item, (list, tuple)):
                lines.append(f"{pad}-")
                lines.extend(_dump_yaml_fallback(list(item), indent + 1))
            else:
                lines.append(f"{pad}- {_fmt_scalar(item)}")
        return lines

    return [f"{pad}{_fmt_scalar(data)}"]


def dump_yaml_text(data: Any) -> str:
    """Serialize Python nested mappings/lists into deterministic UTF-8 block YAML."""
    if _PYYAML is not None:
        return _PYYAML.safe_dump(
            data,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=120,
        )
    return "\n".join(_dump_yaml_fallback(data)) + "\n"


def split_frontmatter(markdown_text: str) -> tuple[dict[str, Any], str]:
    """Split a Markdown document into ``(frontmatter_dict, remaining_body_text)``."""
    cleaned = markdown_text.lstrip("\ufeff")
    match = FRONTMATTER_RE.match(cleaned)
    if not match:
        return {}, cleaned
    fm_raw = match.group(1)
    body = cleaned[match.end() :]
    parsed = parse_yaml_text(fm_raw)
    if not isinstance(parsed, dict):
        raise ValueError("Markdown YAML frontmatter must decode to a key-value mapping.")
    return parsed, body


def split_markdown_sections(body: str) -> dict[str, list[str]]:
    """Split Markdown body text into ``{lowercased_heading: [lines]}`` blocks (``_preamble`` before first ``##``)."""
    sections: dict[str, list[str]] = {"_preamble": []}
    current_key = "_preamble"
    for line in body.splitlines():
        match = SECTION_HEADING_RE.match(line)
        if match:
            current_key = match.group(1).strip().lower()
            sections.setdefault(current_key, [])
        else:
            sections[current_key].append(line)
    return sections


def parse_frontmatter_tags(frontmatter: dict[str, Any], key: str = "tags") -> list[str]:
    """Extract a clean list of non-empty string tags from a parsed YAML frontmatter mapping."""
    raw_tags = frontmatter.get(key)
    if isinstance(raw_tags, (list, tuple)):
        return [str(tag).strip() for tag in raw_tags if str(tag).strip()]
    if isinstance(raw_tags, str) and raw_tags.strip():
        return [tok.strip() for tok in raw_tags.split(",") if tok.strip()]
    return []
