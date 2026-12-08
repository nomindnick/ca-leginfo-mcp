"""ingest/sanity.py check_db() against a real mini build.

The mini DB (built from tests/fixtures/mini/) is far below production
floors BY DESIGN: the point of these tests is that the gate catches a
too-small artifact while the content-quality checks (spot checks, text
coverage, key normalization) still pass on the real records it contains.
"""

import datetime
import shutil
import sqlite3
import zlib
from pathlib import Path

import pytest

from ingest.build import build_current_db
from ingest.sanity import check_db

UTC = datetime.UTC


@pytest.fixture(scope="module")
def mini_db(mini_zip, tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("sanity_db") / "current.db"
    build_current_db(mini_zip, out)
    return out


@pytest.fixture(scope="module")
def bare_db(mini_zip, tmp_path_factory) -> Path:
    """A build without FTS and without analysis text extraction."""
    out = tmp_path_factory.mktemp("sanity_bare") / "bare.db"
    build_current_db(mini_zip, out, fts=False, analysis_text=False)
    return out


@pytest.fixture(scope="module")
def base_report(mini_db):
    return check_db(mini_db)


def by_name(report) -> dict:
    names = [c.name for c in report.checks]
    assert len(names) == len(set(names)), f"duplicate check names: {names}"
    return {c.name: c for c in report.checks}


def _meta_dates(db: Path) -> tuple[datetime.datetime, datetime.datetime]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        meta = dict(con.execute("SELECT key, value FROM meta"))
    finally:
        con.close()
    parse = lambda v: datetime.datetime.strptime(
        v, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    return parse(meta["law_extract_date"]), parse(meta["bill_extract_date"])


# -- absolute floors ------------------------------------------------------

def test_gate_fails_on_mini_floors(base_report):
    checks = by_name(base_report)
    floor = checks["law_section >= 160000"]
    assert floor.level == "fail" and not floor.ok
    assert base_report.ok is False


def test_all_bill_floors_fail_too(base_report):
    checks = by_name(base_report)
    for name in ("bill >= 1000", "bill_version >= 1000",
                 "bill_version_text >= 1000", "bill_history >= 10000",
                 "bill_analysis >= 1000", "bill_section_ref >= 20000",
                 "bill_version_authors >= 1000"):
        assert not checks[name].ok, name


def test_codes_floor_passes(base_report):
    # The mini fixture carries the full 30-row codes table.
    assert checks_ok(base_report, "codes table 25..35 rows")


def checks_ok(report, name: str) -> bool:
    return by_name(report)[name].ok


# -- content checks pass on real records ----------------------------------

def test_spot_checks_pass(base_report):
    checks = by_name(base_report)
    for name in ("spot: EDC 44955", "spot: PEN 187", "spot: GOV 54950",
                 "spot: CONS Art. I, Sec. 1"):
        assert checks[name].ok, f"{name}: {checks[name].detail}"


def test_statute_text_coverage_passes(base_report):
    checks = by_name(base_report)
    assert checks["statute text coverage >= 99.9%"].ok
    assert checks["section_num_norm complete"].ok


def test_cons_key_check_fails_only_on_count(base_report, mini_db):
    # The check requires >= 300 CONS rows; mini has only a handful — but
    # every one of them must already use the article-scoped key form, so
    # the failure is purely about count, not key shape.
    check = by_name(base_report)["CONS sections use article-scoped keys"]
    assert check.level == "fail" and not check.ok
    con = sqlite3.connect(f"file:{mini_db}?mode=ro", uri=True)
    try:
        total, keyed = con.execute(
            """SELECT count(*),
                      sum(section_num_norm LIKE 'Art. %, Sec. %')
               FROM law_section WHERE law_code='CONS'""").fetchone()
    finally:
        con.close()
    assert total > 0 and keyed == total


def test_fts_checks_pass(base_report):
    checks = by_name(base_report)
    assert checks["FTS query returns hits"].ok
    assert checks["FTS row count == law_section"].ok
    assert "law_fts present" not in checks  # only reported when missing


def test_meta_present(base_report):
    assert checks_ok(base_report, "meta present")


# -- previous-DB non-regression -------------------------------------------

PREV_COUNT_CHECKS = tuple(
    f"{t} >= 98% of previous"
    for t in ("law_section", "bill", "bill_version", "bill_version_text",
              "bill_history", "bill_analysis", "bill_section_ref"))
PREV_DATE_CHECKS = ("law_extract_date not older than previous",
                    "bill_extract_date not older than previous")


def test_previous_identical_passes(mini_db, tmp_path):
    prev = tmp_path / "previous.db"
    shutil.copy(mini_db, prev)
    checks = by_name(check_db(mini_db, previous=prev))
    for name in PREV_COUNT_CHECKS + PREV_DATE_CHECKS:
        assert checks[name].ok, f"{name}: {checks[name].detail}"


def test_previous_inflated_fails_regression(mini_db, tmp_path):
    prev = tmp_path / "previous.db"
    shutil.copy(mini_db, prev)
    con = sqlite3.connect(prev)
    try:
        # Double the row counts of two tables: the new DB now has < 98%
        # of the "previous" artifact's rows.
        con.execute("INSERT INTO law_section SELECT * FROM law_section")
        con.execute("INSERT INTO bill SELECT * FROM bill")
        # And pretend the previous artifact had fresher law data.
        con.execute("""UPDATE meta SET value='2099-01-01 00:00:00'
                       WHERE key='law_extract_date'""")
        con.commit()
    finally:
        con.close()

    checks = by_name(check_db(mini_db, previous=prev))
    assert not checks["law_section >= 98% of previous"].ok
    assert not checks["bill >= 98% of previous"].ok
    assert not checks["law_extract_date not older than previous"].ok
    # Untouched tables and dates still pass.
    assert checks["bill_history >= 98% of previous"].ok
    assert checks["bill_extract_date not older than previous"].ok


def test_no_previous_means_no_regression_checks(base_report):
    checks = by_name(base_report)
    for name in PREV_COUNT_CHECKS + PREV_DATE_CHECKS:
        assert name not in checks


# -- bill version text (V2, SPEC §11) -------------------------------------

VERSION_TEXT_CHECK = "version text >= 99% of versions with lobs"


def test_version_text_coverage_passes(base_report):
    check = by_name(base_report)[VERSION_TEXT_CHECK]
    assert check.level == "fail" and check.ok, check.detail


def test_gutted_version_text_trips_the_gate(mini_db, tmp_path):
    """Rows present but every body extracted to nothing — the state the
    builder actually produces under an extractor regression, since it
    stores zlib.compress(b"") (8 non-NULL bytes), never NULL — must
    block upload: tools 8–10 would serve nothing."""
    db = tmp_path / "gutted.db"
    shutil.copy(mini_db, db)
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE bill_version_text SET text_zlib=?",
                    (zlib.compress(b""),))
        con.commit()
    finally:
        con.close()
    check = by_name(check_db(db))[VERSION_TEXT_CHECK]
    assert check.level == "fail" and not check.ok


def test_one_lost_body_is_enough_to_trip_the_gate(mini_db, tmp_path):
    """15/16 = 93.75% sits between 0.9 and 0.99 — this pins the actual
    SPEC §11 threshold, which the 0%/100% cases alone do not."""
    db = tmp_path / "one_lost.db"
    shutil.copy(mini_db, db)
    con = sqlite3.connect(db)
    try:
        con.execute("""UPDATE bill_version_text SET text_zlib=NULL
                       WHERE rowid = (SELECT min(rowid)
                                      FROM bill_version_text)""")
        con.commit()
    finally:
        con.close()
    check = by_name(check_db(db))[VERSION_TEXT_CHECK]
    assert not check.ok
    assert check.detail == "15/16"


def test_rekeyed_version_text_does_not_count(mini_db, tmp_path):
    """Coverage is per lobbed VERSION, joined on bill_version_id — a
    table full of blobs under keys that match nothing must count zero,
    pinning the join against a bare row-count regression."""
    db = tmp_path / "rekeyed.db"
    shutil.copy(mini_db, db)
    con = sqlite3.connect(db)
    try:
        con.execute("""UPDATE bill_version_text
                       SET bill_version_id = bill_version_id || 'X'""")
        con.commit()
    finally:
        con.close()
    check = by_name(check_db(db))[VERSION_TEXT_CHECK]
    assert not check.ok
    assert check.detail == "0/16"


def test_first_night_previous_artifact_lacks_the_table(mini_db, tmp_path):
    """The first post-V2-deploy nightly gates against a previous
    artifact that predates bill_version_text: that must surface as the
    warn-level 'missing in previous' note, never block the upload."""
    prev = tmp_path / "previous.db"
    shutil.copy(mini_db, prev)
    con = sqlite3.connect(prev)
    try:
        con.execute("DROP TABLE bill_version_text")
        con.commit()
    finally:
        con.close()
    checks = by_name(check_db(mini_db, previous=prev))
    transition = checks["bill_version_text >= 98% of previous"]
    assert transition.level == "warn" and not transition.ok
    assert "missing in previous" in transition.detail
    for name in PREV_COUNT_CHECKS + PREV_DATE_CHECKS:
        if name != "bill_version_text >= 98% of previous":
            assert checks[name].ok, f"{name}: {checks[name].detail}"


def test_v1_artifact_without_version_text_table(mini_db, tmp_path):
    """A pre-V2 artifact trips the gate via the floor check; the
    coverage check must skip, not crash, on the missing table."""
    db = tmp_path / "v1.db"
    shutil.copy(mini_db, db)
    con = sqlite3.connect(db)
    try:
        con.execute("DROP TABLE bill_version_text")
        con.commit()
    finally:
        con.close()
    checks = by_name(check_db(db))
    floor = checks["bill_version_text >= 1000"]
    assert floor.level == "fail" and not floor.ok
    assert VERSION_TEXT_CHECK not in checks


# -- freshness (now= parameter) -------------------------------------------

def test_freshness_fresh(mini_db):
    _law_dt, bill_dt = _meta_dates(mini_db)
    # Just after the bill extract: bill age ~1d; law age is <= that
    # (negative if the law extract is later), so both are in-window.
    checks = by_name(check_db(mini_db, now=bill_dt + datetime.timedelta(days=1)))
    law = checks["law_extract_date within 40d"]
    bill = checks["bill_extract_date within 21d"]
    assert law.level == "warn" and law.ok, law.detail
    assert bill.level == "warn" and bill.ok, bill.detail


def test_freshness_stale(mini_db):
    _, bill_dt = _meta_dates(mini_db)
    checks = by_name(check_db(mini_db,
                              now=bill_dt + datetime.timedelta(days=400)))
    assert not checks["law_extract_date within 40d"].ok
    assert not checks["bill_extract_date within 21d"].ok


def test_freshness_is_warn_level_only(mini_db, base_report):
    # Stale data alone never flips the gate: freshness is warn-level.
    _, bill_dt = _meta_dates(mini_db)
    stale = check_db(mini_db, now=bill_dt + datetime.timedelta(days=400))
    fail_names = {c.name for c in stale.checks if c.level == "fail" and not c.ok}
    assert "law_extract_date within 40d" not in fail_names
    assert "bill_extract_date within 21d" not in fail_names


# -- expect_analysis_text -------------------------------------------------

ANALYSIS_CHECKS = ("analysis_text table present",
                   "analysis text >= 95% of analyses")


def test_analysis_text_checked_by_default(base_report):
    checks = by_name(base_report)
    assert checks["analysis text >= 95% of analyses"].ok
    assert "analysis_text table present" not in checks  # table exists


def test_expect_analysis_text_false_skips_checks(mini_db):
    checks = by_name(check_db(mini_db, expect_analysis_text=False))
    for name in ANALYSIS_CHECKS:
        assert name not in checks


def test_missing_analysis_table_fails_unless_relaxed(bare_db):
    strict = by_name(check_db(bare_db))
    missing = strict["analysis_text table present"]
    assert missing.level == "fail" and not missing.ok
    # bare_db also skipped FTS: that failure is independent of relaxation.
    assert not strict["law_fts present"].ok

    relaxed = by_name(check_db(bare_db, expect_analysis_text=False))
    for name in ANALYSIS_CHECKS:
        assert name not in relaxed
    assert not relaxed["law_fts present"].ok


# -- session turnover (Dec 2026: the gate blocked every night after the
#    2025-26 session ended) -----------------------------------------------

def _copy_with_meta(src: Path, dest: Path, sql: tuple[str, ...] = (),
                    **meta: str) -> Path:
    shutil.copy(src, dest)
    con = sqlite3.connect(dest)
    try:
        for stmt in sql:
            con.execute(stmt)
        for key, value in meta.items():
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                        (key, value))
        con.commit()
    finally:
        con.close()
    return dest


