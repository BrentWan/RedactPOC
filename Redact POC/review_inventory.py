import argparse
import json
import os
from pathlib import Path
import sys


MAX_ENTRIES = 1000


def inventory(root: Path, excluded_folders: list[str], limit: int = MAX_ENTRIES) -> dict:
    if root.is_symlink() or os.path.isjunction(root):
        raise ValueError("The source folder must not be a symbolic link or junction.")
    if not root.is_dir():
        raise ValueError("The source folder does not exist or is not a directory.")
    if not excluded_folders:
        raise ValueError("Specify at least one exact folder name to flag.")
    for name in excluded_folders:
        if not name.strip() or name in (".", "..") or "/" in name or "\\" in name:
            raise ValueError("Each rule must be a single, non-empty folder name.")

    rules = {name.casefold(): name for name in excluded_folders}
    records = []
    pending = [(root, None)]
    while pending:
        directory, inherited_match = pending.pop()
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name.casefold())
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink() or os.path.isjunction(path):
                raise ValueError(f"Links and junctions are not supported: {path.relative_to(root)}")
            is_directory = entry.is_dir(follow_symlinks=False)
            if not is_directory and not entry.is_file(follow_symlinks=False):
                raise ValueError(f"Unsupported filesystem entry: {path.relative_to(root)}")
            match = inherited_match
            if is_directory and match is None:
                match = rules.get(entry.name.casefold())
            records.append({
                "path": str(path.relative_to(root)),
                "type": "folder" if is_directory else "file",
                "decision": "review_exclusion" if match else "review_required",
                "reason": (
                    f"Exact folder rule matched: {match}"
                    if match else "No folder rule matched; not approved for sharing."
                ),
            })
            if len(records) > limit:
                raise ValueError(f"POC limit exceeded ({limit} entries); no report produced.")
            if is_directory:
                pending.append((path, match))

    records.sort(key=lambda record: record["path"].casefold())
    return {
        "notice": "Proposals only. Nothing is approved for sharing or changed.",
        "summary": {
            "folders": sum(record["type"] == "folder" for record in records),
            "files": sum(record["type"] == "file" for record in records),
            "review_exclusion": sum(record["decision"] == "review_exclusion" for record in records),
            "review_required": sum(record["decision"] == "review_required" for record in records),
        },
        "records": records,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Review-only inventory of a small synthetic sample; no file content is read."
    )
    parser.add_argument("source", type=Path, help="Folder containing the synthetic sample")
    parser.add_argument(
        "--flag-folder", action="append", required=True, metavar="NAME",
        help="Exact folder name to propose for exclusion; may be supplied more than once",
    )
    args = parser.parse_args()
    try:
        report = inventory(args.source, args.flag_folder)
    except (OSError, ValueError) as error:
        print(f"Inventory failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
