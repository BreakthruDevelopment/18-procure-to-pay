"""`p2p serve`: the command the deployed image runs."""

from __future__ import annotations

import argparse
import sys

from p2p.core.errors import P2PError
from p2p.serve.server import serve


def add_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `p2p serve` on the root parser."""
    parser = subparsers.add_parser(
        "serve",
        help="Serve the readiness page and the health payload over HTTP (PORT, default 3000).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override the PORT environment variable.",
    )
    parser.set_defaults(handler=_handle_serve)


def _handle_serve(args: argparse.Namespace) -> int:
    try:
        return serve(port=args.port)
    except P2PError as failure:
        print(f"{failure.category.value}: {failure}", file=sys.stderr)
        return 1