def test_rollover_skips_bill_regression_but_keeps_statutes_gated(
        mini_db, tmp_path):
    """2025-26 -> 2027-28: the new session's handful of bills must not be
    compared with the finished session's thousands — but statutes don't
    roll over, so a shrunken law_section still fails."""
    new = _copy_with_meta(mini_db, tmp_path / "new.db",
                          session_year="20272028")
    prev = _copy_with_meta(
        mini_db, tmp_path / "prev.db",
        ("INSERT INTO bill SELECT * FROM bill",
         "INSERT INTO bill_history SELECT * FROM bill_history",
         "INSERT INTO law_section SELECT * FROM law_section"),
        session_year="20252026", bill_extract_date="2099-01-01 00:00:00")
    checks = by_name(check_db(new, previous=prev))
    assert checks["session_year not older than previous"].ok
    for name in ("bill >= 98% of previous",
                 "bill_history >= 98% of previous",
                 "bill_extract_date not older than previous"):
        assert checks[name].ok and checks[name].level == "warn", name
        assert "rollover" in checks[name].detail
    law = checks["law_section >= 98% of previous"]
    assert law.level == "fail" and not law.ok


def test_older_session_than_previous_fails(mini_db, tmp_path):
    prev = _copy_with_meta(mini_db, tmp_path / "prev.db",
                           session_year="20272028")
    check = by_name(check_db(mini_db, previous=prev))[
        "session_year not older than previous"]
    assert check.level == "fail" and not check.ok


