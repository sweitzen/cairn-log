"""
cairn-log :: Cross-Platform ExifTool Wrapper & Metadata Record Builder
======================================================================

Locates the standalone ExifTool executable across macOS, Linux, and Windows,
constructs UTF-8 format-specific metadata records (XMP, IPTC, EXIF, and
QuickTime/MP4 atoms), executes single-invocation JSON batch writes, and
performs post-write JSON readback verification.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from cairn_log.domain.constants import DEFAULT_IPTC_MAX_BYTES, DEFAULT_VIDEO_EXTS

IPTC_OBJECT_NAME_MAX_BYTES = 64

VIDEO_EXTS: frozenset[str] = frozenset(DEFAULT_VIDEO_EXTS)
JPEG_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg"})
TIFF_EXTS: frozenset[str] = frozenset({".tif", ".tiff"})


def resolve_exiftool_binary(cli_path: Path | None, cfg_path: Path | None) -> Path:
    """Resolve the ExifTool executable across CLI flag, config, ``PATH``, and OS install paths."""
    for explicit in (cli_path, cfg_path):
        if explicit is not None:
            resolved = explicit.expanduser()
            if resolved.is_file():
                return resolved
            raise FileNotFoundError(f"Configured ExifTool binary not found: {resolved}")

    found_on_path = shutil.which("exiftool")
    if found_on_path:
        return Path(found_on_path)

    candidates: list[Path] = [
        Path("/opt/homebrew/bin/exiftool"),
        Path("/usr/local/bin/exiftool"),
        Path("/usr/bin/exiftool"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand

    raise FileNotFoundError(
        "ExifTool executable not found on PATH. "
        "Install ExifTool (https://exiftool.org, 'brew install exiftool', "
        "'apt install libimage-exiftool-perl', or 'winget install OliverBetz.ExifTool') "
        "or set paths.exiftool_path in shared/user.yml."
    )


def _safe_exiftool_source_path(raw_path: str | Path) -> str:
    """Normalize ``raw_path`` so ExifTool ``-@`` argfiles never misparse leading ``-``, ``#``, or whitespace."""
    p = Path(str(raw_path))
    if p.is_absolute():
        return p.as_posix()
    posix = p.as_posix()
    if posix.startswith(("-", "#")) or posix != posix.strip():
        return f"./{posix}"
    return posix


def build_exiftool_record(
    media_path: Path,
    *,
    caption: str,
    title: str | None = None,
    tags: list[str] | tuple[str, ...] = (),
    write_title: bool = True,
    write_tags: bool = True,
    iptc_max_bytes: int = DEFAULT_IPTC_MAX_BYTES,
) -> dict[str, Any]:
    """Construct a format-aware ExifTool ``-json`` record for ``media_path``."""
    ext = media_path.suffix.lower()
    clean_tags = [str(t).strip() for t in tags if str(t).strip()]
    rec: dict[str, Any] = {"SourceFile": _safe_exiftool_source_path(media_path)}

    if ext in VIDEO_EXTS:
        rec["XMP-dc:Description"] = caption
        rec["QuickTime:Description"] = caption
        rec["QuickTime:Comment"] = caption
        rec["ItemList:Description"] = caption
        rec["ItemList:Comment"] = caption
        if write_title and title:
            rec["XMP-dc:Title"] = title
            rec["QuickTime:Title"] = title
            rec["ItemList:Title"] = title
        if write_tags and clean_tags:
            rec["XMP-dc:Subject"] = clean_tags
            rec["QuickTime:Keywords"] = ", ".join(clean_tags)
        return rec

    if ext in JPEG_EXTS:
        rec["XMP-dc:Description"] = caption
        rec["EXIF:ImageDescription"] = caption
        rec["EXIF:XPComment"] = caption
        has_iptc = False
        if len(caption.encode("utf-8")) <= iptc_max_bytes:
            rec["IPTC:Caption-Abstract"] = caption
            has_iptc = True
        if write_title and title:
            rec["XMP-dc:Title"] = title
            rec["EXIF:XPTitle"] = title
            rec["EXIF:XPSubject"] = title
            if len(title.encode("utf-8")) <= IPTC_OBJECT_NAME_MAX_BYTES:
                rec["IPTC:ObjectName"] = title
                has_iptc = True
        if write_tags and clean_tags:
            rec["XMP-dc:Subject"] = clean_tags
            rec["IPTC:Keywords"] = clean_tags
            rec["EXIF:XPKeywords"] = ";".join(clean_tags)
            has_iptc = True
        if has_iptc:
            rec["IPTC:CodedCharacterSet"] = "UTF8"
        return rec

    if ext in TIFF_EXTS:
        rec["XMP-dc:Description"] = caption
        rec["EXIF:ImageDescription"] = caption
        if write_title and title:
            rec["XMP-dc:Title"] = title
        if write_tags and clean_tags:
            rec["XMP-dc:Subject"] = clean_tags
        return rec

    # PNG, HEIC/HEIF, WebP
    rec["XMP-dc:Description"] = caption
    if ext == ".png":
        rec["PNG:Description"] = caption
    if write_title and title:
        rec["XMP-dc:Title"] = title
        if ext == ".png":
            rec["PNG:Title"] = title
    if write_tags and clean_tags:
        rec["XMP-dc:Subject"] = clean_tags
    return rec


