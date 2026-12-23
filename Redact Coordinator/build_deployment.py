"""Prepare a fresh, separate coordinator Function deployment directory."""

import argparse
import shutil
from pathlib import Path


PROJECT = Path(__file__).resolve().parent
FILES = ("function_app.py", "coordinator_storage.py", "worker_identity.py", "signing_keys.py",
         "jwks_fetcher.py", "admission_settings.py", "replay_guard.py", "admission_identity.py",
         "host.json", "requirements.txt")


def build(destination):
    destination = Path(destination)
    sources = [PROJECT / name for name in FILES]
    for source in sources:
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"Required source is missing or is a link: {source.name}")
    destination.mkdir(parents=True, exist_ok=False)
    for source in sources:
        shutil.copyfile(source, destination / source.name)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", help="New deployment directory")
    args = parser.parse_args()
    print(f"Prepared coordinator deployment: {build(args.destination)}")
