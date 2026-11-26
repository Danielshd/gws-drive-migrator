"""The migration procedure: read everything, plan, grant, move, verify, and only then delete.

Rules this follows (learned the hard way on large Drive clean-ups):
  * Dry run by default. Nothing changes unless you pass --execute. (Only exception: with
    --allow-temp-access the admin is added as a temporary Manager so it can read the source;
    that access is always removed again at the end.)
  * Access before content: members are granted on the new, empty folder before anything
    moves, so a run that stops half-way never locks people out of moved files.
  * One change at a time, every change written to an audit log.
  * Never create a second destination folder (a retried "create" makes duplicates).
    An interrupted run is continued with --resume, which reuses the folder it made.
  * The source is deleted only after a verification gate passes, and only after you
    type the drive's exact name. Until then everything is reversible by moving items back.
"""

from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from googleapiclient.errors import HttpError

from .drive import FOLDER_MIME

# A folder cannot have the shared-drive-only "organizer" (Manager) role; the closest is
# "fileOrganizer" (Content manager). Every other role keeps its name.
ROLE_MAP = {"organizer": "fileOrganizer"}
ROLE_RANK = ["reader", "commenter", "writer", "fileOrganizer", "organizer"]
GRANTABLE_TYPES = {"user", "group", "domain"}


class MigrationError(RuntimeError):
    """The migration stopped on purpose; the message says why."""


@dataclass
class Plan:
    source_id: str
    source_name: str
    dest_parent_id: str
    dest_drive_id: str
    items: list[dict]  # top-level items still in the source (not trashed)
    total_items: int  # every non-trashed item expected in the new folder when done
    trashed_count: int
    grants: list[dict]
    skipped: list[dict] = field(default_factory=list)
    temp_access_added: bool = False
    existing_folder_id: str | None = None  # a folder with the source's name already in the destination


@dataclass
class Verification:
    passed: bool
    checks: list[dict]


