"""Create synthetic-only Compose directories and credentials outside the checkout."""

import argparse
import base64
import os
import secrets
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[1]
KEY_FILES = ("object-key", "ledger-key", "backup-key")


def private_file(path: Path, text: str) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write((text + "\n").encode())


def create_settings(home: Path, port: int, restore_target: bool) -> Path:
    if home.is_relative_to(CHECKOUT):
        raise ValueError("Choose a local settings directory outside the checkout.")
    if not 1024 <= port <= 65535:
        raise ValueError("Choose a loopback port from 1024 through 65535.")
    if any(c in home.as_posix() for c in ("\n", "\r", "'")):
        raise ValueError("Unsupported character in the settings directory.")

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = home / ("restore.env" if restore_target else "compose.env")
    if settings.exists():
        raise FileExistsError("Settings already exist. Use the existing file.")

    secret_dir = home / "secrets"
    ledger_dir = home / "ledger"
    head_dir = home / "ledger-head"
    backup_dir = home / "backups"
    if restore_target:
        required = (home / "compose.env", ledger_dir, head_dir, backup_dir)
        if not all(path.exists() for path in required):
            raise ValueError("Initialize the original profile before adding a restore target.")
    else:
        secret_dir.mkdir(mode=0o700)
        ledger_dir.mkdir(mode=0o700)
        head_dir.mkdir(mode=0o700)
        backup_dir.mkdir(mode=0o700)
        password = secrets.token_urlsafe(36)
        private_file(secret_dir / "database-password", password)
        private_file(secret_dir / "database-admin-password", secrets.token_urlsafe(36))
        private_file(
            secret_dir / "database-url", f"postgresql://insole:{password}@db/personal_health"
        )
        private_file(secret_dir / "owner-token", secrets.token_urlsafe(48))
        for filename in KEY_FILES:
            private_file(
                secret_dir / filename, base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
            )

    data_dir = home / ("restored" if restore_target else "active")
    data_dir.mkdir(mode=0o700)
    (data_dir / "database").mkdir(mode=0o700)
    (data_dir / "objects").mkdir(mode=0o700)
    values = {
        "PHI_DATA_ROOT": data_dir.as_posix(),
        "PHI_LEDGER_ROOT": ledger_dir.as_posix(),
        "PHI_LEDGER_HEAD_ROOT": head_dir.as_posix(),
        "PHI_SECRET_ROOT": secret_dir.as_posix(),
        "PHI_BACKUP_ROOT": backup_dir.as_posix(),
        "PHI_PORT": str(port),
    }
    if hasattr(os, "getuid"):
        values["PHI_UID"], values["PHI_GID"] = str(os.getuid()), str(os.getgid())
    private_file(settings, "\n".join(f"{key}='{value}'" for key, value in values.items()))
    return settings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--restore-target", action="store_true")
    args = parser.parse_args()
    try:
        print(create_settings(args.home.resolve(), args.port, args.restore_target))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
