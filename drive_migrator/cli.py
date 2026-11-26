"""Command line: plan (dry run) by default, --execute to migrate, --delete-source to finish."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from googleapiclient.errors import HttpError

from .drive import DriveApi, build_service
from .migrator import MigrationError, Migrator, Plan


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="drive-migrate",
        description="Safely move a Google shared drive into a folder of another shared drive.",
    )
    jobs = p.add_mutually_exclusive_group(required=True)
    jobs.add_argument("--source", help="ID of the shared drive to migrate")
    jobs.add_argument("--batch", type=Path, help="file with one 'SOURCE_ID DEST_PARENT_ID' per line")
    p.add_argument("--dest-parent", help="folder (or shared drive root) to create the new folder in")
    p.add_argument("--admin", required=True, help="Workspace admin the service account acts as")
    p.add_argument("--credentials", required=True, help="service account JSON key file")
    p.add_argument(
        "--skip-member",
        action="append",
        default=[],
        metavar="EMAIL",
        help="member who already has access through the destination (repeatable)",
    )
    p.add_argument(
        "--allow-temp-access",
        action="store_true",
        help="if the admin is not a member of the source, add it as Manager now and remove it at the end",
    )
    p.add_argument("--execute", action="store_true", help="make the changes (default: dry run)")
    p.add_argument(
        "--resume",
        action="store_true",
        help="continue an interrupted run in the destination folder it already created",
    )
    p.add_argument(
        "--delete-source",
        action="store_true",
        help="after a passed verification, delete the empty source (asks you to type its name)",
    )
    p.add_argument("--runs-dir", type=Path, default=Path("runs"), help="where audit files are written")
    return p


def main(argv: list[str] | None = None, api=None, ask: Callable[[str], str] = input) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.source and not args.dest_parent:
        parser.error("--source needs --dest-parent")
    if args.batch and args.dest_parent:
        parser.error("--dest-parent is set per line in the --batch file, not as a flag")
    if args.delete_source and not args.execute:
        parser.error("--delete-source needs --execute")

    try:
        jobs = [(args.source, args.dest_parent)] if args.source else read_batch(args.batch)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    api = api or DriveApi(build_service(args.credentials, args.admin))

    for number, (source, dest) in enumerate(jobs, start=1):
        print(f"\n[{number}/{len(jobs)}] Source drive {source}")
        code = migrate_one(api, source, dest, args, ask)
        if code != 0:
            if len(jobs) > 1:
                print("Stopping the batch at the first problem.")
            return code
    return 0


def migrate_one(api, source: str, dest: str, args, ask: Callable[[str], str]) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    migrator = Migrator(api, args.admin, args.runs_dir / f"{stamp}-{source}", args.skip_member)
    try:
        plan = migrator.plan(source, dest, allow_temp_access=args.allow_temp_access)
        print_plan(plan)
        if not args.execute:
            print("DRY RUN: nothing was changed. Re-run with --execute to migrate.")
            return 0

        _, verification = migrator.execute(plan, resume=args.resume)
        print("Verification:")
        for c in verification.checks:
            mark = "PASS" if c["ok"] else "FAIL"
            print(f"  [{mark}] {c['check']}: expected {c['expected']}, found {c['actual']}")
        if not verification.passed:
            print("Stopped: verification failed. The source drive was NOT deleted.")
            return 1

        if args.delete_source:
            typed = ask(f'Type the source drive name "{plan.source_name}" to delete it: ')
            migrator.delete_source(plan, verification, typed.strip())
            print("Source drive deleted (a Workspace admin can restore it for a limited time).")
        return 0
    except (MigrationError, ValueError, HttpError) as exc:
        print(f"Stopped: {exc}")
        return 2
    finally:
        migrator.remove_temp_access()
        print(f"Audit files: {migrator.run_dir}")


def print_plan(plan: Plan) -> None:
    print(f"Source:        {plan.source_name} ({plan.source_id})")
    print(f"Destination:   new folder '{plan.source_name}' in {plan.dest_parent_id}")
    print(f"Top-level:     {len(plan.items)} items to move ({plan.total_items} items in total)")
    print(f"Trashed:       {plan.trashed_count} (left behind)")
    print(f"Members:       {len(plan.grants)} to re-grant, {len(plan.skipped)} skipped")
    for g in plan.grants:
        target = g.get("email") or g.get("domain")
        print(f"   + {target}: {g['source_role']} -> {g['role']}")
    for s in plan.skipped:
        print(f"   - {s['member']}: {s['reason']}")
    if plan.temp_access_added:
        print("Access:        admin added as a temporary Manager of the source (removed at the end)")
    if plan.existing_folder_id:
        print(
            f"Existing:      a folder named '{plan.source_name}' is already in the destination "
            f"({plan.existing_folder_id}); --execute needs --resume to continue in it"
        )


def read_batch(path: Path) -> list[tuple[str, str]]:
    jobs = []
    for number, raw in enumerate(path.read_text().splitlines(), start=1):
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) != 2:
            raise ValueError(
                f"{path} line {number}: expected 'SOURCE_ID DEST_PARENT_ID', got {raw.strip()!r}"
            )
        jobs.append((fields[0], fields[1]))
    if not jobs:
        raise ValueError(f"{path} has no drives to migrate")
    return jobs


if __name__ == "__main__":
    sys.exit(main())
