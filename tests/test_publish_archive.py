"""deploy/publish_archive.py: append a finished session to archive.db,
verify, and publish with the ``sessions`` metadata the nightly's
rollover guard reads. R2 is faked; the archive build is real."""

import shutil
import sqlite3
from pathlib import Path

import pytest

from deploy import publish_archive, r2sync
from ingest.archive import build_archive_db


class _FakeS3:
    def __init__(self, objects: dict[str, Path]):
        self.objects = objects  # the "R2" bucket: key -> local file
        self.uploads, self.copies, self.puts = [], [], []
        self.downloads = 0

    # r2sync.download / remote_etag
    class exceptions:
        ClientError = Exception

    def head_object(self, Bucket, Key):
        return {"ETag": '"v1"'}

    def download_file(self, bucket, key, dest):
        if key == "archive.db":
            self.downloads += 1
        shutil.copy(self.objects[key], dest)

    # publish
    def copy(self, src, bucket, key):
        self.copies.append((src["Key"], key))

    def upload_file(self, src, bucket, key, ExtraArgs=None):
        self.uploads.append((key, (ExtraArgs or {}).get("Metadata")))

    def put_object(self, Bucket, Key, Body):
        self.puts.append(Key)



def _final_current_db(archive_zips_dir, tmp_path) -> Path:
    """A stand-in for the last published current.db of session 1999-2000:
    the zip's bill rows plus the sine-die record the zip lacks (one bill
    "Died", with its final history action)."""
    zip_build = tmp_path / "zip1999.db"
    build_archive_db([archive_zips_dir / "pubinfo_1999.zip"], zip_build,
                     workers=2)
    final = tmp_path / "final-current.db"
    con = sqlite3.connect(final)
    con.execute("ATTACH DATABASE ? AS z", (str(zip_build),))
    con.execute("CREATE TABLE bill AS SELECT * FROM z.bill "
                "WHERE session_year='19992000'")
    con.execute("""CREATE TABLE bill_history AS SELECT h.* FROM
                   z.bill_history h JOIN z.bill b USING (bill_id)
                   WHERE b.session_year='19992000'""")
    bill_id = con.execute("SELECT min(bill_id) FROM bill").fetchone()[0]
    con.execute("UPDATE bill SET current_status='Died', "
                "trans_update='2000-11-30 15:00:00' WHERE bill_id=?",
                (bill_id,))
    cols = [r[1] for r in con.execute("PRAGMA table_info(bill_history)")]
    vals = {c: None for c in cols}
    vals.update(bill_id=bill_id, action_date="2000-11-30 00:00:00",
                action="Died at Desk.")
    con.execute(f"INSERT INTO bill_history VALUES "
                f"({','.join('?' * len(cols))})", [vals[c] for c in cols])
    con.execute("CREATE TABLE meta(key PRIMARY KEY, value)")
    con.executemany("INSERT INTO meta VALUES (?,?)", [
        ("session_year", "19992000"),
        ("bill_extract_date", "2000-11-30 16:33:16")])
    con.commit()
    con.close()
    return final


@pytest.fixture
def r2_with_1989(archive_zips_dir, tmp_path, monkeypatch):
    remote = tmp_path / "remote.db"
    build_archive_db([archive_zips_dir / "pubinfo_1989.zip"], remote,
                     workers=2)
    s3 = _FakeS3({"archive.db": remote,
                  "current.db": _final_current_db(archive_zips_dir,
                                                  tmp_path)})
    monkeypatch.setattr(r2sync, "client", lambda: s3)
    monkeypatch.setenv("R2_BUCKET", "test")
    return s3


def test_appends_session_and_publishes_with_metadata(
        r2_with_1989, archive_zips_dir, tmp_path):
    work = tmp_path / "work"
    rc = publish_archive.main([
        "--session", "1999", "--work", str(work), "--workers", "2",
        "--zip", str(archive_zips_dir / "pubinfo_1999.zip")])
    assert rc == 0
    assert publish_archive.archive_sessions_in(work / "archive.db") == [
        "1989", "1999"]
    s3 = r2_with_1989
    assert s3.copies and s3.copies[0][0] == "archive.db"
    assert s3.copies[0][1].startswith("archive-backup-")
    assert s3.uploads == [("archive.db", {"sessions": "1989,1999"})]
    assert s3.puts and s3.puts[0].startswith("reports/archive-")


def _history(db: Path, action: str) -> int:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("SELECT count(*) FROM bill_history WHERE action=?",
                           (action,)).fetchone()[0]
    finally:
        con.close()


def _died(db: Path) -> int:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("SELECT count(*) FROM bill WHERE session_year="
                           "'19992000' AND current_status='Died'"
                           ).fetchone()[0]
    finally:
        con.close()


