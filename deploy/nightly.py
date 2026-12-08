"""Nightly current.db rebuild (SPEC §3): stateless and drift-free.

Every run: pick the freshest ``pubinfo_daily_[Day].zip`` (complete bill
data, ~1 GB, written ~04:30 UTC after each legislative day), reuse the
cached Sunday ``pubinfo_YYYY.zip`` for law tables (conditional GET — only
re-downloaded when the Legislature refreshes it), grab the matching small
``pubinfo_[Day].zip`` incremental (in case it ever ships LAW tables —
expected around January), build a fresh DB, gate it with the sanity
checks against last night's artifact, and upload to R2 on PASS. Never
merges into an existing DB.

Freshness probing HEADs all seven daily names and takes the newest
Last-Modified — immune to timezone/day-boundary arithmetic. The session
zip name is auto-detected from the site index (``pubinfo_2025.zip`` →
``pubinfo_2027.zip`` at rollover) unless CA_LEGINFO_LAW_ZIP pins it.

Session turnover (the two-year session ends Nov 30 of even years; the
next convenes the first Monday of December): the daily zip goes empty
between the two, so bills fall back to the weekly session zip and
statutes keep updating. When the daily first carries the NEW session's
bills, current.db rolls over to it — but only once archive.db (whose R2
object carries a ``sessions`` metadata list, written by
``deploy.publish_archive``) holds the outgoing session, so its bills
never vanish from the server. Until then current.db stays on the old
session, built from its session zip. ALLOW_SESSION_ROLLOVER=1 skips that
guard.

Exit code 0 only on a gated, uploaded artifact — Railway surfaces cron
failures.
"""

from __future__ import annotations

import email.utils
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from deploy import r2sync
from ingest import datfile
from ingest.build import build_current_db
from ingest.sanity import check_db
from ingest.tables import BILL_TABLES

log = logging.getLogger("deploy.nightly")

BASE = "https://downloads.leginfo.legislature.ca.gov"
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
STALE_HOURS = 40  # freshest daily older than this → warn (holiday gaps)
_UA = {"User-Agent": "ca-leginfo-mcp ingest (bulk-data channel)"}


def _head(url: str) -> tuple[int, dict]:
    req = urllib.request.Request(url, method="HEAD", headers=_UA)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {})


def _last_modified(headers: dict) -> float | None:
    lm = headers.get("Last-Modified")
    return email.utils.parsedate_to_datetime(lm).timestamp() if lm else None


def freshest_daily() -> tuple[str, float]:
    """(day name, last-modified epoch) of the newest daily zip."""
    best: tuple[str, float] | None = None
    for day in DAYS:
        status, headers = _head(f"{BASE}/pubinfo_daily_{day}.zip")
        lm = _last_modified(headers) if status == 200 else None
        if lm and (best is None or lm > best[1]):
            best = (day, lm)
    if best is None:
        raise RuntimeError("no pubinfo_daily_*.zip reachable")
    age_h = (time.time() - best[1]) / 3600
    log.info("freshest daily: %s (%.1f h old)", best[0], age_h)
    if age_h > STALE_HOURS:
        log.warning("freshest daily is %.0f h old — holiday gap or "
                    "publisher outage; building anyway", age_h)
    return best


def _newest_law_zip(index_html: str) -> str:
    years = re.findall(r'href="pubinfo_(\d{4})\.zip"', index_html)
    if not years:
        raise RuntimeError("could not find any pubinfo_YYYY.zip in index")
    return f"pubinfo_{max(years)}.zip"


