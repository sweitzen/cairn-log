"""Bundle daily DayXX_YY_descriptions.md files for cross-day review and split edits back out."""
import argparse
import re
from collections import defaultdict
from pathlib import Path

BEGIN_RE = re.compile(r"^<!-- BEGIN FILE: (.+?) -->$")
END_RE = re.compile(r"^<!-- END FILE: (.+?) -->$")
DAY_RE = re.compile(r"^(Day\d{2})_\d{2}_descriptions\.md$")


def bundle(src_root: Path, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    by_day: dict[str, list[Path]] = defaultdict(list)

    for path in sorted(src_root.rglob("Day*_descriptions.md")):
        m = DAY_RE.match(path.name)
        if m:
            by_day[m.group(1)].append(path)

    for day, files in sorted(by_day.items()):
        chunks = []
        for p in sorted(files, key=lambda x: x.name):
            rel = p.relative_to(src_root).as_posix()
            text = p.read_text(encoding="utf-8").strip()
            chunks.append(f"<!-- BEGIN FILE: {rel} -->\n{text}\n<!-- END FILE: {rel} -->")

        out_path = out_dir / f"{day}_all.md"
        out_path.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
        print(f"Wrote {out_path} ({len(files)} units)")


def split(bundle_path: Path, dst_root: Path, dry_run: bool) -> None:
    targets = sorted(bundle_path.glob("Day*_all.md")) if bundle_path.is_dir() else [bundle_path]
    written = 0

    for bfile in targets:
        current_rel = None
        buf: list[str] = []

        for line in bfile.read_text(encoding="utf-8").splitlines():
            m_begin = BEGIN_RE.match(line.strip())
            m_end = END_RE.match(line.strip())

            if m_begin:
                current_rel = m_begin.group(1)
                buf = []
            elif m_end:
                if m_end.group(1) != current_rel:
                    raise ValueError(f"Mismatched END marker in {bfile}: {m_end.group(1)} != {current_rel}")
                out_path = dst_root / current_rel
                content = "\n".join(buf).strip() + "\n"
                if dry_run:
                    print(f"[DRY-RUN] Would update {out_path} ({len(content)} chars)")
                else:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_text(content, encoding="utf-8")
                    print(f"Updated {out_path}")
                written += 1
                current_rel = None
                buf = []
            elif current_rel is not None:
                buf.append(line)

    print(f"Done ({written} unit file(s) {'checked' if dry_run else 'written'}).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_b = sub.add_parser("bundle")
    p_b.add_argument("--src", type=Path, default=Path("data/descriptions"))
    p_b.add_argument("--out", type=Path, default=Path("review_bundles"))

    p_s = sub.add_parser("split")
    p_s.add_argument("target", type=Path, help="Edited DayXX_all.md file or folder")
    p_s.add_argument("--dst", type=Path, default=Path("data/descriptions"))
    p_s.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    if args.cmd == "bundle":
        bundle(args.src, args.out)
    else:
        split(args.target, args.dst, args.dry_run)