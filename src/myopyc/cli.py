"""Command line entry point.

Subcommands::

    myopyc                       # GUI with no devices (add via --simulate/--ble)
    myopyc gui --simulate 2
    myopyc gui --ble D2:3B:85:94:32:8E=Left
    myopyc devices               # scan, pick armband(s) from a list, stream
    myopyc record --seconds 10 --simulate 2
    myopyc inspect <session-dir>
    myopyc sessions
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from myopyc import __version__
from myopyc.config import load_config

if TYPE_CHECKING:
    from myopyc.recorder.markers import Marker, MarkerSpec


def _parse_ble(value: str) -> tuple[str, str]:
    """argparse converter for one ``--ble MAC=LABEL`` value."""

    if "=" not in value:
        raise argparse.ArgumentTypeError(
            f"--ble expects MAC=label (got {value!r}); MAC addresses contain ':' so use '='"
        )
    mac, label = value.split("=", 1)
    if not mac.strip() or not label.strip():
        raise argparse.ArgumentTypeError(f"invalid --ble value: {value!r}")
    return mac.strip(), label.strip()


def _add_simulate(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--simulate",
        type=int,
        nargs="?",
        const=1,
        default=0,
        metavar="N",
        help="number of simulated armbands (0-2, default: 0; bare flag = 1)",
    )


def _add_ble(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ble",
        action="append",
        type=_parse_ble,
        metavar="MAC=LABEL",
        help="connect a real Myo (repeatable, max two)",
    )


def _add_common(parser: argparse.ArgumentParser) -> None:
    _add_simulate(parser)
    _add_ble(parser)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="session output directory (default: XDG data dir)",
    )
    parser.add_argument(
        "--flush-interval",
        type=float,
        default=None,
        help="seconds between RAM-to-disk chunk flushes",
    )
    _add_debug(parser, suppress=True)


def _add_debug(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    parser.add_argument(
        "--debug",
        action="store_true",
        # SUPPRESS keeps a subparser from resetting a top-level --debug.
        default=argparse.SUPPRESS if suppress else False,
        help="verbose logging",
    )


def _setup_logging(debug: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


def _cmd_gui(args: argparse.Namespace) -> int:
    from myopyc.app import run_gui

    config = load_config()
    if args.flush_interval is not None:
        config.recorder.flush_interval_s = args.flush_interval
    try:
        return run_gui(
            config,
            simulate=args.simulate,
            ble_devices=args.ble,
            output_dir=args.output_dir,
        )
    except KeyboardInterrupt:
        return 130


def _cmd_devices(args: argparse.Namespace) -> int:
    """Scan, show a numbered list, connect the pick(s) and persist bindings."""
    from myopyc.devices.manager import DeviceManager

    config = load_config()
    picked = _interactive_device_picker(config)
    if not picked:
        return 2
    manager = DeviceManager()
    for mac, label in picked:
        manager.add_ble(mac, label)
        config.add_or_update_binding(mac, label, slot=len(config.devices))
        print(f"connected {label} ({mac})", flush=True)
    try:
        from myopyc.config import save_config

        save_config(config)
        print("bindings saved", flush=True)
    except OSError:
        logging.exception("could not persist device bindings")
    # Keep streaming until Ctrl-C so the user can verify the armbands work.
    print("streaming until Ctrl-C…", flush=True)
    try:
        manager.start_all()
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print()
    finally:
        manager.stop_all()
    return 0


def _interactive_device_picker(config) -> list[tuple[str, str]] | None:
    """Scan for armbands and prompt for a numbered-list pick on the terminal."""
    import asyncio

    from myopyc.devices.discovery import discover_myos, release_bluez_connection
    from myopyc.devices.manager import MAX_DEVICES

    print("scanning for Myo armbands…", flush=True)
    from myopyc.devices.discovery import merge_saved_bindings

    found = merge_saved_bindings(
        asyncio.run(discover_myos()),
        {b.mac: b.label for b in config.devices},
    )
    if not found:
        print(
            "no Myo armbands found. Wake the armband (move it around) "
            "and try again, or pass --ble MAC:LABEL.",
            file=sys.stderr,
        )
        return None
    print("available Myo armbands:", flush=True)
    for index, entry in enumerate(found, start=1):
        binding = config.binding_for_mac(entry.mac)
        bound = f", saved as {binding.label}" if binding else ""
        if entry.connected:
            state = "OS-connected"
        elif entry.remembered:
            state = "remembered (wake it to connect)"
        else:
            state = "advertising"
        print(f"  [{index}] {entry.name}  {entry.mac}  ({state}{bound})", flush=True)
    while True:
        try:
            raw = input("pick armband(s), e.g. '1' or '1 2' (empty = cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not raw:
            return None
        try:
            picks = [found[int(token) - 1] for token in raw.split()]
        except (ValueError, IndexError):
            print("invalid selection; enter numbers between 1 and", len(found), flush=True)
            continue
        if len(picks) > MAX_DEVICES:
            print(
                "you can select at most",
                MAX_DEVICES,
                "armbands; pick again.",
                flush=True,
            )
            continue
        devices: list[tuple[str, str]] = []
        for entry in picks:
            if entry.connected:
                asyncio.run(release_bluez_connection(entry.mac))
                time.sleep(2.0)
            binding = config.binding_for_mac(entry.mac)
            label = binding.label if binding else ("Left", "Right")[len(devices)]
            devices.append((entry.mac, label))
        return devices


def _discover_ble_devices(config) -> list[tuple[str, str]]:
    """Probe for Myo armbands; release OS-held connections so we can connect.

    Used when neither ``--simulate`` nor ``--ble`` is given so a plain
    ``myopyc record`` streams from whatever armband is reachable. Saved
    bindings supply labels; unbound armbands get Left/Right. Only the first
    MAX_DEVICES armbands connect; extras are skipped with a notice.
    """
    import asyncio

    from myopyc.devices.discovery import discover_myos, release_bluez_connection
    from myopyc.devices.manager import MAX_DEVICES

    found = asyncio.run(discover_myos())
    if len(found) > MAX_DEVICES:
        # Cap before the release/sleep side effects below: add_ble would
        # otherwise raise after those side effects had already run.
        print(
            f"skipping {len(found) - MAX_DEVICES} of {len(found)} discovered"
            f" armbands (at most {MAX_DEVICES} armbands can stream at once)",
            file=sys.stderr,
        )
        found = found[:MAX_DEVICES]
    devices: list[tuple[str, str]] = []
    for index, entry in enumerate(found):
        if entry.connected:
            asyncio.run(release_bluez_connection(entry.mac))
            time.sleep(2.0)
        binding = config.binding_for_mac(entry.mac)
        label = binding.label if binding else ("Left", "Right")[index % 2]
        devices.append((entry.mac, label))
    return devices


def _load_marker_specs(path: Path | None) -> list[MarkerSpec]:
    """Load and validate the ``--marker-file`` specs; exit on bad input."""

    if path is None:
        return []
    from myopyc.recorder.markers import load_marker_file

    try:
        specs = load_marker_file(path)
    except OSError as exc:
        print(f"cannot read marker file {path}: {exc.strerror or exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except ValueError as exc:
        print(f"invalid marker file {path}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if not specs:
        print(f"marker file {path} contains no markers", file=sys.stderr)
        raise SystemExit(2)
    return specs


def _resolve_marker_specs(specs: list[MarkerSpec], t0_ns: int) -> list[Marker]:
    """Turn offset-based specs into absolute-timestamp markers (in order)."""

    from myopyc.recorder.markers import Marker

    markers: list[Marker] = []
    for spec in specs:
        if spec.offset_s is not None:
            t_ns = t0_ns + int(spec.offset_s * 1e9)
        else:
            t_ns = spec.t_ns if spec.t_ns is not None else t0_ns
        markers.append(Marker(label=spec.label, t_ns=t_ns, note=spec.note))
    return markers


def _cmd_record(args: argparse.Namespace) -> int:
    from myopyc.devices.manager import MAX_DEVICES, DeviceManager
    from myopyc.recorder.reader import SessionReader
    from myopyc.recorder.writer import SessionRecorder

    marker_specs = _load_marker_specs(args.marker_file)

    config = load_config()
    output_dir = args.output_dir or config.recorder.output_dir
    flush_interval = (
        args.flush_interval if args.flush_interval is not None else config.recorder.flush_interval_s
    )

    manager = DeviceManager()
    ble: list[tuple[str, str]] | None = args.ble
    if not args.simulate and not ble and sys.stdin.isatty():
        # Plain interactive run: scan and let the user pick from a list.
        ble = _interactive_device_picker(config)
        if ble is None:
            print("no device selected; use --simulate or --ble to skip the picker", file=sys.stderr)
            return 2
    elif not args.simulate and not ble:
        # Non-interactive: auto-connect whatever is reachable.
        ble = _discover_ble_devices(config)
    simulated = min(args.simulate, 2)
    for _ in range(simulated):
        manager.add_simulated()
    ble = ble or []
    capacity = MAX_DEVICES - simulated
    if len(ble) > capacity:
        print(
            f"skipping {len(ble) - capacity} of {len(ble)} armbands"
            f" (at most {MAX_DEVICES} armbands can stream at once)",
            file=sys.stderr,
        )
        ble = ble[:capacity]
    for mac, label in ble:
        manager.add_ble(mac, label)
    if not manager.keys:
        print("nothing to record: pass --simulate or --ble", file=sys.stderr)
        return 2

    recorder = SessionRecorder(
        output_dir,
        manager.meta(),
        flush_interval_s=flush_interval,
        max_ram_bytes=config.recorder.max_ram_bytes,
        session_name=args.session_name,
    )
    if args.max_seconds <= 0:
        print("--max-seconds must be a positive number of seconds", file=sys.stderr)
        return 2

    manager.subscribe(recorder.add)
    recorder.start()
    # Recording has started: anchor offset-based markers to the true start on
    # the same host-monotonic clock the streams use for ``t_ns``.
    for marker in _resolve_marker_specs(marker_specs, time.monotonic_ns()):
        recorder.add_marker(marker)
    print(f"recording {args.max_seconds:g}s to {recorder.session_dir}", flush=True)
    manager.start_all()

    deadline = time.monotonic() + args.max_seconds
    try:
        while time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))
            stats = recorder.stats()
            print(
                f"  samples={stats['received_samples']} "
                f"buffered={stats['buffered_bytes']}B "
                f"dropped={stats['dropped_samples']} "
                f"chunks={stats['chunks_written']}",
                flush=True,
            )
    finally:
        manager.stop_all()
        session_dir = recorder.stop()

    print(json.dumps(SessionReader(session_dir).summary(), indent=2))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    from myopyc.recorder.reader import SessionReader

    reader = SessionReader(args.session)

    if args.json:
        # Machine-readable mode: emit exactly one JSON object and suppress all
        # human/text prints so the output is safe to pipe into jq or a parser.
        repair_dict = reader.repair().as_dict() if args.repair else None
        payload = reader.summary()
        if repair_dict is not None:
            payload["repair"] = repair_dict
        if args.arrays:
            arrays: dict[str, dict[str, object]] = {}
            data = reader.load()
            for key, device in data.devices.items():
                for kind, stream in device.streams.items():
                    arrays[f"{key}/{kind.value}"] = {
                        "shape": list(stream.samples.shape),
                        "dtype": str(stream.samples.dtype),
                    }
            payload["arrays"] = arrays
        print(json.dumps(payload, indent=2))
        return 0

    if args.repair:
        report = reader.repair()
        print(json.dumps({"repair": report.as_dict()}, indent=2))
    print(json.dumps(reader.summary(), indent=2))
    if args.arrays:
        data = reader.load()
        for key, device in data.devices.items():
            for kind, stream in device.streams.items():
                print(
                    f"{key}/{kind.value}: shape={stream.samples.shape} dtype={stream.samples.dtype}"
                )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    from myopyc.recorder.export import export_session

    out = args.output or args.session.with_name(args.session.name + "-export")
    try:
        written = export_session(args.session, out, args.format)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for path in written:
        print(path)
    return 0


def _cmd_sessions(args: argparse.Namespace) -> int:
    from myopyc.recorder.reader import find_sessions

    config = load_config()
    root = Path(args.output_dir or config.recorder.output_dir).expanduser()
    sessions = find_sessions(root)
    if not sessions:
        print(f"no sessions under {root}")
        return 0
    for session in sessions:
        print(session)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="myopyc", description=__doc__)
    parser.add_argument("--version", action="version", version=f"myopyc {__version__}")
    # Hoisted so GUI-only flags can appear before the (defaulted) gui subcommand.
    _add_simulate(parser)
    _add_ble(parser)
    _add_debug(parser)
    sub = parser.add_subparsers(dest="command")

    gui = sub.add_parser("gui", help="launch the desktop application")
    _add_common(gui)
    gui.set_defaults(func=_cmd_gui)

    record = sub.add_parser("record", help="headless recording run")
    _add_common(record)
    record.add_argument(
        "--max-seconds",
        "--seconds",
        dest="max_seconds",
        type=float,
        default=10.0,
        help="maximum recording duration in seconds (default: 10)",
    )
    record.add_argument("--session-name", default=None, help="suffix for the session folder")
    record.add_argument(
        "--marker-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="JSONL file of markers to write into the session manifest "
        '(one JSON object per line: {"label": str, "offset_s": seconds | '
        '"t_ns": nanoseconds, "note": str?})',
    )
    record.set_defaults(func=_cmd_record)

    inspect = sub.add_parser("inspect", help="summarise a recorded session")
    inspect.add_argument("session", type=Path)
    inspect.add_argument("--arrays", action="store_true", help="also show array shapes/dtypes")
    inspect.add_argument(
        "--json",
        action="store_true",
        help="emit a single machine-readable JSON object (no human text); "
        "combines with --repair and --arrays into the same object",
    )
    inspect.add_argument(
        "--repair",
        action="store_true",
        help="reconcile chunks against the manifest before inspecting "
        "(recover a crash-interrupted session)",
    )
    _add_debug(inspect, suppress=True)
    inspect.set_defaults(func=_cmd_inspect)

    export = sub.add_parser("export", help="export a recorded session for analysis")
    export.add_argument("session", type=Path, help="path to the session directory")
    export.add_argument(
        "--format",
        default="csv",
        choices=("csv", "npz", "zip"),
        help="export format (default: csv)",
    )
    export.add_argument(
        "--output",
        type=Path,
        default=None,
        help="output directory (csv) or archive file (npz/zip); default: <session>-export",
    )
    _add_debug(export, suppress=True)
    export.set_defaults(func=_cmd_export)

    sessions = sub.add_parser("sessions", help="list recorded sessions")
    sessions.add_argument("--output-dir", type=Path, default=None)
    _add_debug(sessions, suppress=True)
    sessions.set_defaults(func=_cmd_sessions)

    devices = sub.add_parser("devices", help="scan for Myo armbands and save bindings for a pick")
    _add_debug(devices, suppress=True)
    devices.set_defaults(func=_cmd_devices)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw = sys.argv[1:] if argv is None else list(argv)
    # Lenient first pass so GUI-only flags don't abort before the no-subcommand
    # reparse below; the strict reparse still rejects unknown arguments.
    args, _unknown = parser.parse_known_args(raw)
    if getattr(args, "func", None) is None:
        # Default to the GUI; devices come from --simulate/--ble or saved bindings.
        args = parser.parse_args(["gui", *raw])
    else:
        args = parser.parse_args(raw)
    _setup_logging(getattr(args, "debug", False))
    return int(args.func(args))
