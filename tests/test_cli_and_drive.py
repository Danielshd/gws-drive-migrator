from unittest.mock import MagicMock

import pytest

from drive_migrator.cli import main, read_batch
from drive_migrator.drive import DriveApi, check_id

from .test_migrator import ADMIN, ARCHIVE, SOURCE, setup

BASE_ARGS = ["--admin", ADMIN, "--credentials", "unused.json", "--skip-member", ADMIN]


def run(fake, tmp_path, *extra, answer=""):
    argv = [*BASE_ARGS, "--runs-dir", str(tmp_path), *extra]
    return main(argv, api=fake, ask=lambda _prompt: answer)


def test_dry_run_prints_the_plan_and_changes_nothing(tmp_path, capsys):
    fake = setup()
    assert run(fake, tmp_path, "--source", SOURCE, "--dest-parent", ARCHIVE) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "lead@example.com: organizer -> fileOrganizer" in out
    assert fake.mutations == []


def test_execute_and_delete_with_typed_confirmation(tmp_path, capsys):
    fake = setup()
    args = ["--source", SOURCE, "--dest-parent", ARCHIVE, "--execute", "--delete-source"]
    assert run(fake, tmp_path, *args, answer="Finance Team") == 0
    assert SOURCE not in fake.drives
    assert "[PASS] Source drive is empty" in capsys.readouterr().out


def test_wrong_confirmation_keeps_the_source(tmp_path):
    fake = setup()
    args = ["--source", SOURCE, "--dest-parent", ARCHIVE, "--execute", "--delete-source"]
    assert run(fake, tmp_path, *args, answer="yes") == 2
    assert SOURCE in fake.drives


def test_temp_access_is_removed_even_after_a_dry_run(tmp_path):
    fake = setup(admin_member=False)
    args = ["--source", SOURCE, "--dest-parent", ARCHIVE, "--allow-temp-access"]
    assert run(fake, tmp_path, *args) == 0
    assert not any(p.get("emailAddress") == ADMIN for p in fake.perms[SOURCE])


def test_batch_stops_at_the_first_problem(tmp_path, capsys):
    fake = setup()
    batch = tmp_path / "drives.txt"
    batch.write_text(f"# source dest\n0ABADDRIVEID01 {ARCHIVE}\n{SOURCE} {ARCHIVE}\n")
    fake.drives["0ABADDRIVEID01"] = "Empty"
    fake.perms["0ABADDRIVEID01"] = []  # admin is not a member -> stops
    assert run(fake, tmp_path, "--batch", str(batch), "--execute") == 2
    assert "Stopping the batch" in capsys.readouterr().out
    assert fake.files["readme"]["parent"] == SOURCE  # second drive untouched


def test_delete_needs_execute():
    with pytest.raises(SystemExit):
        main([*BASE_ARGS, "--source", SOURCE, "--dest-parent", ARCHIVE, "--delete-source"], api=object())


def test_read_batch_ignores_comments(tmp_path):
    path = tmp_path / "b.txt"
    path.write_text("A1 B1  # first\n\n# skip\nA2 B2\n")
    assert read_batch(path) == [("A1", "B1"), ("A2", "B2")]


def test_check_id_blocks_query_injection():
    assert check_id("0ASOURCEDRIVE01") == "0ASOURCEDRIVE01"
    with pytest.raises(ValueError):
        check_id("abc' or name contains '")


def test_drive_api_sends_the_safe_flags():
    service = MagicMock()
    service.permissions().create().execute.return_value = {"id": "p1"}
    DriveApi(service).add_permission("0AFOLDERID0001", {"type": "user", "role": "writer", "email": "a@b.com"})
    kwargs = service.permissions().create.call_args.kwargs
    assert kwargs["sendNotificationEmail"] is False
    assert kwargs["supportsAllDrives"] is True
    assert kwargs["body"] == {"type": "user", "role": "writer", "emailAddress": "a@b.com"}


def test_drive_api_list_children_follows_page_tokens():
    service = MagicMock()
    service.files().list().execute.side_effect = [
        {"files": [{"id": "a"}], "nextPageToken": "t2"},
        {"files": [{"id": "b"}]},
    ]
    files = DriveApi(service).list_children("0ASOURCEDRIVE01", "0ASOURCEDRIVE01")
    assert [f["id"] for f in files] == ["a", "b"]
    last = service.files().list.call_args.kwargs
    assert last["pageToken"] == "t2"
    assert last["corpora"] == "drive"
    assert last["supportsAllDrives"] is True


def test_batch_file_errors_name_the_line(tmp_path):
    path = tmp_path / "b.txt"
    path.write_text("A1 B1\nonly-one-field\n")
    with pytest.raises(ValueError, match="line 2"):
        read_batch(path)
    path.write_text("# nothing here\n")
    with pytest.raises(ValueError, match="no drives"):
        read_batch(path)


def test_dest_parent_is_not_allowed_with_batch(tmp_path):
    batch = tmp_path / "b.txt"
    batch.write_text(f"{SOURCE} {ARCHIVE}\n")
    with pytest.raises(SystemExit):
        main([*BASE_ARGS, "--batch", str(batch), "--dest-parent", ARCHIVE], api=object())


def test_cli_resume_flag(tmp_path, capsys):
    fake = setup()
    fake.failing_moves.add("readme")
    args = ["--source", SOURCE, "--dest-parent", ARCHIVE, "--execute"]
    assert run(fake, tmp_path, *args) == 1  # verification failed
    fake.failing_moves.clear()
    assert run(fake, tmp_path, *args) == 2  # refuses to create a duplicate folder
    assert "--resume" in capsys.readouterr().out
    assert run(fake, tmp_path, *args, "--resume") == 0


def test_destructive_api_calls_use_safe_arguments():
    service = MagicMock()
    api = DriveApi(service)
    api.delete_drive("0ASOURCEDRIVE01")
    assert service.drives().delete.call_args.kwargs == {
        "driveId": "0ASOURCEDRIVE01",
        "useDomainAdminAccess": True,
    }  # no allowItemDeletion: Google refuses to delete a drive that still has files
    service.files().create().execute.return_value = {"id": "new"}
    api.create_folder("Finance Team", "0AARCHIVEDRIVE1")
    service.files().create().execute.assert_called_with()  # no automatic retries on create
    api.move("1FILEID000000", "0ADESTFOLDER01", "0ASOURCEDRIVE01")
    move = service.files().update.call_args.kwargs
    assert (move["addParents"], move["removeParents"], move["supportsAllDrives"]) == (
        "0ADESTFOLDER01",
        "0ASOURCEDRIVE01",
        True,
    )
