"""Create a local-database user from the command line.

The trusted way to create the first operator: registration over HTTP never
grants groups unless an operator is the one asking. Run it inside the landing
pod, for example:

    kubectl exec -it deploy/sus-landing -n sus -- \\
        python -m app.create_user alice --groups admins

The password is read from the terminal, or from ``SUS_NEW_USER_PASSWORD``
when there is no terminal.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from .config import create_identity_provider, load_config
from .identity import LocalDatabaseProvider


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.create_user", description=__doc__.split("\n")[0])
    parser.add_argument("username")
    parser.add_argument("--display-name", default=None)
    parser.add_argument(
        "--groups", default="",
        help="comma-separated groups, e.g. the operator group; omit for an ordinary user",
    )
    args = parser.parse_args(argv)

    provider = create_identity_provider(load_config())
    if not isinstance(provider, LocalDatabaseProvider):
        print("This instance does not use the local-database identity provider.", file=sys.stderr)
        return 2

    password = os.environ.get("SUS_NEW_USER_PASSWORD") or ""
    if not password and sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Again: "):
            print("The passwords do not match.", file=sys.stderr)
            return 1
    if not password:
        print("No password given (type one, or set SUS_NEW_USER_PASSWORD).", file=sys.stderr)
        return 1

    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
    try:
        identity = provider.create_user(
            args.username, password, args.display_name or args.username, groups
        )
    except Exception as exc:
        print(f"Could not create the user: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"Created {args.username} (groups: {', '.join(identity.groups)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
