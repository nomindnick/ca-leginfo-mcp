"""Add a finished session to archive.db and publish it to R2.

Run once per biennial rollover, on a machine with ~15 GB free (the
4.7 GB archive, the multi-GB session zip, and build scratch) and the
four R2_* variables set (the same values as on Railway)::

    pip install -e '.[deploy]'
    python -m deploy.publish_archive --session 2025

What it does, in order — nothing on R2 changes until every check passes:

1. Downloads archive.db from R2 into --work — every run, even when a
   local copy exists: an earlier dry run or failed verify leaves that
   copy modified, and both the build and the "no session lost" check
   must start from what R2 actually holds.
2. Downloads pubinfo_<session>.zip from the Legislature (or uses --zip).
   Run it after the session zip's first Sunday refresh past sine die, so
   the final actions are in it.
3. Appends the session (the build-archive --resume path: sessions already
   in the archive are left untouched; a re-run skips a session that's
   already done).
4. Verifies: the session built without error, holds bills, and no
   earlier session went missing.
5. Copies the current R2 archive.db to archive-backup-YYYYMMDD.db, then
   uploads the new one with a ``sessions`` metadata list, plus
   reports/archive-YYYYMMDD.json.

The nightly reads that metadata: once it lists the outgoing session,
current.db may roll over to the new one (see deploy/nightly.py). The
server's refresher installs the new archive.db within REFRESH_HOURS,
ahead of any rolled-over current.db; restart the server service to
load it right away.

--dry-run stops after step 4.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from deploy import nightly, r2sync
from ingest.archive import build_archive_db

log = logging.getLogger("deploy.publish_archive")


def archive_sessions_in(db: Path) -> list[str]:
    """Start years recorded in archive.db's meta (empty if none)."""
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT value FROM meta WHERE key='sessions'").fetchone()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return json.loads(row[0]) if row and row[0] else []


def verify(db: Path, session: str, before: list[str], report) -> list[str]:
    """Problems that must block the upload (empty list = good)."""
    problems = []
    failed = [s for s, _err in report.failed_sessions if s == session]
    if failed:
        problems.append(f"session {session} failed to build: "
                        f"{report.failed_sessions}")
    after = archive_sessions_in(db)
    if session not in after:
        problems.append(f"session {session} missing from archive meta "
                        f"(has {after})")
    lost = sorted(set(before) - set(after))
    if lost:
        problems.append(f"sessions lost from the archive: {lost}")
    sy = f"{session}{int(session) + 1}"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        bills = con.execute("SELECT count(*) FROM bill WHERE session_year=?",
                            (sy,)).fetchone()[0]
        versions = con.execute(
            """SELECT count(*) FROM bill_version v JOIN bill b
               USING (bill_id) WHERE b.session_year=?""",
            (sy,)).fetchone()[0]
    finally:
        con.close()
    if bills == 0:
        problems.append(f"no {sy} bills in the archive")
    if versions < bills:
        problems.append(f"{sy}: {versions} versions for {bills} bills")
    log.info("verify %s: %d bills, %d versions; archive sessions %s",
             sy, bills, versions, after)
    return problems


def publish(s3, db: Path, sessions: list[str], report_body: dict, *,
            backup: bool = True) -> None:
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    bucket = r2sync.bucket()
    if backup and r2sync.remote_etag(s3, "archive.db"):
        key = f"archive-backup-{stamp}.db"
        log.info("backing up r2://%s/archive.db -> %s", bucket, key)
        s3.copy({"Bucket": bucket, "Key": "archive.db"}, bucket, key)
    r2sync.upload(s3, db, "archive.db",
                  metadata={"sessions": ",".join(sessions)})
    s3.put_object(Bucket=bucket, Key=f"reports/archive-{stamp}.json",
                  Body=json.dumps(report_body).encode())


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="python -m deploy.publish_archive",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("--session", required=True,
                    help="start year of the finished session, e.g. 2025")
    ap.add_argument("--work", type=Path, default=Path("archive-work"),
                    help="scratch directory (default ./archive-work)")
    ap.add_argument("--zip", type=Path,
                    help="use this local pubinfo_<session>.zip")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--no-backup", action="store_true",
                    help="skip the R2 copy of the old archive.db")
    ap.add_argument("--dry-run", action="store_true",
                    help="build and verify locally; upload nothing")
    args = ap.parse_args(argv)
    if not (len(args.session) == 4 and args.session.isdigit()
            and int(args.session) % 2 == 1):
        ap.error("--session is a session's odd start year, e.g. 2025")
    if args.zip and args.zip.name != f"pubinfo_{args.session}.zip":
        ap.error(f"--zip must be named pubinfo_{args.session}.zip")

    args.work.mkdir(parents=True, exist_ok=True)
    archive = args.work / "archive.db"
    s3 = r2sync.client()
    r2sync.download(s3, "archive.db", archive, only_if_changed=False)
    before = archive_sessions_in(archive)
    log.info("archive currently holds %s", before)

    zip_path = args.zip
    if zip_path is None:
        zip_path = args.work / f"pubinfo_{args.session}.zip"
        nightly.fetch(zip_path.name, zip_path, conditional=True)

    report = build_archive_db([zip_path], archive, resume=True,
                              workers=args.workers)
    problems = verify(archive, args.session, before, report)
    if problems:
        for p in problems:
            log.error("VERIFY FAILED: %s", p)
        log.error("archive.db NOT published")
        return 1
    sessions = archive_sessions_in(archive)
    if args.dry_run:
        log.info("dry run: verified %s; nothing uploaded", sessions)
        return 0
    publish(s3, archive, sessions,
            {"session_added": args.session, "sessions": sessions,
             "report": json.loads(report.to_json())},
            backup=not args.no_backup)
    log.info("published archive.db with sessions %s — the server loads "
             "it within 6 h, or restart its service now", sessions)
    return 0


if __name__ == "__main__":
    sys.exit(main())