def run_exiftool_batch(exiftool_bin: Path, records: list[dict[str, Any]]) -> str:
    """Execute a single UTF-8 ExifTool ``-json`` batch write for ``records``."""
    if not records:
        return ""
    with tempfile.TemporaryDirectory(prefix="cairn_exif_") as tmp_str:
        tmp = Path(tmp_str)
        json_file = tmp / "records.json"
        args_file = tmp / "files.txt"
        safe_records = [{**r, "SourceFile": _safe_exiftool_source_path(r["SourceFile"])} for r in records]
        json_file.write_text(json.dumps(safe_records, ensure_ascii=False, indent=2), encoding="utf-8")
        args_file.write_text(
            "\n".join(str(r["SourceFile"]) for r in safe_records) + "\n",
            encoding="utf-8",
        )
        cmd = [
            str(exiftool_bin),
            f"-json={json_file}",
            "-charset",
            "utf8",
            "-charset",
            "filename=utf8",
            "-charset",
            "iptc=utf8",
            "-api",
            "LargeFileSupport=1",
            "-overwrite_original",
            "-P",
            "-@",
            str(args_file),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "ExifTool exited with non-zero status").strip()
            raise RuntimeError(f"ExifTool batch write failed (exit {proc.returncode}): {detail}")
        return (proc.stdout or "").strip()


def verify_exiftool_readback(exiftool_bin: Path, records: list[dict[str, Any]]) -> list[str]:
    """Read back written ``XMP-dc:Description`` / ``Title`` / ``Subject`` fields and report mismatches."""
    if not records:
        return []
    with tempfile.TemporaryDirectory(prefix="cairn_verify_") as tmp_str:
        args_file = Path(tmp_str) / "verify_files.txt"
        args_file.write_text("\n".join(_safe_exiftool_source_path(r["SourceFile"]) for r in records) + "\n", encoding="utf-8")
        cmd = [
            str(exiftool_bin),
            "-json",
            "-charset",
            "utf8",
            "-charset",
            "filename=utf8",
            "-@",
            str(args_file),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            return [f"ExifTool verification read failed (exit {proc.returncode})."]
        try:
            readback = json.loads(proc.stdout or "[]")
        except ValueError:
            return ["ExifTool verification returned malformed JSON."]

    by_file = {Path(str(item.get("SourceFile", ""))).resolve().as_posix(): item for item in readback if isinstance(item, dict)}
    errors: list[str] = []
    for rec in records:
        key = Path(str(rec["SourceFile"])).resolve().as_posix()
        got = by_file.get(key)
        if got is None:
            errors.append(f"Missing verification readback for {rec['SourceFile']}.")
            continue
        want_desc = rec.get("XMP-dc:Description")
        raw_got_desc = (
            got["Description"]
            if got.get("Description") is not None
            else (
                got["XMP-dc:Description"]
                if got.get("XMP-dc:Description") is not None
                else got.get("Caption-Abstract")
            )
        )
        got_desc = str(raw_got_desc) if raw_got_desc is not None else None
        if want_desc is not None and want_desc != "" and got_desc != str(want_desc):
            errors.append(f"Caption mismatch on {Path(key).name}: expected {want_desc!r}, got {raw_got_desc!r}.")
        want_title = rec.get("XMP-dc:Title")
        raw_got_title = (
            got["Title"]
            if got.get("Title") is not None
            else (got["XMP-dc:Title"] if got.get("XMP-dc:Title") is not None else got.get("ObjectName"))
        )
        got_title = str(raw_got_title) if raw_got_title is not None else None
        if want_title is not None and want_title != "" and got_title != str(want_title):
            errors.append(f"Title mismatch on {Path(key).name}: expected {want_title!r}, got {raw_got_title!r}.")
        want_tags = rec.get("XMP-dc:Subject")
        if want_tags:
            raw_got_tags = (
                got.get("Subject")
                if got.get("Subject") is not None
                else (got.get("XMP-dc:Subject") if got.get("XMP-dc:Subject") is not None else got.get("Keywords"))
            )
            got_tags = _normalize_readback_tags(raw_got_tags)
            if set(got_tags) != {str(t).strip() for t in want_tags if str(t).strip()}:
                errors.append(
                    f"Subject/tag mismatch on {Path(key).name}: expected {list(want_tags)!r}, got {got_tags!r}."
                )
    return errors


def _normalize_readback_tags(raw_val: Any) -> list[str]:
    """Normalize an ExifTool JSON ``Subject`` / ``Keywords`` scalar or list into clean tag strings."""
    if raw_val is None:
        return []
    if isinstance(raw_val, (list, tuple)):
        return [str(item).strip() for item in raw_val if str(item).strip()]
    text = str(raw_val).strip()
    if not text:
        return []
    if "," in text:
        return [part.strip() for part in text.split(",") if part.strip()]
    return [text]
