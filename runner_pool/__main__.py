"""Command line for the controller."""

import argparse
import logging
import os
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from .config import load
from .controller import Controller
from .github import APIError, GitHub


def main(argv=None):
    parser = argparse.ArgumentParser(description="Provision ephemeral GitHub Actions runners across Linux hosts.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("validate", "validate controller settings"), ("run", "reconcile the configured runner pool")):
        subcommand = commands.add_parser(name, help=help_text)
        subcommand.add_argument("config", type=Path)
    run = commands.choices["run"]
    run.add_argument("--apply", action="store_true", help="allow creation and removal of runners")
    run.add_argument("--once", action="store_true", help="exit after one reconciliation")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        config = load(args.config)
        if args.command == "validate":
            print(f"Valid configuration: {len(config.profiles)} profiles, {len(config.hosts)} hosts")
            return 0
        token_file = os.environ.get("GITHUB_TOKEN_FILE")
        token = Path(token_file).read_text().strip() if token_file else os.environ.get("GITHUB_TOKEN", "")
        if not token or any(char.isspace() for char in token):
            raise ValueError("Set GITHUB_TOKEN_FILE or GITHUB_TOKEN")
        controller = Controller(config, GitHub(config, token), apply=args.apply)
        interval = config.poll_seconds
        with controller.store.lock() if args.apply else nullcontext():
            while True:
                try:
                    controller.tick()
                    if args.once:
                        return 0
                    interval = config.poll_seconds
                except APIError as error:
                    logging.warning("%s", error)
                    if args.once:
                        return 1
                    interval = max(config.poll_seconds, min(interval * 2, 900), error.wait)
                except RuntimeError as error:
                    logging.warning("%s", error)
                    if args.once:
                        return 1
                    interval = max(config.poll_seconds, min(interval * 2, 900))
                time.sleep(interval)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f"runner-pool: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