class Migrator:
    def __init__(self, api, admin_email: str, run_dir: Path, skip_members=(), echo=print):
        self.api = api
        self.admin = admin_email.lower()
        self.skip = {m.lower() for m in skip_members}
        self.run_dir = run_dir
        self.echo = echo
        self._temp_permission_id: str | None = None
        self._source_id: str | None = None
        self._deleted = False
        run_dir.mkdir(parents=True, exist_ok=True)

    # --- phase 0 + 1: identity and inventory (read-only) ---------------------------------

    def plan(self, source_id: str, dest_parent_id: str, allow_temp_access: bool = False) -> Plan:
        source = self.api.get_drive(source_id)
        dest = self.api.get_file(dest_parent_id)
        if dest.get("mimeType") != FOLDER_MIME or not dest.get("driveId") or dest.get("trashed"):
            raise MigrationError("The destination must be a folder (or root) of a shared drive")
        if dest["driveId"] == source_id:
            raise MigrationError("The destination is inside the source drive")

        # Read members with admin rights (works even if the admin is not a member).
        members = self.api.list_permissions(source_id, as_admin=True)
        grants, skipped = self._decide_grants(members)
        self._ensure_manager(source_id, members, allow_temp_access)

        children = self.api.list_children(source_id, source_id)
        items = [c for c in children if not c.get("trashed")]
        existing = self._existing_folder(dest_parent_id, dest["driveId"], source["name"])
        already_moved = self.count_tree(existing, dest["driveId"]) if existing else 0
        plan = Plan(
            source_id=source_id,
            source_name=source["name"],
            dest_parent_id=dest_parent_id,
            dest_drive_id=dest["driveId"],
            items=items,
            total_items=self.count_tree(source_id, source_id) + already_moved,
            trashed_count=len(children) - len(items),
            grants=grants,
            skipped=skipped,
            temp_access_added=self._temp_permission_id is not None,
            existing_folder_id=existing,
        )
        self._write_inventory(plan, members)
        return plan

    def _ensure_manager(self, source_id: str, members: list[dict], allow_temp_access: bool) -> None:
        """Google only lets members list a shared drive's files, and only Managers move them out."""
        role = next((p["role"] for p in members if (p.get("emailAddress") or "").lower() == self.admin), None)
        if role == "organizer":
            return
        if role is not None:
            raise MigrationError(
                f"{self.admin} has '{role}' on the source drive but moving items needs Manager. "
                "Make it a Manager of the source, then run again."
            )
        if not allow_temp_access:
            raise MigrationError(
                f"{self.admin} is not a member of the source drive, so its files can't be read. "
                "Add it as Manager, or re-run with --allow-temp-access (added now, removed at the end)."
            )
        self._source_id = source_id
        self._temp_permission_id = self.api.add_permission(
            source_id, {"type": "user", "role": "organizer", "email": self.admin}, as_admin=True
        )
        self._record("temp_manager_added", drive=source_id, member=self.admin)

    def _decide_grants(self, members: list[dict]) -> tuple[list[dict], list[dict]]:
        """Re-grant every member at the same role, with three documented exceptions."""
        grants, skipped = [], []
        for perm in members:
            who = (perm.get("emailAddress") or perm.get("domain") or perm.get("id", "")).lower()
            role = ROLE_MAP.get(perm["role"], perm["role"])
            if perm.get("deleted"):
                skipped.append({"member": who, "reason": "deleted account"})
            elif perm["type"] not in GRANTABLE_TYPES:
                skipped.append({"member": who, "reason": f"type '{perm['type']}' cannot be copied"})
            elif who in self.skip:
                # Not trusted blindly: the gate checks they really have this access in the destination.
                skipped.append(
                    {
                        "member": who,
                        "reason": "already has access through the destination",
                        "type": perm["type"],
                        "role": role,
                    }
                )
            else:
                grant = {"type": perm["type"], "role": role, "source_role": perm["role"]}
                grant["domain" if perm["type"] == "domain" else "email"] = who
                grants.append(grant)
        return grants, skipped

    def count_tree(self, folder_id: str, drive_id: str) -> int:
        """Count every non-trashed item below a folder (breadth-first, no recursion limit)."""
        count, pending = 0, [folder_id]
        while pending:
            for child in self.api.list_children(pending.pop(), drive_id):
                if child.get("trashed"):
                    continue
                count += 1
                if child.get("mimeType") == FOLDER_MIME:
                    pending.append(child["id"])
        return count

    # --- phases 2-4: changes ---------------------------------------------------------------

    def execute(self, plan: Plan, resume: bool = False) -> tuple[str, Verification]:
        if plan.existing_folder_id and not resume:
            raise MigrationError(
                f"A folder named '{plan.source_name}' already exists in the destination "
                f"({plan.existing_folder_id}). Refusing to create a duplicate. If it was made by an "
                "earlier run of this tool, re-run with --resume to continue in it."
            )
        if resume and not plan.existing_folder_id:
            raise MigrationError(f"--resume: no folder named '{plan.source_name}' in the destination")

        if resume:
            dest_id = plan.existing_folder_id
            self._record("folder_resumed", folder=dest_id, name=plan.source_name)
        else:
            dest_id = self.api.create_folder(plan.source_name, plan.dest_parent_id)
            self._record("folder_created", folder=dest_id, name=plan.source_name)

        # Access first, while the folder is still empty.
        self._grant(plan, dest_id)

        planned = {item["id"] for item in plan.items}
        for item in self._live_children(plan.source_id):
            if item["id"] in planned:
                self._move(item, dest_id, plan.source_id, "moved")

        # Drive can report a move as done before it is visible everywhere. Re-check once,
        # retry anything still in the source once, and let verification decide the rest.
        for item in self._live_children(plan.source_id):
            if item["id"] in planned:
                self._move(item, dest_id, plan.source_id, "moved_retry")

        return dest_id, self.verify(plan, dest_id)

    def _grant(self, plan: Plan, dest_id: str) -> None:
        have = self._access_on(dest_id)
        for grant in plan.grants:
            target = grant.get("email") or grant.get("domain")
            if have.get((grant["type"], target), -1) >= role_rank(grant["role"]):
                self._record("already_has_access", folder=dest_id, member=target, role=grant["role"])
                continue
            try:
                self.api.add_permission(dest_id, grant)
                self._record("granted", folder=dest_id, member=target, role=grant["role"])
            except HttpError as exc:
                self._record("grant_failed", folder=dest_id, member=target, error=f"HTTP {exc.status_code}")

    def _move(self, item: dict, dest_id: str, source_id: str, action: str) -> None:
        """A failed move is recorded, not fatal: the remaining items still move and the
        verification gate then fails, so nothing is deleted."""
        try:
            self.api.move(item["id"], dest_id, source_id)
            self._record(action, item=item["id"], name=item.get("name"))
        except HttpError as exc:
            error = f"HTTP {exc.status_code}"
            self._record("move_failed", item=item["id"], name=item.get("name"), error=error)

    # --- phase 5: the gate -----------------------------------------------------------------

    def verify(self, plan: Plan, dest_id: str) -> Verification:
        remaining = len(self._live_children(plan.source_id))
        in_new_folder = {c["id"] for c in self.api.list_children(dest_id, plan.dest_drive_id)}
        arrived = [i for i in plan.items if i["id"] in in_new_folder]
        moved_total = self.count_tree(dest_id, plan.dest_drive_id)
        have = self._access_on(dest_id)
        granted = [
            g
            for g in plan.grants
            if have.get((g["type"], g.get("email") or g.get("domain")), -1) >= role_rank(g["role"])
        ]
        must_have = [s for s in plan.skipped if "role" in s]
        kept = [s for s in must_have if have.get((s["type"], s["member"]), -1) >= role_rank(s["role"])]
        checks = [
            check("Source drive is empty", 0, remaining),
            check("Every planned item is in the new folder", len(plan.items), len(arrived)),
            check("Item count matches (including subfolders)", plan.total_items, moved_total),
            check("Every member has access", len(plan.grants), len(granted)),
            check("Skipped members have access through the destination", len(must_have), len(kept)),
        ]
        verification = Verification(all(c["ok"] for c in checks), checks)
        (self.run_dir / "verify.json").write_text(json.dumps(asdict(verification), indent=2))
        self._record("verified", passed=verification.passed)
        return verification

    # --- phase 6: delete (destructive, double-gated) --------------------------------------

    def delete_source(self, plan: Plan, verification: Verification, typed_name: str) -> None:
        if not verification.passed:
            raise MigrationError("Verification did not pass, so the source drive was not deleted.")
        if typed_name != plan.source_name:
            raise MigrationError("The typed name does not match. Nothing was deleted.")
        if self._live_children(plan.source_id):  # someone may have added a file while we waited
            raise MigrationError("New items appeared in the source drive. Nothing was deleted.")
        self.api.delete_drive(plan.source_id)
        self._deleted = True
        self._record("source_deleted", drive=plan.source_id, name=plan.source_name)

    def remove_temp_access(self) -> bool:
        """Take back the temporary Manager role if the source drive still exists.

        Never raises: a failure here must not hide the result of the migration itself.
        """
        if not self._temp_permission_id or self._deleted:
            return True
        try:
            self.api.remove_permission(self._source_id, self._temp_permission_id, as_admin=True)
        except HttpError as exc:
            self._record(
                "temp_manager_remove_failed",
                drive=self._source_id,
                permission=self._temp_permission_id,
                error=f"HTTP {exc.status_code}",
            )
            self.echo(
                f"WARNING: could not remove {self.admin}'s temporary Manager access from drive "
                f"{self._source_id} (permission {self._temp_permission_id}). Remove it by hand."
            )
            return False
        self._record("temp_manager_removed", drive=self._source_id, member=self.admin)
        self._temp_permission_id = None
        return True

    # --- helpers ---------------------------------------------------------------------------

    def _existing_folder(self, parent_id: str, drive_id: str, name: str) -> str | None:
        for child in self.api.list_children(parent_id, drive_id):
            if (
                child.get("name") == name
                and child.get("mimeType") == FOLDER_MIME
                and not child.get("trashed")
            ):
                return child["id"]
        return None

    def _access_on(self, file_id: str) -> dict[tuple[str, str], int]:
        """Highest role per (type, email-or-domain) on a file, including inherited access."""
        have: dict[tuple[str, str], int] = {}
        for p in self.api.list_permissions(file_id):
            key = (p["type"], (p.get("emailAddress") or p.get("domain") or "").lower())
            have[key] = max(have.get(key, -1), role_rank(p["role"]))
        return have

    def _live_children(self, drive_id: str) -> list[dict]:
        return [c for c in self.api.list_children(drive_id, drive_id) if not c.get("trashed")]

    def _record(self, action: str, **details) -> None:
        entry = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "action": action, **details}
        with (self.run_dir / "actions.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        self.echo(f"  {action}: {', '.join(f'{k}={v}' for k, v in details.items())}")

    def _write_inventory(self, plan: Plan, members: list[dict]) -> None:
        (self.run_dir / "plan.json").write_text(json.dumps(asdict(plan), indent=2))
        with (self.run_dir / "source-items.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["id", "name", "mimeType"])
            writer.writerows([i["id"], i.get("name"), i.get("mimeType")] for i in plan.items)
        with (self.run_dir / "source-members.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["type", "member", "role", "deleted"])
            writer.writerows(
                [p["type"], p.get("emailAddress") or p.get("domain"), p["role"], bool(p.get("deleted"))]
                for p in members
            )


def role_rank(role: str) -> int:
    return ROLE_RANK.index(role) if role in ROLE_RANK else -1


def check(name: str, expected: int, actual: int) -> dict:
    return {"check": name, "expected": expected, "actual": actual, "ok": expected == actual}