def detect_law_zip_name() -> str:
    """Newest pubinfo_YYYY.zip on the site index (session rollover-proof)."""
    pinned = os.environ.get("CA_LEGINFO_LAW_ZIP")
    if pinned:
        return pinned
    req = urllib.request.Request(BASE + "/", headers=_UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return _newest_law_zip(resp.read().decode("utf-8", errors="replace"))


def fetch(name: str, dest: Path, *, conditional: bool = False) -> bool:
    """Streaming download of BASE/name -> dest (tmp + atomic replace).

    With ``conditional``, sends If-Modified-Since from the sidecar of the
    previous fetch and returns False on 304 — that's what makes the
    Sunday law zip a weekly download instead of a nightly one.
    """
    url = f"{BASE}/{name}"
    sidecar = dest.with_name(dest.name + ".lastmod")
    headers = dict(_UA)
    if conditional and dest.exists() and sidecar.exists():
        headers["If-Modified-Since"] = sidecar.read_text().strip()
    req = urllib.request.Request(url, headers=headers)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            got = 0
            with open(tmp, "wb") as f:
                while chunk := resp.read(1 << 22):
                    f.write(chunk)
                    got += len(chunk)
            lm = resp.headers.get("Last-Modified", "")
            want = resp.headers.get("Content-Length")
            if want is not None and want.isdigit() and int(want) != got:
                raise OSError(f"{name}: truncated download ({got} of "
                              f"{want} bytes)")
    except urllib.error.HTTPError as e:
        tmp.unlink(missing_ok=True)
        if e.code == 304:
            log.info("%s not modified — using cached copy", name)
            return False
        raise
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, dest)
    if lm:
        sidecar.write_text(lm)
    log.info("downloaded %s (%d MB)", name,
             dest.stat().st_size // 1_000_000)
    return True


def law_zip_modified(law_zip: Path) -> str | None:
    """The publisher's timestamp of the law zip actually consumed
    ("YYYY-MM-DD HH:MM:SS" UTC), from the fetch sidecar — mirror
    recency, distinct from the data's own extract dates (LEG-8). A 304
    keeps the previous sidecar, which is exactly right: the cached copy
    is still the one published then."""
    sidecar = law_zip.with_name(law_zip.name + ".lastmod")
    if not sidecar.exists():
        return None
    raw = sidecar.read_text().strip()
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (ValueError, TypeError):
        log.warning("unparseable .lastmod sidecar: %r", raw)
        return None
    if dt.tzinfo is None:
        # An HTTP date without a zone is UTC by RFC 9110; astimezone()
        # on a naive datetime would reinterpret it in container-local
        # time instead.
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# session turnover
# ---------------------------------------------------------------------------

class RolloverBlocked(RuntimeError):
    """The new session can't replace the old one in current.db yet."""


_BILL = next(t for t in BILL_TABLES if t.name == "bill")
_SY_COL = _BILL.columns.index("session_year")


def zip_bill_session(zip_path: Path) -> str | None:
    """Newest session_year in the zip's BILL_TBL.dat, or None when the zip
    carries no bill rows. Cheap: the bill table is a few MB even in a
    full session zip.

    A zip that can't be read raises: a truncated or corrupt download
    must fail the night, not pass for the empty between-sessions daily
    (which would quietly swap in week-old bills from the session zip)."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            name = f"{_BILL.dat}.dat"
            if name not in zf.namelist():
                return None
            rows = datfile.parse_bytes(zf.read(name))
    except (zipfile.BadZipFile, OSError) as e:
        raise RuntimeError(
            f"could not read bills from {zip_path.name}: {e!r}") from e
    years = [r[_SY_COL] for r in rows
             if len(r) == len(_BILL.columns) and r[_SY_COL]]
    return max(years) if years else None


def law_zip_session(law_name: str) -> str | None:
    """"pubinfo_2025.zip" -> "20252026"."""
    m = re.fullmatch(r"pubinfo_(\d{4})\.zip", law_name)
    return f"{m.group(1)}{int(m.group(1)) + 1}" if m else None


def db_session(db: Path) -> str | None:
    """session_year from a built current.db's meta, or None."""
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT value FROM meta WHERE key='session_year'").fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.warning("could not read session from %s: %r", db, e)
        return None
    return row[0] if row and row[0] else None


def archive_sessions() -> set[str] | None:
    """Session start years archive.db holds, from the ``sessions`` user
    metadata deploy.publish_archive puts on the R2 object. None when the
    object or the metadata is absent (an archive published before this
    marker existed — treated as not holding the outgoing session)."""
    s3 = r2sync.client()
    try:
        head = s3.head_object(Bucket=r2sync.bucket(), Key="archive.db")
    except Exception as e:  # noqa: BLE001 — missing object or transient
        log.warning("archive.db metadata unavailable: %r", e)
        return None
    raw = (head.get("Metadata") or {}).get("sessions")
    if not raw:
        return None
    return {y.strip() for y in raw.split(",") if y.strip()}


def plan_bill_source(daily_sy: str | None, law_sy: str | None,
                     prev_sy: str | None, archived, *,
                     allow_rollover: bool = False) -> tuple[str, str]:
    """Pick where tonight's bill tables come from: ("daily" | "law", why).

    ``archived`` is a zero-arg callable returning archive_sessions() —
    only consulted when a rollover is actually pending, so ordinary
    nights make no extra R2 call. Raises RolloverBlocked when the new
    session has arrived, the archive lacks the outgoing one, and no
    source for the outgoing session's bills is left — and when
    ``prev_sy`` is unknown, since then a rollover can't be ruled out.
    """
    if daily_sy is None:
        source, sy = "law", law_sy
        why = ("daily zip carries no bill data (normal between sine die "
               "and the new session) — bills from the weekly session zip")
    else:
        source, sy = "daily", daily_sy
        why = "daily zip"
    if prev_sy is None and not allow_rollover:
        # No readable last-published current.db (main() already tried
        # R2). Fail closed: guessing "no rollover" here is exactly how
        # a new-session build would slip past the guard.
        raise RolloverBlocked(
            "the previous current.db's session is unknown (none locally "
            "or on R2, or unreadable), so a session rollover can't be "
            "ruled out. Set ALLOW_SESSION_ROLLOVER=1 for a first build.")
    if not (prev_sy and sy and sy > prev_sy):
        return source, why
    # A rollover is pending: sy is a newer session than current.db's.
    if allow_rollover:
        return source, f"{why}; rollover {prev_sy} -> {sy} (forced)"
    held = archived() or set()
    if prev_sy[:4] in held:
        return source, (f"{why}; rollover {prev_sy} -> {sy} — archive "
                        f"already holds {prev_sy}")
    if law_sy == prev_sy:
        return "law", (f"rollover to {sy} deferred: archive.db does not "
                       f"hold {prev_sy} yet — keeping {prev_sy} bills "
                       "from its session zip")
    raise RolloverBlocked(
        f"session {sy} has started but archive.db does not hold {prev_sy} "
        f"and the {prev_sy} session zip is no longer the law source — "
        "publishing tonight would drop those bills. Add the session with "
        "`python -m deploy.publish_archive`, or set "
        "ALLOW_SESSION_ROLLOVER=1 to roll over anyway.")


def remove_stale_law_zips(work: Path, keep: str) -> None:
    """Delete superseded pubinfo_YYYY.zip copies (multi-GB each) from the
    5 GB volume once the newer session zip is in place."""
    for old in work.glob("pubinfo_[0-9][0-9][0-9][0-9].zip"):
        if old.name != keep:
            log.info("removing superseded %s", old.name)
            old.unlink(missing_ok=True)
            old.with_name(old.name + ".lastmod").unlink(missing_ok=True)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    work = Path(os.environ.get("DATA_DIR", "/data"))
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    law_name = detect_law_zip_name()
    law_zip = work / law_name
    try:
        fetch(law_name, law_zip, conditional=True)
    except Exception as e:  # cached copy beats no build
        if not law_zip.exists():
            raise
        log.warning("law zip fetch failed (%r) — building from the "
                    "cached copy", e)
    law_modified = law_zip_modified(law_zip)

    if law_zip.exists():
        remove_stale_law_zips(work, keep=law_name)

    day, _ = freshest_daily()
    daily_zip = work / "daily.zip"
    inc_zip = work / "incremental.zip"
    out_tmp = work / "current.new.db"
    try:
        return _build_and_publish(work, t0, law_zip, law_modified, day,
                                  daily_zip, inc_zip, out_tmp)
    finally:
        # ~1 GB of scratch on a 5 GB volume: never leave it behind, on
        # failure least of all (a failed night must not shrink the room
        # the next night has).
        daily_zip.unlink(missing_ok=True)
        inc_zip.unlink(missing_ok=True)
        out_tmp.unlink(missing_ok=True)


def _build_and_publish(work: Path, t0: float, law_zip: Path,
                       law_modified: str | None, day: str,
                       daily_zip: Path, inc_zip: Path | None,
                       out_tmp: Path) -> int:
    fetch(f"pubinfo_daily_{day}.zip", daily_zip)  # no bills, no build
    try:
        fetch(f"pubinfo_{day}.zip", inc_zip)
    except Exception as e:  # noqa: BLE001 — the incremental is optional
        # The small per-day zip exists only in case LAW tables ever ship
        # mid-week (expected around January); the publisher rotates it
        # and a 404 is routine near day boundaries. Crashing here lost
        # the 2026-08-10 run after both big downloads had succeeded.
        log.warning("incremental pubinfo_%s.zip unavailable (%r) — "
                    "building without it", day, e)
        inc_zip = None

    previous = work / "current.db"
    if not previous.exists():
        # Fresh or replaced volume: last night's artifact is on R2. It's
        # both the rollover guard's notion of the current session and
        # the sanity gate's non-regression base.
        try:
            r2sync.download(r2sync.client(), "current.db", previous,
                            only_if_changed=False)
            log.info("no local current.db — restored last published "
                     "artifact from R2")
        except Exception as e:  # noqa: BLE001 — guard fails closed below
            log.warning("could not restore current.db from R2: %r", e)
    try:
        source, why = plan_bill_source(
            zip_bill_session(daily_zip), law_zip_session(law_zip.name),
            db_session(previous), archive_sessions,
            allow_rollover=os.environ.get("ALLOW_SESSION_ROLLOVER") == "1")
    except RolloverBlocked as e:
        log.error("ROLLOVER BLOCKED — artifact not built: %s", e)
        return 1
    log.info("bill source: %s (%s)", source, why)

    out_tmp.unlink(missing_ok=True)
    report = build_current_db(
        law_zip, out_tmp,
        bill_zip=daily_zip if source == "daily" else None,
        incremental_zip=inc_zip, law_source_modified=law_modified)

    sanity = check_db(out_tmp, previous if previous.exists() else None)
    for c in sanity.checks:
        if not c.ok:
            log.warning("[%s] %s: %s", c.level, c.name, c.detail)
    if not sanity.ok:
        log.error("SANITY GATE FAILED — artifact not uploaded")
        print(sanity.to_json())
        return 1
    log.info("sanity PASS (%d warnings)", len(sanity.warnings))

    s3 = r2sync.client()
    r2sync.upload(s3, out_tmp, "current.db")
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    body = json.dumps({
        "bill_source": {"source": source, "why": why},
        "report": json.loads(report.to_json()),
        "sanity": json.loads(sanity.to_json()),
    }).encode()
    s3.put_object(Bucket=r2sync.bucket(),
                  Key=f"reports/current-{stamp}.json", Body=body)

    os.replace(out_tmp, previous)  # becomes tomorrow's non-regression base
    log.info("nightly complete in %.0f s (law %s, bills %s)",
             time.time() - t0, report.law_extract_date,
             report.bill_extract_date)
    ping = os.environ.get("NIGHTLY_SUCCESS_PING_URL")
    if ping:
        # Dead-man's switch (e.g. healthchecks.io): a missed ping means
        # the cron never ran or never finished — the failure class
        # /health/fresh can only surface after the artifact goes stale.
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(ping, headers=_UA),
                    timeout=30):
                pass
        except Exception as e:  # noqa: BLE001 — never fail a good build
            log.warning("success ping failed: %r", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
