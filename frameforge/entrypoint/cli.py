"""``ff``: argparse surface generated from the verb registry, plus the interactive
``setup`` flow mounted by hand."""

import argparse
import dataclasses
import json
import sys

from .node import Node
from .verbs import VERBS


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ff", description="frameforge node control")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    for spec in VERBS.values():
        if not spec.cli:
            continue
        command = sub.add_parser(spec.name, help=spec.help)
        for arg in spec.args:
            flag = ("-" if len(arg.name) == 1 else "--") + arg.name
            if arg.flag:
                command.add_argument(flag, dest=arg.name, action="store_true", help=arg.help)
            else:
                command.add_argument(flag, dest=arg.name, type=arg.type,
                                     default=arg.default, help=arg.help)

    setup = sub.add_parser("setup", help="desk: configure a fresh box; rack: assign cameras")
    setup.add_argument("--mode", choices=("desk", "rack"), default="desk")
    setup.add_argument("--yes", action="store_true", help="skip confirmations")
    setup.add_argument("--cli", action="store_true", help="use terminal prompt instead of web UI (rack mode)")
    setup.add_argument("--port", type=int, default=8081, help="web UI port (rack mode)")
    setup.add_argument("--mock", action="store_true", help="use synthetic mock cameras (rack web UI)")

    calibrate = sub.add_parser("calibrate", help="launch low-latency web UI for lens calibration")
    calibrate.add_argument("--port", type=int, default=8081)
    calibrate.add_argument("--bind", default="0.0.0.0")
    calibrate.add_argument("--camera", default="", help="initial camera id or serial (e.g. cam_01)")
    calibrate.add_argument("--mock", action="store_true", help="use synthetic mock cameras")

    serve = sub.add_parser("serve", help="management server for the hub (ff-serve.service)")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--bind", default="0.0.0.0")
    return parser


def _plain(value):
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _render(value, indent: int = 0) -> None:
    pad = "   " * indent
    value = _plain(value)
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                print(f"{pad}{key}:")
                _render(item, indent + 1)
            else:
                print(f"{pad}{key}: {item}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and not any(isinstance(v, (dict, list)) for v in item.values()):
                print(pad + "  ".join(f"{k}={v}" for k, v in item.items()))
            else:
                _render(item, indent)
    else:
        print(f"{pad}{value}")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "serve":
        from ..core.logging_setup import setup_logging
        from .server import serve

        setup_logging()
        serve(port=args.port, bind=args.bind)
        return 0

    if args.command == "calibrate":
        try:
            from ..calibration.web import run_web_ui
        except ImportError as err:
            print(f"calibration web UI requires opencv-python (`uv sync --extra tools`): {err}", file=sys.stderr)
            return 1
        initial = f"/calibrate?camera={args.camera}" if args.camera else "/calibrate"
        try:
            run_web_ui(initial_path=initial, port=args.port, bind=args.bind, mock=args.mock)
        except RuntimeError as err:
            print(f"error: {err}", file=sys.stderr)
            return 1
        return 0

    node = Node()
    if args.command == "setup":
        if args.mode == "rack" and not args.cli and not args.yes:
            try:
                from ..calibration.web import CLI_FALLBACK, run_web_ui
            except ImportError as err:
                print(f"web UI unavailable ({err}); falling back to CLI prompt", file=sys.stderr)
                outcome = node.setup(mode=args.mode, yes=args.yes)
            else:
                try:
                    saved = run_web_ui(
                        initial_path="/setup",
                        port=args.port,
                        mock=args.mock,
                        allow_cli_fallback=True,
                    )
                except RuntimeError as err:
                    print(f"error: {err}", file=sys.stderr)
                    return 1
                if saved == CLI_FALLBACK:
                    outcome = node.setup(mode=args.mode, yes=args.yes)
                else:
                    if saved:
                        print(f"saved {len(saved)} camera(s); apply with `ff start` or `ff restart`")
                    return 0
        else:
            outcome = node.setup(mode=args.mode, yes=args.yes)
    else:
        spec = VERBS[args.command]
        outcome = getattr(node, spec.name)(**{arg.name: getattr(args, arg.name) for arg in spec.args})
        if spec.streams:
            try:
                for line in outcome:
                    print(line, flush=True)
            except KeyboardInterrupt:
                pass
            return 0

    if args.json:
        print(json.dumps(_plain(outcome), indent=1))
    else:
        _render(outcome)
    return 0 if getattr(outcome, "ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