def test_same_session_bills_still_regression_gated(mini_db, tmp_path):
    prev = _copy_with_meta(mini_db, tmp_path / "prev.db",
                           ("INSERT INTO bill SELECT * FROM bill",))
    checks = by_name(check_db(mini_db, previous=prev))
    assert checks["bill >= 98% of previous"].level == "fail"
    assert not checks["bill >= 98% of previous"].ok


def _fallback_pair(mini_db, tmp_path, lag_days: int):
    _law, bill_dt = _meta_dates(mini_db)
    newer = (bill_dt + datetime.timedelta(days=lag_days)).strftime(
        "%Y-%m-%d %H:%M:%S")
    new = _copy_with_meta(mini_db, tmp_path / "new.db",
                          bill_source="pubinfo_2025.zip")
    prev = _copy_with_meta(mini_db, tmp_path / "prev.db",
                           bill_source="daily.zip", bill_extract_date=newer)
    return new, prev


def test_session_zip_fallback_tolerates_a_short_bill_lag(mini_db, tmp_path):
    """Between sine die and the new session the daily zip is empty, so
    bills come from the weekly session zip — which may trail the last
    daily-built artifact by a few days. Warned, not blocked."""
    new, prev = _fallback_pair(mini_db, tmp_path, lag_days=3)
    check = by_name(check_db(new, previous=prev))[
        "bill_extract_date not older than previous"]
    assert check.level == "warn" and not check.ok
    assert "session zip" in check.detail


