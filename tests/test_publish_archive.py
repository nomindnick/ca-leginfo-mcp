"""deploy/publish_archive.py: append a finished session to archive.db,
verify, and publish with the ``sessions`` metadata the nightly's
rollover guard reads. R2 is faked; the archive build is real."""

import shutil
from pathlib import Path

import pytest

from deploy import publish_archive, r2sync
from ingest.archive import build_archive_db


class _FakeS3:
    def __init__(self, remote: Path | None):
        self.remote = remote  # the "R2" archive.db
        self.uploads, self.copies, self.puts = [], [], []
        self.downloads = 0

    # r2sync.download / remote_etag
    class exceptions:
        ClientError = Exception

    def head_object(self, Bucket, Key):
        return {"ETag": '"v1"'}

    def download_file(self, bucket, key, dest):
        self.downloads += 1
        shutil.copy(self.remote, dest)

    # publish
    def copy(self, src, bucket, key):
        self.copies.append((src["Key"], key))

    def upload_file(self, src, bucket, key, ExtraArgs=None):
        self.uploads.append((key, (ExtraArgs or {}).get("Metadata")))

    def put_object(self, Bucket, Key, Body):
        self.puts.append(Key)


@pytest.fixture
def r2_with_1989(archive_zips_dir, tmp_path, monkeypatch):
    remote = tmp_path / "remote.db"
    build_archive_db([archive_zips_dir / "pubinfo_1989.zip"], remote,
                     workers=2)
    s3 = _FakeS3(remote)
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
