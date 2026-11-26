"""In-memory stand-in for DriveApi, so the migration logic can be tested without Google."""

from __future__ import annotations

import httplib2
from googleapiclient.errors import HttpError

from drive_migrator.drive import FOLDER_MIME


class FakeDrive:
    def __init__(self):
        self.drives: dict[str, str] = {}
        self.files: dict[str, dict] = {}
        self.perms: dict[str, list[dict]] = {}
        self.mutations: list[tuple] = []
        self.stuck: dict[str, int] = {}  # file id -> how many moves to silently ignore
        self.failing_grants: set[str] = set()
        self.failing_moves: set[str] = set()
        self.fail_removals = False
        self._counter = 0

    # --- test setup helpers --------------------------------------------------------------

    def add_drive(self, drive_id: str, name: str, members: list[dict]) -> None:
        self.drives[drive_id] = name
        self.perms[drive_id] = [dict(p, id=self._new_id("perm")) for p in members]

    def add_file(self, file_id, name, parent, folder=False, trashed=False) -> None:
        self.files[file_id] = {
            "id": file_id,
            "name": name,
            "mimeType": FOLDER_MIME if folder else "application/pdf",
            "parent": parent,
            "trashed": trashed,
        }

    def drive_of(self, item_id: str) -> str:
        while item_id not in self.drives:
            item_id = self.files[item_id]["parent"]
        return item_id

    def _new_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}{self._counter:04d}"

    # --- DriveApi interface --------------------------------------------------------------

    def get_drive(self, drive_id):
        return {"id": drive_id, "name": self.drives[drive_id]}

    def get_file(self, file_id):
        if file_id in self.drives:
            return {"id": file_id, "name": self.drives[file_id], "mimeType": FOLDER_MIME, "driveId": file_id}
        f = self.files[file_id]
        return {**f, "driveId": self.drive_of(file_id)}

    def list_children(self, parent_id, drive_id):
        return [
            {k: f[k] for k in ("id", "name", "mimeType", "trashed")}
            for f in self.files.values()
            if f["parent"] == parent_id and self.drive_of(f["id"]) == drive_id
        ]

    def list_permissions(self, file_id, as_admin=False):
        if file_id in self.drives:
            return list(self.perms[file_id])
        inherited = self.perms[self.drive_of(file_id)]  # shared drive members see every item
        return inherited + self.perms.get(file_id, [])

    def create_folder(self, name, parent_id):
        folder_id = self._new_id("folder")
        self.add_file(folder_id, name, parent_id, folder=True)
        self.mutations.append(("create_folder", name, parent_id))
        return folder_id

    def move(self, file_id, new_parent, old_parent):
        self.mutations.append(("move", file_id))
        if file_id in self.failing_moves:
            raise HttpError(httplib2.Response({"status": 403}), b'{"error": "storage quota exceeded"}')
        if self.stuck.get(file_id, 0) > 0:
            self.stuck[file_id] -= 1
            return
        assert self.files[file_id]["parent"] == old_parent
        self.files[file_id]["parent"] = new_parent

    def add_permission(self, file_id, grant, as_admin=False):
        target = grant.get("email") or grant.get("domain")
        self.mutations.append(("add_permission", file_id, target, grant["role"]))
        if target in self.failing_grants:
            raise HttpError(httplib2.Response({"status": 400}), b'{"error": "bad request"}')
        perm = {"id": self._new_id("perm"), "type": grant["type"], "role": grant["role"]}
        perm["domain" if grant["type"] == "domain" else "emailAddress"] = target
        self.perms.setdefault(file_id, []).append(perm)
        return perm["id"]

    def remove_permission(self, file_id, permission_id, as_admin=False):
        self.mutations.append(("remove_permission", file_id, permission_id))
        if self.fail_removals:
            raise HttpError(httplib2.Response({"status": 500}), b'{"error": "backend error"}')
        self.perms[file_id] = [p for p in self.perms[file_id] if p["id"] != permission_id]

    def delete_drive(self, drive_id):
        self.mutations.append(("delete_drive", drive_id))
        if any(not c["trashed"] for c in self.list_children(drive_id, drive_id)):
            raise HttpError(httplib2.Response({"status": 403}), b'{"error": "cannotDeleteNonEmptyDrive"}')
        del self.drives[drive_id]
