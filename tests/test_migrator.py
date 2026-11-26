import json

import pytest

from drive_migrator.migrator import MigrationError, Migrator

from .fake_drive import FakeDrive

ADMIN = "admin@example.com"
SOURCE = "0ASOURCEDRIVE01"
ARCHIVE = "0AARCHIVEDRIVE1"


def setup(admin_member=True) -> FakeDrive:
    """Source drive 'Finance Team' with a small tree; destination 'Archive' drive."""
    fake = FakeDrive()
    members = [
        {"type": "user", "role": "organizer", "emailAddress": "lead@example.com"},
        {"type": "user", "role": "writer", "emailAddress": "dana@example.com"},
        {"type": "group", "role": "reader", "emailAddress": "finance@example.com"},
        {"type": "domain", "role": "commenter", "domain": "example.com"},
        {"type": "user", "role": "writer", "emailAddress": "gone@example.com", "deleted": True},
        {"type": "user", "role": "organizer", "emailAddress": "it-lead@example.com"},
    ]
    if admin_member:
        members.append({"type": "user", "role": "organizer", "emailAddress": ADMIN})
    fake.add_drive(SOURCE, "Finance Team", members)
    fake.add_file("folder2024", "2024", SOURCE, folder=True)
    fake.add_file("budget", "budget.xlsx", "folder2024")
    fake.add_file("forecast", "forecast.xlsx", "folder2024")
    fake.add_file("readme", "README.pdf", SOURCE)
    fake.add_file("oldfile", "old.pdf", SOURCE, trashed=True)
    fake.add_drive(
        ARCHIVE,
        "Archive",
        [
            {"type": "user", "role": "organizer", "emailAddress": ADMIN},
            {"type": "user", "role": "organizer", "emailAddress": "it-lead@example.com"},
        ],
    )
    return fake


def migrator(fake, tmp_path, skip=("it-lead@example.com", ADMIN)) -> Migrator:
    return Migrator(fake, ADMIN, tmp_path / "run", skip_members=skip, echo=lambda _: None)


def test_plan_only_reads(tmp_path):
    fake = setup()
    plan = migrator(fake, tmp_path).plan(SOURCE, ARCHIVE)

    assert fake.mutations == []
    assert plan.source_name == "Finance Team"
    assert [i["id"] for i in plan.items] == ["folder2024", "readme"]
    assert plan.total_items == 4  # folder + 2 files inside + readme
    assert plan.trashed_count == 1
    roles = {(g.get("email") or g.get("domain")): g["role"] for g in plan.grants}
    assert roles == {
        "lead@example.com": "fileOrganizer",  # organizer is mapped for folders
        "dana@example.com": "writer",
        "finance@example.com": "reader",
        "example.com": "commenter",
    }
    reasons = {s["member"]: s["reason"] for s in plan.skipped}
    assert reasons["gone@example.com"] == "deleted account"
    assert reasons["it-lead@example.com"] == "already has access through the destination"
    assert (tmp_path / "run" / "plan.json").exists()
    assert (tmp_path / "run" / "source-members.csv").exists()


def test_plan_stops_if_admin_is_not_a_member(tmp_path):
    with pytest.raises(MigrationError, match="--allow-temp-access"):
        migrator(setup(admin_member=False), tmp_path).plan(SOURCE, ARCHIVE)


def test_temporary_manager_is_added_and_removed(tmp_path):
    fake = setup(admin_member=False)
    m = migrator(fake, tmp_path)
    plan = m.plan(SOURCE, ARCHIVE, allow_temp_access=True)
    assert plan.temp_access_added
    assert any(p.get("emailAddress") == ADMIN for p in fake.perms[SOURCE])
    m.remove_temp_access()
    assert not any(p.get("emailAddress") == ADMIN for p in fake.perms[SOURCE])


def test_admin_with_a_lower_role_must_be_promoted_first(tmp_path):
    fake = setup(admin_member=False)
    fake.perms[SOURCE].append({"id": "p9", "type": "user", "role": "writer", "emailAddress": ADMIN})
    with pytest.raises(MigrationError, match="needs Manager"):
        migrator(fake, tmp_path).plan(SOURCE, ARCHIVE)


def test_destination_cannot_be_inside_the_source(tmp_path):
    with pytest.raises(MigrationError, match="inside the source"):
        migrator(setup(), tmp_path).plan(SOURCE, "folder2024")


def test_execute_moves_everything_and_passes_verification(tmp_path):
    fake = setup()
    m = migrator(fake, tmp_path)
    plan = m.plan(SOURCE, ARCHIVE)
    dest_id, verification = m.execute(plan)

    assert verification.passed, verification.checks
    assert fake.files["folder2024"]["parent"] == dest_id
    assert fake.files["oldfile"]["parent"] == SOURCE  # trashed items stay behind
    assert fake.files[dest_id]["name"] == "Finance Team"
    granted = {(p.get("emailAddress") or p.get("domain")): p["role"] for p in fake.perms[dest_id]}
    assert granted["lead@example.com"] == "fileOrganizer"
    actions = [json.loads(line)["action"] for line in (tmp_path / "run" / "actions.jsonl").open()]
    # access is granted on the empty folder BEFORE anything moves
    assert actions == ["folder_created", *["granted"] * 4, "moved", "moved", "verified"]


