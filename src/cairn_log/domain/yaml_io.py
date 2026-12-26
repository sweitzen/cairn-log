"""
cairn-log :: YAML Serialization & Markdown Frontmatter Helpers
==============================================================

Provides YAML file loading, text parsing, clean deterministic dumping, and
Markdown ``---`` YAML frontmatter splitting with a pure-Python fallback when
``PyYAML`` is unavailable.
"""

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any

from cairn_log.domain.constants import SECTION_HEADING_RE

try:
    import yaml as _PYYAML
except ImportError:  # pragma: no cover
    _PYYAML = None  # type: ignore[assignment]

FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL)
_DOUBLE_QUOTE_ESCAPE_MAP: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_DOUBLE_QUOTE_ESCAPE_RE = re.compile(r'\\(["\\nrt])')


def _split_flow_items(body: str) -> list[str]:
    """Split top-level comma-delimited YAML flow items while respecting quotes and nested brackets."""
    items: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in body:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            continue
        if not in_single and not in_double:
            if ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}") and depth > 0:
                depth -= 1
            elif ch == "," and depth == 0:
                items.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    if buf:
        items.append("".join(buf))
    return items


def _split_mapping_colon(text: str, *, allow_inline_flow: bool = False) -> tuple[str, str] | None:
    """Split ``text`` on its first unquoted YAML mapping ``:`` (followed by whitespace or end-of-line)."""
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    n_len = len(text)
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if not in_single and not in_double:
            if ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}") and depth > 0:
                depth -= 1
            elif ch == ":" and depth == 0:
                if idx + 1 == n_len or text[idx + 1].isspace():
                    return text[:idx], text[idx + 1 :]
                if allow_inline_flow and text[idx + 1] in ('"', "'", "[", "{"):
                    return text[:idx], text[idx + 1 :]
    return None


def _is_wrapped_quoted_scalar(val: str) -> bool:
    """Return ``True`` when ``val`` is a single complete single- or double-quoted scalar token."""
    if len(val) < 2 or val[0] not in ('"', "'") or val[-1] != val[0]:
        return False
    quote = val[0]
    idx = 1
    limit = len(val) - 1
    while idx < limit:
        ch = val[idx]
        if quote == '"' and ch == "\\":
            idx += 2
            continue
        if quote == "'" and ch == "'" and idx + 1 < len(val) and val[idx + 1] == "'":
            idx += 2
            continue
        if ch == quote:
            return False
        idx += 1
    return idx == limit


def _parse_scalar_fallback(token: str) -> Any:
    """Parse a single YAML scalar or inline flow collection token using pure-Python rules."""
    val = token.strip()
    if val in ("", "~", "null", "Null", "NULL"):
        return None
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if _is_wrapped_quoted_scalar(val):
        inner = val[1:-1]
        if val.startswith('"'):
            return _DOUBLE_QUOTE_ESCAPE_RE.sub(lambda m: _DOUBLE_QUOTE_ESCAPE_MAP[m.group(1)], inner)
        return inner.replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        body = val[1:-1].strip()
        if not body:
            return []
        return [_parse_scalar_fallback(part) for part in _split_flow_items(body) if part.strip()]
    if val.startswith("{") and val.endswith("}"):
        body = val[1:-1].strip()
        if not body:
            return {}
        flow_map: dict[str, Any] = {}
        for part in _split_flow_items(body):
            if not part.strip():
                continue
            kv = _split_mapping_colon(part.strip(), allow_inline_flow=True)
            if kv is None:
                return val
            flow_map[str(_parse_scalar_fallback(kv[0]))] = _parse_scalar_fallback(kv[1])
        return flow_map
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", val):
        return float(val)
    if val.lower() in (".nan", "+.nan", "-.nan"):
        return float("nan")
    if val.lower() in (".inf", "+.inf"):
        return float("inf")
    if val.lower() == "-.inf":
        return float("-inf")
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
                else:
                    kv = _split_mapping_colon(rest)
                    if kv is not None:
                        k_part, v_part = kv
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
            kv = _split_mapping_colon(txt)
            if kv is None:
                pos += 1
                continue
            k_raw, v_raw = kv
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


def load_yaml_mapping(path: Path, label: str | None = None) -> dict[str, Any]:
    """Load ``path`` and verify that its top-level YAML structure is a key-value mapping."""
    loaded = load_yaml_file(path)
    if not isinstance(loaded, dict):
        if label:
            raise ValueError(f"{label} {path} must be a YAML mapping, got {type(loaded).__name__}.")
        raise ValueError(f"Top-level YAML in {path} must be a mapping.")
    return loaded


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
            or any(
                ch in text
                for ch in (
                    ":", "#", "{", "}", "[", "]", ",", "&", "*", "?", "|", ">",
                    "'", '"', "%", "@", "`", "\\", "\n", "\r", "\t",
                )
            )
            or text.lower() in ("null", "true", "false", "~", ".nan", "+.nan", "-.nan", ".inf", "+.inf", "-.inf")
        ):
            escaped = (
                text.replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\t", "\\t")
            )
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


def coerce_yaml_bool(val: Any, label: str, *, default: bool | None = None) -> bool:
    """Strictly validate and coerce YAML boolean, 0/1 integer, or boolean string tokens."""
    if val is None and default is not None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        if val in (0, 1):
            return bool(val)
        raise ValueError(f"Expected a boolean for '{label}', got {val!r}.")
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
        raise ValueError(f"Expected a boolean for '{label}', got {val!r}.")
    raise ValueError(f"Expected a boolean for '{label}', got {type(val).__name__}.")


def coerce_yaml_int(val: Any, label: str) -> int:
    """Strictly validate and coerce ``val`` into an integer, rejecting booleans and non-integers."""
    if isinstance(val, bool):
        raise ValueError(f"Expected an integer for '{label}', got bool.")
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError(f"Expected an integer for '{label}', got {val!r}.")
        return int(val)
    if isinstance(val, str):
        cleaned = val.strip()
        if re.fullmatch(r"[+-]?\d+", cleaned):
            return int(cleaned)
        raise ValueError(f"Expected an integer for '{label}', got {val!r}.")
    raise ValueError(f"Expected an integer for '{label}', got {type(val).__name__}.")


def coerce_yaml_finite_float(val: Any, label: str) -> float:
    """Strictly validate and coerce ``val`` into a finite floating-point number."""
    if isinstance(val, bool):
        raise ValueError(f"Expected a number for '{label}', got bool.")
    if not isinstance(val, (int, float, str)):
        raise ValueError(f"Expected a finite number for '{label}', got {type(val).__name__}.")
    try:
        fval = float(val)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Expected a finite number for '{label}', got {val!r}.") from exc
    if not math.isfinite(fval):
        raise ValueError(f"Expected a finite number for '{label}', got {val!r}.")
    return fval


def coerce_opt_finite_float(val: Any) -> float | None:
    """Convert ``val`` to a finite ``float``, returning ``None`` on ``None``, booleans, or non-finite values."""
    if val is None or isinstance(val, bool):
        return None
    if not isinstance(val, (int, float, str)):
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return fval if math.isfinite(fval) else None
