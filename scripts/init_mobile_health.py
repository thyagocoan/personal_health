"""Create an empty container profile with independently generated credentials."""

import argparse
import os
import secrets
import shutil
from pathlib import Path
from tempfile import mkdtemp


def create_container_profile(home: Path, *, apple_upload: bool) -> None:
    """Build the profile beside its destination and move it into place when it is complete."""
    files = {
        "store-key": secrets.token_bytes(32),
        "mobile-read-token": secrets.token_urlsafe(36).encode("ascii") + b"\n",
    }
    if apple_upload:
        files["upload-token"] = secrets.token_urlsafe(36).encode("ascii") + b"\n"
    if home.exists():
        raise FileExistsError(home)
    # A failure part-way leaves no directory for the next run to refuse.
    staging = Path(mkdtemp(prefix=f".{home.name}-", dir=home.parent))
    try:
        (staging / "data").mkdir(mode=0o700)
        key_dir = staging / "secrets"
        key_dir.mkdir(mode=0o700)
        for name, content in files.items():
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(key_dir / name, flags, 0o600), "wb") as output:
                output.write(content)
        os.rename(staging, home)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory under a private parent")
    parser.add_argument("--apple-upload", action="store_true", help="Enable Apple Health imports")
    args = parser.parse_args()

    home = args.directory.resolve()
    repository = Path(__file__).resolve().parents[1]
    if home.is_relative_to(repository):
        parser.error("Choose a directory outside the repository.")
    try:
        create_container_profile(home, apple_upload=args.apple_upload)
    except FileExistsError:
        parser.error("Choose a new directory. Existing profiles are preserved.")
    except OSError as error:
        parser.exit(1, f"The profile was not created: {error}\n")
    print("Created the container's data and secrets directories. Use the mobile-read-token only in the app.")


if __name__ == "__main__":
    main()
