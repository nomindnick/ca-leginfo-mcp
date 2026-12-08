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
4. Takes the session's final bill status and history from the last
   published current.db on R2 (--final-bills-from to use a local copy,
   --no-final-bills to skip). The session zip is frozen before sine die
   is processed: the 2025 zip (last modified Nov 30 05:26 UTC) lacked
   1,812 end-of-session actions and showed 1,503 dead bills as "In
   Committee Process". current.db stays on the outgoing session until
   the archive holds it (deploy/nightly.py), so its last build carries
   the session's final record. Only ``bill`` and ``bill_history`` are
   replaced — every other bill table matched it exactly in 2025 — and
   only when the bill sets match and current.db's data is not older.
5. Verifies: the session built without error, holds bills, and no
   earlier session went missing.
6. Copies the current R2 archive.db to archive-backup-YYYYMMDD.db, then
   uploads the new one with a ``sessions`` metadata list, plus
   reports/archive-YYYYMMDD.json.

The nightly reads that metadata: once it lists the outgoing session,
current.db may roll over to the new one (see deploy/nightly.py). The
server's refresher installs the new archive.db within REFRESH_HOURS,
ahead of any rolled-over current.db; restart the server service to
load it right away.

--dry-run stops after step 5.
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


class FinalBillsError(RuntimeError):
    """The final-status source can't be applied to this session."""


FINAL_TABLES = ("bill", "bill_history")


def apply_final_bills(archive: Path, final_db: Path, session: str) -> str:
    """Replace ``session``'s bill and bill_history rows in ``archive`` with
    those of ``final_db`` (the last published current.db). Returns a
    one-line summary; raises FinalBillsError when the source doesn't fit.
    Skips (and says so) when the archive's rows are the newer ones."""
    sy = f"{session}{int(session) + 1}"
    con = sqlite3.connect(f"file:{archive}", uri=True)
    try:
        con.execute("ATTACH DATABASE ? AS fin",
                    (f"file:{final_db}?mode=ro",))
        row = con.execute("SELECT value FROM fin.meta "
                          "WHERE key='session_year'").fetchone()
        if not row or row[0] != sy:
            raise FinalBillsError(
                f"{final_db.name} is session {row and row[0]}, not {sy}")
        extract = (con.execute("SELECT value FROM fin.meta "
                               "WHERE key='bill_extract_date'").fetchone()
                   or [None])[0]
        for t in FINAL_TABLES:
            mine = [r[1] for r in con.execute(f"PRAGMA main.table_info({t})")]
            theirs = [r[1] for r in con.execute(
                f"PRAGMA fin.table_info({t})")]
            if mine != theirs:
                raise FinalBillsError(f"{t} columns differ: {mine} vs "
                                      f"{theirs}")
        ids = "SELECT bill_id FROM {db}.bill WHERE session_year=?"
        only_a = con.execute(
            f"SELECT count(*) FROM ({ids.format(db='main')} EXCEPT "
            f"{ids.format(db='fin')})", (sy, sy)).fetchone()[0]
        only_f = con.execute(
            f"SELECT count(*) FROM ({ids.format(db='fin')} EXCEPT "
            f"{ids.format(db='main')})", (sy, sy)).fetchone()[0]
        if only_a or only_f:
            raise FinalBillsError(
                f"bill sets differ: {only_a} only in the archive, {only_f} "
                f"only in {final_db.name}")
        newest = "SELECT max(trans_update) FROM {db}.bill WHERE session_year=?"
        a_new = con.execute(newest.format(db="main"), (sy,)).fetchone()[0]
        f_new = con.execute(newest.format(db="fin"), (sy,)).fetchone()[0]
        if (f_new or "") < (a_new or ""):
            return (f"final bills skipped: archive data ({a_new}) is newer "
                    f"than {final_db.name} ({f_new})")
        in_session = f"bill_id IN ({ids.format(db='main')})"
        before = con.execute(
            f"SELECT count(*) FROM main.bill_history WHERE {in_session}",
            (sy,)).fetchone()[0]
        with con:
            con.execute(f"DELETE FROM main.bill_history WHERE {in_session}",
                        (sy,))
            con.execute(
                "INSERT INTO main.bill_history SELECT * FROM fin.bill_history"
                f" WHERE bill_id IN ({ids.format(db='fin')})", (sy,))
            changed = con.execute(
                """SELECT count(*) FROM main.bill a JOIN fin.bill f
                   USING (bill_id) WHERE a.session_year=? AND
                   a.current_status IS NOT f.current_status""",
                (sy,)).fetchone()[0]
            con.execute("DELETE FROM main.bill WHERE session_year=?", (sy,))
            con.execute("INSERT INTO main.bill SELECT * FROM fin.bill "
                        "WHERE session_year=?", (sy,))
            after = con.execute(
                f"SELECT count(*) FROM main.bill_history WHERE {in_session}",
                (sy,)).fetchone()[0]
            con.execute(
                "UPDATE session_coverage SET value=? WHERE session_year=? "
                "AND key='rows_bill_history'", (str(after), session))
            con.execute(
                "INSERT OR REPLACE INTO meta VALUES (?,?)",
                (f"final_bills_{session}",
                 json.dumps({"source": final_db.name,
                             "bill_extract_date": extract})))
    finally:
        con.close()
    return (f"final bills from {final_db.name} (bill extract {extract}): "
            f"bill_history {before} -> {after}, {changed} bill statuses "
            "updated")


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
    ap.add_argument("--final-bills-from", type=Path,
                    help="local current.db for the session's final bill "
                    "status (default: the last published one on R2)")
    ap.add_argument("--no-final-bills", action="store_true",
                    help="keep the session zip's bill status and history")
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
    final_note = "skipped (--no-final-bills)"
    if not args.no_final_bills:
        final = args.final_bills_from
        if final is None:
            final = args.work / "final-current.db"
            r2sync.download(s3, "current.db", final, only_if_changed=False)
        try:
            final_note = apply_final_bills(archive, final, args.session)
        except FinalBillsError as e:
            log.error("FINAL BILLS FAILED: %s — fix the source, or pass "
                      "--no-final-bills to keep the session zip's status", e)
            log.error("archive.db NOT published")
            return 1
    log.info("%s", final_note)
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
             "final_bills": final_note,
             "report": json.loads(report.to_json())},
            backup=not args.no_backup)
    log.info("published archive.db with sessions %s — the server loads "
             "it within 6 h, or restart its service now", sessions)
    return 0


if __name__ == "__main__":
    sys.exit(main())