def test_never_creates_a_duplicate_destination_folder(tmp_path):
    fake = setup()
    fake.add_file("existingfolder01", "Finance Team", ARCHIVE, folder=True)
    m = migrator(fake, tmp_path)
    plan = m.plan(SOURCE, ARCHIVE)
    assert plan.existing_folder_id == "existingfolder01"  # the dry run already warns about it
    with pytest.raises(MigrationError, match="--resume"):
        m.execute(plan)
    assert fake.mutations == []


def test_item_that_did_not_move_is_retried_once(tmp_path):
    fake = setup()
    fake.stuck["readme"] = 1
    m = migrator(fake, tmp_path)
    _, verification = m.execute(m.plan(SOURCE, ARCHIVE))
    assert verification.passed
    assert fake.mutations.count(("move", "readme")) == 2


def test_verification_fails_and_blocks_delete_when_items_remain(tmp_path):
    fake = setup()
    fake.stuck["readme"] = 5
    m = migrator(fake, tmp_path)
    plan = m.plan(SOURCE, ARCHIVE)
    _, verification = m.execute(plan)
    assert not verification.passed
    failed = {c["check"] for c in verification.checks if not c["ok"]}
    assert failed == {
        "Source drive is empty",
        "Every planned item is in the new folder",
        "Item count matches (including subfolders)",
    }
    with pytest.raises(MigrationError, match="Verification did not pass"):
        m.delete_source(plan, verification, "Finance Team")
    assert SOURCE in fake.drives


def test_failed_permission_grant_fails_verification(tmp_path):
    fake = setup()
    fake.failing_grants.add("dana@example.com")
    m = migrator(fake, tmp_path)
    _, verification = m.execute(m.plan(SOURCE, ARCHIVE))
    assert not verification.passed
    [failed] = [c for c in verification.checks if not c["ok"]]
    assert failed == {"check": "Every member has access", "expected": 4, "actual": 3, "ok": False}


def test_delete_needs_the_exact_drive_name(tmp_path):
    fake = setup()
    m = migrator(fake, tmp_path)
    plan = m.plan(SOURCE, ARCHIVE)
    _, verification = m.execute(plan)
    with pytest.raises(MigrationError, match="does not match"):
        m.delete_source(plan, verification, "finance team")
    m.delete_source(plan, verification, "Finance Team")
    assert SOURCE not in fake.drives


def test_delete_rechecks_for_new_items(tmp_path):
    fake = setup()
    m = migrator(fake, tmp_path)
    plan = m.plan(SOURCE, ARCHIVE)
    _, verification = m.execute(plan)
    fake.add_file("latecomer", "added-later.docx", SOURCE)
    with pytest.raises(MigrationError, match="New items appeared"):
        m.delete_source(plan, verification, "Finance Team")
    assert SOURCE in fake.drives


def test_a_failed_move_keeps_access_and_resume_finishes_the_job(tmp_path):
    fake = setup()
    fake.failing_moves.add("readme")  # e.g. the destination drive is full
    first = migrator(fake, tmp_path / "1")
    plan = first.plan(SOURCE, ARCHIVE)
    dest_id, verification = first.execute(plan)  # does not crash half-way

    assert not verification.passed
    assert fake.files["folder2024"]["parent"] == dest_id  # this one moved...
    members = {p.get("emailAddress") or p.get("domain") for p in fake.perms[dest_id]}
    assert {
        "lead@example.com",
        "dana@example.com",
        "finance@example.com",
        "example.com",
    } <= members  # ...with access
    with pytest.raises(MigrationError, match="Verification did not pass"):
        first.delete_source(plan, verification, "Finance Team")

    fake.failing_moves.clear()
    second = migrator(fake, tmp_path / "2")
    plan2 = second.plan(SOURCE, ARCHIVE)
    assert plan2.existing_folder_id == dest_id
    assert plan2.total_items == 4  # 3 already moved + 1 left in the source
    _, verification2 = second.execute(plan2, resume=True)
    assert verification2.passed, verification2.checks
    assert len(fake.perms[dest_id]) == 4  # nobody granted twice
    second.delete_source(plan2, verification2, "Finance Team")
    assert SOURCE not in fake.drives


def test_resume_without_an_existing_folder_is_refused(tmp_path):
    m = migrator(setup(), tmp_path)
    with pytest.raises(MigrationError, match="no folder named"):
        m.execute(m.plan(SOURCE, ARCHIVE), resume=True)


def test_skipped_members_must_really_have_access(tmp_path):
    fake = setup()
    # dana is a writer on the source but has NO access to the archive drive
    m = migrator(fake, tmp_path, skip=("it-lead@example.com", ADMIN, "dana@example.com"))
    _, verification = m.execute(m.plan(SOURCE, ARCHIVE))
    [failed] = [c for c in verification.checks if not c["ok"]]
    assert failed["check"] == "Skipped members have access through the destination"
    assert (failed["expected"], failed["actual"]) == (3, 2)


def test_failing_to_remove_temp_access_warns_instead_of_crashing(tmp_path):
    fake = setup(admin_member=False)
    messages = []
    m = Migrator(fake, ADMIN, tmp_path / "run", echo=messages.append)
    m.plan(SOURCE, ARCHIVE, allow_temp_access=True)
    fake.fail_removals = True
    assert m.remove_temp_access() is False
    assert any(msg.startswith("WARNING: could not remove") for msg in messages)
