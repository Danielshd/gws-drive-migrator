"""Thin wrapper around the Google Drive API v3.

All Google-specific details (shared-drive flags, paging, retries) live here, so the migration
logic in migrator.py reads like the procedure it implements and can be tested with a fake.
"""

from __future__ import annotations

import re

FOLDER_MIME = "application/vnd.google-apps.folder"
SCOPES = ["https://www.googleapis.com/auth/drive"]
RETRIES = 5  # googleapiclient retries 429 and 5xx responses with exponential backoff
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,100}$")


def check_id(value: str) -> str:
    """Drive IDs go into search queries, so only accept the characters Drive IDs use."""
    if not ID_PATTERN.match(value):
        raise ValueError(f"Not a valid Drive ID: {value!r}")
    return value


def build_service(credentials_file: str, admin_email: str):
    """Service account with domain-wide delegation, acting as a Workspace admin."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        credentials_file, scopes=SCOPES, subject=admin_email
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


class DriveApi:
    def __init__(self, service):
        self._s = service

    # --- reads -----------------------------------------------------------------------

    def get_drive(self, drive_id: str) -> dict:
        request = self._s.drives().get(
            driveId=check_id(drive_id), useDomainAdminAccess=True, fields="id,name"
        )
        return request.execute(num_retries=RETRIES)

    def get_file(self, file_id: str) -> dict:
        request = self._s.files().get(
            fileId=check_id(file_id), supportsAllDrives=True, fields="id,name,mimeType,driveId,trashed"
        )
        return request.execute(num_retries=RETRIES)

    def list_children(self, parent_id: str, drive_id: str) -> list[dict]:
        """Direct children of a folder (or of a shared drive's root), including trashed ones."""
        files: list[dict] = []
        token = None
        while True:
            response = (
                self._s.files()
                .list(
                    q=f"'{check_id(parent_id)}' in parents",
                    corpora="drive",
                    driveId=check_id(drive_id),
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                    pageSize=1000,
                    pageToken=token,
                    fields="nextPageToken, files(id,name,mimeType,trashed)",
                )
                .execute(num_retries=RETRIES)
            )
            files.extend(response.get("files", []))
            token = response.get("nextPageToken")
            if not token:
                return files

    def list_permissions(self, file_id: str, as_admin: bool = False) -> list[dict]:
        perms: list[dict] = []
        token = None
        while True:
            response = (
                self._s.permissions()
                .list(
                    fileId=check_id(file_id),
                    supportsAllDrives=True,
                    useDomainAdminAccess=as_admin,
                    pageToken=token,
                    fields="nextPageToken, permissions(id,type,role,emailAddress,domain,deleted)",
                )
                .execute(num_retries=RETRIES)
            )
            perms.extend(response.get("permissions", []))
            token = response.get("nextPageToken")
            if not token:
                return perms

    # --- writes ----------------------------------------------------------------------

    def create_folder(self, name: str, parent_id: str) -> str:
        body = {"name": name, "mimeType": FOLDER_MIME, "parents": [check_id(parent_id)]}
        created = self._s.files().create(body=body, supportsAllDrives=True, fields="id").execute()
        return created["id"]  # no automatic retry: a retried create can make a duplicate folder

    def move(self, file_id: str, new_parent: str, old_parent: str) -> None:
        self._s.files().update(
            fileId=check_id(file_id),
            addParents=check_id(new_parent),
            removeParents=check_id(old_parent),
            supportsAllDrives=True,
            fields="id",
        ).execute(num_retries=RETRIES)

    def add_permission(self, file_id: str, grant: dict, as_admin: bool = False) -> str:
        body = {"type": grant["type"], "role": grant["role"]}
        if grant["type"] == "domain":
            body["domain"] = grant["domain"]
        else:
            body["emailAddress"] = grant["email"]
        created = (
            self._s.permissions()
            .create(
                fileId=check_id(file_id),
                body=body,
                sendNotificationEmail=False,  # a migration should not email hundreds of people
                supportsAllDrives=True,
                useDomainAdminAccess=as_admin,
                fields="id",
            )
            .execute(num_retries=RETRIES)
        )
        return created["id"]

    def remove_permission(self, file_id: str, permission_id: str, as_admin: bool = False) -> None:
        self._s.permissions().delete(
            fileId=check_id(file_id),
            permissionId=permission_id,
            supportsAllDrives=True,
            useDomainAdminAccess=as_admin,
        ).execute(num_retries=RETRIES)

    def delete_drive(self, drive_id: str) -> None:
        self._s.drives().delete(driveId=check_id(drive_id), useDomainAdminAccess=True).execute()
