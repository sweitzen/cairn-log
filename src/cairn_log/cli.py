"""
cairn-log :: Unified Command-Line Interface (`cairn_log.cli`)
=============================================================

Single top-level CLI entrypoint dispatching all 18 ``cairn`` subcommands across
the 7-layer DAG. Exposes ``iter_cli_command_specs()`` for zero-private-access
documentation drift verification in ``tests/test_architecture.py``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Callable, Sequence

from cairn_log import __version__
from cairn_log.config import CairnConfig, load_config
from cairn_log.pipeline import (
    alignment,
    archive,
    biometrics_log,
    energy_log,
    gpx_excel,
    ingest,
    journal,
    maps,
    story_units,
    synthesize_gpx,
    tagger,
    weather_log,
    workspace,
)

TRIP_OPTIONAL_COMMANDS: frozenset[str] = frozenset({"init", "status", "ingest", "clean-cache"})
AUTO_TRIP_DISABLED_COMMANDS: frozenset[str] = frozenset({"init", "status", "ingest", "clean-cache"})


class TrackingArgumentParser(argparse.ArgumentParser):
    """``ArgumentParser`` subclass recording public ``registered_flags`` without private ``_actions`` inspection."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.registered_flags: list[str] = []
        self.nested_subcommands: dict[str, TrackingArgumentParser] = {}
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def add_argument(self, *args: object, **kwargs: object) -> argparse.Action:
        """Record long and short option strings (including ``BooleanOptionalAction`` ``--no-*`` pairs)."""
        action = super().add_argument(*args, **kwargs)  # type: ignore[arg-type]
        for opt in action.option_strings:
            if opt not in ("-h", "--help") and opt not in self.registered_flags:
                self.registered_flags.append(opt)
        return action

    def add_subparsers(self, **kwargs: object) -> argparse.Action:
        """Default nested subparsers to ``TrackingArgumentParser`` and propagate ``--config`` / ``--trip``."""
        kwargs.setdefault("parser_class", TrackingArgumentParser)
        sub_action = super().add_subparsers(**kwargs)  # type: ignore[arg-type]
        orig_add_parser = sub_action.add_parser

        def _tracked_add_parser(name: str, **p_kwargs: object) -> TrackingArgumentParser:
            """Create and record a child ``TrackingArgumentParser`` inheriting suppressed global selectors."""
            child = orig_add_parser(name, **p_kwargs)  # type: ignore[arg-type]
            if isinstance(child, TrackingArgumentParser):
                if "--config" not in child.registered_flags:
                    child.add_argument(
                        "--config",
                        type=Path,
                        default=argparse.SUPPRESS,
                        help="Override root project config.yml path.",
                    )
                if "--trip" not in child.registered_flags:
                    child.add_argument(
                        "--trip",
                        default=argparse.SUPPRESS,
                        help="Active trip slug or directory path.",
                    )
                self.nested_subcommands[name] = child
            return child  # type: ignore[return-value]

        sub_action.add_parser = _tracked_add_parser  # type: ignore[method-assign]
        return sub_action


@dataclass(frozen=True)
class CliCommandSpec:
    """Public metadata for one top-level (or nested) CLI command and its registered option strings."""

    name: str
    flags: tuple[str, ...]
    require_trip: bool
    nested: tuple[CliCommandSpec, ...] = ()


HandlerFn = Callable[[argparse.Namespace, CairnConfig], int]


