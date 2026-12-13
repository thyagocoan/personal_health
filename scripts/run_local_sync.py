"""Set up and run the private Personal Health sync companion on Windows."""

import argparse
import json
import os
from pathlib import Path

import uvicorn

from src.api.local_sync import (
    DEFAULT_STORAGE,
    LOCAL_PORT,
    STORAGE_BACKENDS,
    create_app,
    create_profile,
    local_path,
    renew_certificates,
    replace_token,
    upload_url,
)

CHECKOUT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PersonalHealthSync"


STORAGE_HELP = (
    "Where the receiver and dashboard keep data: sqlite (default) or postgres, the local "
    "PostgreSQL set up with scripts.local_storage"
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument(
        "--storage", choices=STORAGE_BACKENDS, default=DEFAULT_STORAGE, help=STORAGE_HELP
    )
    # Also accepted after the command (`dashboard --storage postgres`), as the sign-in tasks
    # pass it; SUPPRESS keeps a value given before the command.
    storage = argparse.ArgumentParser(add_help=False)
    storage.add_argument(
        "--storage", choices=STORAGE_BACKENDS, default=argparse.SUPPRESS, help=STORAGE_HELP
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup")
    setup.add_argument("--bind", required=True, help="Private IPv4 address and prefix length")
    setup.add_argument("--port", type=int, default=8743)
    commands.add_parser("serve", parents=[storage], help="Start the HTTPS upload receiver")
    commands.add_parser("dashboard", parents=[storage], help="Start the loopback owner interface")
    rotate = commands.add_parser("rotate", help="Replace and revoke the upload token")
    rotate.add_argument("token", choices=["upload-token"])
    commands.add_parser(
        "renew-cert", help="Issue a new certificate authority and receiver certificate"
    )
    args = parser.parse_args()
    try:
        home = local_path(args.home, CHECKOUT)
        if args.command == "setup":
            config = create_profile(home, args.bind, args.port)
            print(f"Upload URL {upload_url(config)}")
            print(f"Profile directory {home}")
            return
        if args.command == "renew-cert":
            expires = renew_certificates(home)
            print(f"Certificate renewed. It expires {expires}.")
            print("Restart the HTTPS receiver, then install and trust the new sync-ca.cer on")
            print("each device. The previous files were kept with a .previous suffix.")
            return
        config = json.loads((home / "profile.json").read_text(encoding="utf-8"))
        if args.command == "rotate":
            replace_token(home, args.token)
            print("Token rotated. Reopen its file for the new value.")
            return
        owner = args.command == "dashboard"
        tls = (
            {}
            if owner
            else {
                "ssl_certfile": str(home / "server.pem"),
                "ssl_keyfile": str(home / "server-key.pem"),
            }
        )
        uvicorn.run(
            create_app(home, config, owner=owner, storage=args.storage),
            host="127.0.0.1" if owner else config["bind"],
            port=LOCAL_PORT if owner else config["port"],
            access_log=False,
            proxy_headers=False,
            server_header=False,
            limit_concurrency=12,
            **tls,
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