def test_session_zip_fallback_long_lag_still_fails(mini_db, tmp_path):
    new, prev = _fallback_pair(mini_db, tmp_path, lag_days=30)
    check = by_name(check_db(new, previous=prev))[
        "bill_extract_date not older than previous"]
    assert check.level == "fail" and not check.ok


def test_daily_source_bill_lag_still_fails(mini_db, tmp_path):
    _law, bill_dt = _meta_dates(mini_db)
    newer = (bill_dt + datetime.timedelta(days=1)).strftime(
        "%Y-%m-%d %H:%M:%S")
    new = _copy_with_meta(mini_db, tmp_path / "new.db",
                          bill_source="daily.zip")
    prev = _copy_with_meta(mini_db, tmp_path / "prev.db",
                           bill_source="daily.zip", bill_extract_date=newer)
    check = by_name(check_db(new, previous=prev))[
        "bill_extract_date not older than previous"]
    assert check.level == "fail" and not check.ok


def test_new_session_relaxes_bill_floors_only(mini_db, tmp_path):
    new = _copy_with_meta(mini_db, tmp_path / "new.db",
                          session_year="20272028")
    early = by_name(check_db(
        new, now=datetime.datetime(2026, 12, 10, tzinfo=UTC)))
    assert early["bill >= 1"].ok
    assert early["bill_history >= 0"].ok
    assert not early["law_section >= 160000"].ok  # statutes never relax
    assert "new-session bill floors" in early

    later = by_name(check_db(
        new, now=datetime.datetime(2027, 4, 2, tzinfo=UTC)))
    assert "bill >= 1000" in later and not later["bill >= 1000"].ok
    assert "new-session bill floors" not in later