def build_cli_parser() -> tuple[TrackingArgumentParser, dict[str, HandlerFn]]:
    """Construct the top-level ``cairn`` CLI parser and dispatch table."""
    parser = TrackingArgumentParser(
        prog="cairn",
        description="cairn-log — Multi-trip backcountry telemetry, map, and static journal pipeline.",
    )
    parser.add_argument("--version", action="version", version=f"cairn-log {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="Override root project config.yml path.")
    parser.add_argument("--trip", default=None, help="Active trip slug under trips/<slug>/ or explicit trip directory path.")

    sub = parser.add_subparsers(dest="command", metavar="<command>")
    handlers: dict[str, HandlerFn] = {}

    def _reg(
        name: str,
        help_text: str,
        configure_fn: Callable[[argparse.ArgumentParser], None],
        handler_fn: HandlerFn,
    ) -> None:
        """Register a top-level ``cairn`` subcommand and its handler function."""
        sub_p = sub.add_parser(name, help=help_text, description=help_text)
        configure_fn(sub_p)
        handlers[name] = handler_fn

    _reg("init", "Bootstrap a new trip workspace under trips/<slug>/ and starter shared/*.yml templates.", workspace.add_init_arguments, workspace.run_init)
    _reg("status", "Inspect shared/telemetry.sqlite and all trip workspaces.", workspace.add_status_arguments, workspace.run_status)
    _reg("ingest", "Import Govee, Google Fit, Garmin FIT, and LibreView files into shared/telemetry.sqlite.", ingest.add_cli_arguments, ingest.run)
    _reg("archive", "Snapshot standalone weather/biometrics CSV slices, energy/resolved_energy.yml, and trip.lock.yml.", archive.add_cli_arguments, archive.run)
    _reg("synth", "Synthesize daily GPX 1.1 tracks from geotagged photos, Google Timeline, and ORS/3DEP.", synthesize_gpx.add_cli_arguments, synthesize_gpx.run)
    _reg("check", "Diagnose photo-vs-GPX clock skew, spatial alignment error, and outliers.", alignment.add_cli_arguments, alignment.run)
    _reg("excel", "Build formatted multi-day GPX & telemetry Excel workbook (and optionally upload to Google Sheets).", gpx_excel.add_cli_arguments, gpx_excel.run)
    _reg("weather", "Analyze dual/single thermo-hygrometer psychrometrics and tent microclimates.", weather_log.add_cli_arguments, weather_log.run)
    _reg("biometrics", "Analyze multi-source steps, terrain-grade stride, HR, sleep, and LibreView CGM.", biometrics_log.add_cli_arguments, biometrics_log.run)
    _reg("energy", "Model Looney LCDA metabolic energy expenditure, pack mass, scenarios, and sweeps.", energy_log.add_cli_arguments, energy_log.run)
    _reg("units", "Segment trip days into 4-10 item Story Units, contact sheets, and manifest.md packages.", story_units.add_units_arguments, story_units.run_units)
    _reg("sync-splits", "Re-index Story Unit manifests and contact sheets after manual folder splits/culls.", story_units.add_sync_splits_arguments, story_units.run_sync_splits)
    _reg("bundle", "Concatenate unit description or summary Markdown files into a single review bundle.", story_units.add_bundle_arguments, story_units.run_bundle)
    _reg("unbundle", "Unpack a single-file Markdown review bundle back into descriptions/.", story_units.add_unbundle_arguments, story_units.run_unbundle)
    _reg("tag", "Validate narratives and batch-embed XMP/IPTC/EXIF/QuickTime metadata via ExifTool.", tagger.add_cli_arguments, tagger.run)
    _reg("maps", "Render annotated USGS/Esri/OpenTopoMap topographic map cards and optional onX GPX files.", maps.add_cli_arguments, maps.run)
    _reg("journal", "Compile interactive static HTML + EXIF-stripped WebP trip journal under output/_journal/.", journal.add_cli_arguments, journal.run)
    _reg("clean-cache", "Purge cached basemap tiles, USGS 3DEP DEM grids, GNIS features, and ORS routes.", workspace.add_clean_cache_arguments, workspace.run_clean_cache)

    return parser, handlers


def iter_cli_command_specs() -> tuple[tuple[str, ...], list[CliCommandSpec]]:
    """Return ``(global_flags, subcommand_specs)`` and validate ``format_help()`` across every parser."""
    parser, _ = build_cli_parser()
    parser.format_help()
    specs: list[CliCommandSpec] = []
    for name, sub_p in parser.nested_subcommands.items():
        sub_p.format_help()
        nested_specs_list: list[CliCommandSpec] = []
        for n_name, n_p in sub_p.nested_subcommands.items():
            n_p.format_help()
            nested_specs_list.append(
                CliCommandSpec(
                    name=f"{name} {n_name}",
                    flags=tuple(n_p.registered_flags),
                    require_trip=True,
                )
            )
        specs.append(
            CliCommandSpec(
                name=name,
                flags=tuple(sub_p.registered_flags),
                require_trip=name not in TRIP_OPTIONAL_COMMANDS,
                nested=tuple(nested_specs_list),
            )
        )
    return tuple(parser.registered_flags), specs


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``argv``, load 3-tier ``CairnConfig``, and dispatch the selected subcommand."""
    parser, handlers = build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cmd = getattr(args, "command", None)
    if not cmd:
        parser.print_help()
        return 0

    require_trip = cmd not in TRIP_OPTIONAL_COMMANDS
    allow_auto_trip = (cmd not in AUTO_TRIP_DISABLED_COMMANDS) or bool(getattr(args, "trip", None))
    try:
        cfg = load_config(
            getattr(args, "config", None),
            trip=getattr(args, "trip", None),
            allow_auto_trip=allow_auto_trip,
            require_trip=require_trip,
        )
        return int(handlers[cmd](args, cfg))
    except (
        FileNotFoundError,
        FileExistsError,
        PermissionError,
        ImportError,
        KeyError,
        ValueError,
        TypeError,
        OverflowError,
        RuntimeError,
        OSError,
    ) as exc:
        msg = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
        print(f"cairn {cmd}: error: {msg}", file=sys.stderr)
        return 2