def test_final_bill_status_comes_from_last_current_db(
        r2_with_1989, archive_zips_dir, tmp_path):
    """Dec 2026: the session zip was frozen before sine die, so the
    archive would have shown dead bills as still in committee. The last
    published current.db carries the final record."""
    work = tmp_path / "w"
    assert publish_archive.main([
        "--session", "1999", "--work", str(work), "--workers", "2",
        "--zip", str(archive_zips_dir / "pubinfo_1999.zip")]) == 0
    archive = work / "archive.db"
    assert _history(archive, "Died at Desk.") == 1
    assert _died(archive) >= 1
    con = sqlite3.connect(f"file:{archive}?mode=ro", uri=True)
    try:
        cov = con.execute(
            """SELECT value FROM session_coverage WHERE session_year='1999'
               AND key='rows_bill_history'""").fetchone()[0]
        n = con.execute(
            """SELECT count(*) FROM bill_history h JOIN bill b
               USING (bill_id) WHERE b.session_year='19992000'""").fetchone()[0]
        assert cov == str(n)
        assert con.execute("SELECT value FROM meta WHERE "
                           "key='final_bills_1999'").fetchone()
        # Earlier sessions untouched.
        assert con.execute("SELECT count(*) FROM bill WHERE "
                           "session_year='19891990'").fetchone()[0] > 0
    finally:
        con.close()


def test_no_final_bills_keeps_zip_status(r2_with_1989, archive_zips_dir,
                                         tmp_path):
    work = tmp_path / "w"
    assert publish_archive.main([
        "--session", "1999", "--work", str(work), "--workers", "2",
        "--no-final-bills",
        "--zip", str(archive_zips_dir / "pubinfo_1999.zip")]) == 0
    assert _history(work / "archive.db", "Died at Desk.") == 0


def test_final_bills_from_wrong_session_blocks_upload(
        r2_with_1989, archive_zips_dir, tmp_path):
    """After a rollover the last current.db is the NEW session: it can't
    supply the outgoing one's final record, and silently skipping would
    publish the frozen zip's status."""
    final = r2_with_1989.objects["current.db"]
    con = sqlite3.connect(final)
    con.execute("UPDATE meta SET value='20012002' WHERE key='session_year'")
    con.commit()
    con.close()
    assert publish_archive.main([
        "--session", "1999", "--work", str(tmp_path / "w"),
        "--workers", "2",
        "--zip", str(archive_zips_dir / "pubinfo_1999.zip")]) == 1
    assert not r2_with_1989.uploads


def test_final_bills_with_different_bill_set_blocks_upload(
        r2_with_1989, archive_zips_dir, tmp_path):
    final = r2_with_1989.objects["current.db"]
    con = sqlite3.connect(final)
    con.execute("DELETE FROM bill WHERE bill_id=(SELECT max(bill_id) "
                "FROM bill)")
    con.commit()
    con.close()
    assert publish_archive.main([
        "--session", "1999", "--work", str(tmp_path / "w"),
        "--workers", "2",
        "--zip", str(archive_zips_dir / "pubinfo_1999.zip")]) == 1
    assert not r2_with_1989.uploads


def test_dry_run_uploads_nothing(r2_with_1989, archive_zips_dir, tmp_path):
    rc = publish_archive.main([
        "--session", "1999", "--work", str(tmp_path / "w"), "--dry-run",
        "--workers", "2",
        "--zip", str(archive_zips_dir / "pubinfo_1999.zip")])
    assert rc == 0
    assert not r2_with_1989.uploads and not r2_with_1989.copies


def test_rerun_after_dry_run_starts_from_r2_copy(
        r2_with_1989, archive_zips_dir, tmp_path):
    """Review finding: the dry run modified the local archive.db but its
    .etag sidecar still matched R2, so the real run skipped the download
    and published (and verified against) the stale local build."""
    work = tmp_path / "w"
    argv = ["--session", "1999", "--work", str(work), "--workers", "2",
            "--zip", str(archive_zips_dir / "pubinfo_1999.zip")]
    assert publish_archive.main([*argv, "--dry-run"]) == 0
    assert publish_archive.main(argv) == 0
    s3 = r2_with_1989
    assert s3.downloads == 2
    assert s3.uploads == [("archive.db", {"sessions": "1989,1999"})]


def test_broken_session_zip_blocks_upload(r2_with_1989, tmp_path):
    bad = tmp_path / "pubinfo_1999.zip"
    bad.write_bytes(b"not a zip")
    rc = publish_archive.main([
        "--session", "1999", "--work", str(tmp_path / "w"),
        "--zip", str(bad)])
    assert rc == 1
    assert not r2_with_1989.uploads


def test_rejects_even_or_mismatched_session(r2_with_1989, tmp_path):
    with pytest.raises(SystemExit):
        publish_archive.main(["--session", "2026"])
    with pytest.raises(SystemExit):
        publish_archive.main(["--session", "2025",
                              "--zip", str(tmp_path / "pubinfo_2023.zip")])
