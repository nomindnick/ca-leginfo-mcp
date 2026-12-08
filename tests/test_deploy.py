"""Unit tests for the deploy layer's pure logic (network calls are
exercised only in the live deployment, not here)."""

from pathlib import Path

import pytest

from deploy import nightly, r2sync
from server.ratelimit import RateLimitMiddleware

# --- nightly helpers -----------------------------------------------------

def test_newest_law_zip_from_index():
    html = ('<a href="pubinfo_2023.zip">x</a> <a href="pubinfo_2025.zip">'
            '</a> <a href="pubinfo_daily_Mon.zip"></a>'
            '<a href="pubinfo_1989.zip"></a>')
    assert nightly._newest_law_zip(html) == "pubinfo_2025.zip"


def test_newest_law_zip_empty_index_raises():
    with pytest.raises(RuntimeError):
        nightly._newest_law_zip("<html>maintenance</html>")


def test_last_modified_parsing():
    import email.utils

    hdr = "Wed, 05 Aug 2026 04:23:11 GMT"
    ts = nightly._last_modified({"Last-Modified": hdr})
    assert email.utils.formatdate(ts, usegmt=True) == hdr
    assert nightly._last_modified({}) is None


def test_law_zip_modified_from_sidecar(tmp_path):
    """LEG-8: the fetch sidecar's HTTP date becomes the meta timestamp;
    a missing or garbled sidecar degrades to None, never raises; a
    zoneless HTTP date is UTC per RFC 9110 (never container-local)."""
    zip_path = tmp_path / "pubinfo_2025.zip"
    assert nightly.law_zip_modified(zip_path) is None
    sidecar = tmp_path / "pubinfo_2025.zip.lastmod"
    sidecar.write_text("Mon, 03 Aug 2026 04:25:31 GMT\n")
    assert nightly.law_zip_modified(zip_path) == "2026-08-03 04:25:31"
    sidecar.write_text("Mon, 03 Aug 2026 04:25:31")  # no zone -> UTC
    assert nightly.law_zip_modified(zip_path) == "2026-08-03 04:25:31"
    sidecar.write_text("not a date")
    assert nightly.law_zip_modified(zip_path) is None


def _default_fetch(name, dest, *, conditional=False):
    dest.write_bytes(b"zip")
    if conditional:
        dest.with_name(dest.name + ".lastmod").write_text(
            "Mon, 03 Aug 2026 04:25:31 GMT")
    return True


def _nightly_harness(tmp_path, monkeypatch, fetch=_default_fetch):
    """Stub every side effect of nightly.main(); returns the kwargs
    build_current_db was called with."""
    from types import SimpleNamespace

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(nightly, "detect_law_zip_name",
                        lambda: "pubinfo_2025.zip")
    monkeypatch.setattr(nightly, "fetch", fetch)
    monkeypatch.setattr(nightly, "freshest_daily", lambda: ("Mon", 0.0))
    monkeypatch.setattr(nightly, "zip_bill_session", lambda p: "20252026")
    monkeypatch.setattr(nightly, "archive_sessions", lambda: None)
    (tmp_path / "current.db").write_bytes(b"last night")
    monkeypatch.setattr(nightly, "db_session",
                        lambda p: "20252026" if p.exists() else None)
    seen = {}

    def fake_build(law_zip, out, **kw):
        seen.update(kw)
        out.write_bytes(b"db")
        return SimpleNamespace(to_json=lambda: "{}",
                               law_extract_date="L",
                               bill_extract_date="B")

    monkeypatch.setattr(nightly, "build_current_db", fake_build)
    monkeypatch.setattr(nightly, "check_db",
                        lambda *a, **k: SimpleNamespace(
                            ok=True, checks=[], warnings=[],
                            to_json=lambda: "{}"))
    monkeypatch.setenv("R2_BUCKET", "test")
    monkeypatch.setattr(nightly.r2sync, "client", lambda: SimpleNamespace(
        put_object=lambda **k: None))
    monkeypatch.setattr(nightly.r2sync, "upload",
                        lambda s3, src, key: None)
    return seen


def test_nightly_main_threads_law_source_modified(tmp_path, monkeypatch):
    """LEG-8's single integration point: main() must pass the sidecar
    timestamp into build_current_db (round-1 adversarial finding: with
    the kwarg deleted, the suite stayed green)."""
    seen = _nightly_harness(tmp_path, monkeypatch)
    assert nightly.main() == 0
    assert seen["law_source_modified"] == "2026-08-03 04:25:31"


def test_nightly_survives_missing_incremental(tmp_path, monkeypatch):
    """The 2026-08-10 crash: pubinfo_[Day].zip 404'd after both big
    downloads succeeded. The incremental is optional — the build must
    proceed without it, never die on it."""
    import urllib.error

    def fetch(name, dest, *, conditional=False):
        if name == "pubinfo_Mon.zip":
            raise urllib.error.HTTPError(name, 404, "Not Found", None,
                                         None)
        return _default_fetch(name, dest, conditional=conditional)

    seen = _nightly_harness(tmp_path, monkeypatch, fetch)
    assert nightly.main() == 0
    assert seen["incremental_zip"] is None


def test_nightly_law_fetch_failure_uses_cached_zip(tmp_path, monkeypatch):
    """A failed weekly law-zip download builds from the cached copy
    when one exists — and stays fatal when none does (no law data is
    not a servable artifact)."""
    import urllib.error

    def fetch(name, dest, *, conditional=False):
        if conditional:
            raise urllib.error.HTTPError(name, 500, "boom", None, None)
        return _default_fetch(name, dest, conditional=conditional)

    (tmp_path / "pubinfo_2025.zip").write_bytes(b"cached")
    seen = _nightly_harness(tmp_path, monkeypatch, fetch)
    assert nightly.main() == 0
    assert seen  # build ran, from the cached zip

    empty = tmp_path / "empty"
    empty.mkdir()
    _nightly_harness(empty, monkeypatch, fetch)
    with pytest.raises(urllib.error.HTTPError):
        nightly.main()


def test_nightly_success_ping(tmp_path, monkeypatch):
    """NIGHTLY_SUCCESS_PING_URL is hit exactly once after a successful
    upload (dead-man's switch); ping failures never fail the build."""
    import urllib.request

    hits = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=None):
        hits.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    _nightly_harness(tmp_path, monkeypatch)
    monkeypatch.setenv("NIGHTLY_SUCCESS_PING_URL", "https://hc.example/p")
    assert nightly.main() == 0
    assert hits == ["https://hc.example/p"]


# --- session turnover ----------------------------------------------------

def _never_called():
    raise AssertionError("archive metadata read on a night with no rollover")


def test_plan_normal_night_uses_daily_without_r2_call():
    assert nightly.plan_bill_source(
        "20252026", "20252026", "20252026", _never_called) == (
            "daily", "daily zip")


def test_plan_empty_daily_falls_back_to_session_zip():
    """Dec 2026: after sine die the daily zip shipped no bills and every
    night failed the gate. Bills now come from the weekly session zip."""
    source, why = nightly.plan_bill_source(
        None, "20252026", "20252026", _never_called)
    assert source == "law"
    assert "no bill data" in why


def test_plan_rollover_allowed_once_archive_holds_outgoing_session():
    source, why = nightly.plan_bill_source(
        "20272028", "20252026", "20252026", lambda: {"1989", "2025"})
    assert source == "daily"
    assert "rollover 20252026 -> 20272028" in why


def test_plan_rollover_deferred_until_archive_holds_outgoing_session():
    """New-session bills arrive before 2025-26 is in archive.db: keep
    current.db on 2025-26 (from its session zip) rather than drop it."""
    for archived in (None, {"1989", "2023"}):
        source, why = nightly.plan_bill_source(
            "20272028", "20252026", "20252026", lambda a=archived: a)
        assert source == "law"
        assert "deferred" in why


def test_plan_rollover_blocked_when_no_outgoing_source_left():
    with pytest.raises(nightly.RolloverBlocked, match="20252026"):
        nightly.plan_bill_source(
            "20272028", "20272028", "20252026", lambda: None)
    # ...unless explicitly forced.
    assert nightly.plan_bill_source(
        "20272028", "20272028", "20252026", lambda: None,
        allow_rollover=True)[0] == "daily"


def test_plan_unknown_previous_session_fails_closed():
    """Review finding: with no readable previous current.db, the guard
    used to assume "no rollover" and let a new-session build (with
    early-session bill floors of 1) publish over the old session."""
    for daily in ("20272028", "20252026", None):
        with pytest.raises(nightly.RolloverBlocked, match="unknown"):
            nightly.plan_bill_source(daily, "20252026", None,
                                     _never_called)
    assert nightly.plan_bill_source(
        "20272028", "20252026", None, _never_called,
        allow_rollover=True)[0] == "daily"


def test_law_zip_session():
    assert nightly.law_zip_session("pubinfo_2025.zip") == "20252026"
    assert nightly.law_zip_session("pubinfo_2027.zip") == "20272028"
    assert nightly.law_zip_session("weird.zip") is None


def test_zip_bill_session(tmp_path, mini_zip):
    assert nightly.zip_bill_session(mini_zip)
    empty = tmp_path / "empty.zip"
    import zipfile
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("BILL_TBL.dat", b"")
    assert nightly.zip_bill_session(empty) is None
    # Unreadable is an error, not "no bills between sessions".
    (tmp_path / "junk.zip").write_bytes(b"not a zip")
    with pytest.raises(RuntimeError, match="junk.zip"):
        nightly.zip_bill_session(tmp_path / "junk.zip")
    truncated = tmp_path / "truncated.zip"
    truncated.write_bytes(mini_zip.read_bytes()[: mini_zip.stat().st_size
                                                 // 2])
    with pytest.raises(RuntimeError):
        nightly.zip_bill_session(truncated)


def test_db_session(tmp_path):
    import sqlite3
    db = tmp_path / "current.db"
    assert nightly.db_session(db) is None
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE meta(key PRIMARY KEY, value)")
    con.execute("INSERT INTO meta VALUES ('session_year', '20252026')")
    con.commit()
    con.close()
    assert nightly.db_session(db) == "20252026"


def test_nightly_empty_daily_builds_bills_from_session_zip(tmp_path,
                                                          monkeypatch):
    seen = _nightly_harness(tmp_path, monkeypatch)
    monkeypatch.setattr(nightly, "zip_bill_session", lambda p: None)
    assert nightly.main() == 0
    assert seen["bill_zip"] is None


def test_nightly_rollover_blocked_exits_1_and_cleans_up(tmp_path,
                                                        monkeypatch):
    seen = _nightly_harness(tmp_path, monkeypatch)
    monkeypatch.setattr(nightly, "detect_law_zip_name",
                        lambda: "pubinfo_2027.zip")
    monkeypatch.setattr(nightly, "zip_bill_session", lambda p: "20272028")
    monkeypatch.setattr(nightly, "db_session", lambda p: "20252026")
    assert nightly.main() == 1
    assert not seen  # nothing built
    assert not (tmp_path / "daily.zip").exists()


def test_nightly_failed_gate_removes_scratch(tmp_path, monkeypatch):
    from types import SimpleNamespace
    _nightly_harness(tmp_path, monkeypatch)
    monkeypatch.setattr(nightly, "check_db",
                        lambda *a, **k: SimpleNamespace(
                            ok=False, checks=[], warnings=[],
                            to_json=lambda: "{}"))
    assert nightly.main() == 1
    for name in ("daily.zip", "incremental.zip", "current.new.db"):
        assert not (tmp_path / name).exists(), name


def test_nightly_restores_missing_current_db_from_r2(tmp_path,
                                                     monkeypatch):
    """Fresh volume: last night's artifact comes back from R2, so the
    rollover guard and the sanity gate still have a previous build."""
    seen = _nightly_harness(tmp_path, monkeypatch)
    (tmp_path / "current.db").unlink()
    pulled = []

    def fake_download(s3, key, dest, *, only_if_changed=True):
        pulled.append(key)
        dest.write_bytes(b"from r2")
        return True

    monkeypatch.setattr(nightly.r2sync, "download", fake_download)
    gate_prev = []
    from types import SimpleNamespace
    monkeypatch.setattr(nightly, "check_db", lambda out, prev: (
        gate_prev.append(prev) or SimpleNamespace(
            ok=True, checks=[], warnings=[], to_json=lambda: "{}")))
    assert nightly.main() == 0
    assert pulled == ["current.db"]
    assert gate_prev == [tmp_path / "current.db"]
    assert seen["bill_zip"] is not None


def test_nightly_without_any_previous_refuses_new_session(tmp_path,
                                                          monkeypatch):
    seen = _nightly_harness(tmp_path, monkeypatch)
    (tmp_path / "current.db").unlink()

    def no_object(s3, key, dest, *, only_if_changed=True):
        raise FileNotFoundError(key)

    monkeypatch.setattr(nightly.r2sync, "download", no_object)
    monkeypatch.setattr(nightly, "zip_bill_session", lambda p: "20272028")
    assert nightly.main() == 1
    assert not seen


def test_fetch_rejects_truncated_download(tmp_path, monkeypatch):
    import io

    class Resp(io.BytesIO):
        def __init__(self, body):
            super().__init__(body)
            self.headers = {"Content-Length": "100", "Last-Modified": ""}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(nightly.urllib.request, "urlopen",
                        lambda req, timeout: Resp(b"x" * 40))
    dest = tmp_path / "daily.zip"
    with pytest.raises(OSError, match="truncated"):
        nightly.fetch("pubinfo_daily_Mon.zip", dest)
    assert not dest.exists()
    assert not (tmp_path / "daily.zip.tmp").exists()


def test_superseded_law_zip_removed(tmp_path, monkeypatch):
    (tmp_path / "pubinfo_2025.zip").write_bytes(b"old")
    (tmp_path / "pubinfo_2025.zip.lastmod").write_text("x")
    _nightly_harness(tmp_path, monkeypatch)
    monkeypatch.setattr(nightly, "detect_law_zip_name",
                        lambda: "pubinfo_2027.zip")
    monkeypatch.setattr(nightly, "zip_bill_session", lambda p: "20272028")
    monkeypatch.setattr(nightly, "archive_sessions", lambda: {"2025"})
    assert nightly.main() == 0
    assert (tmp_path / "pubinfo_2027.zip").exists()
    assert not (tmp_path / "pubinfo_2025.zip").exists()
    assert not (tmp_path / "pubinfo_2025.zip.lastmod").exists()


# --- r2sync etag sidecar -------------------------------------------------

class _FakeClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class _FakeS3:
    class exceptions:
        ClientError = _FakeClientError

    def __init__(self, etag="\"abc\""):
        self.etag = etag
        self.downloads = 0

    def head_object(self, Bucket, Key):
        return {"ETag": self.etag}

    def download_file(self, bucket, key, dest):
        self.downloads += 1
        Path(dest).write_bytes(b"data-" + self.etag.encode())


def test_download_skips_when_etag_matches(tmp_path, monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "test")
    s3 = _FakeS3()
    dest = tmp_path / "current.db"
    assert r2sync.download(s3, "current.db", dest) is True
    assert s3.downloads == 1
    # Same etag: skipped.
    assert r2sync.download(s3, "current.db", dest) is False
    assert s3.downloads == 1
    # New remote etag: re-downloaded.
    s3.etag = "\"def\""
    assert r2sync.download(s3, "current.db", dest) is True
    assert s3.downloads == 2
    # only_if_changed=False forces the transfer.
    assert r2sync.download(s3, "current.db", dest,
                           only_if_changed=False) is True
    assert s3.downloads == 3


def test_download_missing_object_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "test")

    class _Missing(_FakeS3):
        def head_object(self, Bucket, Key):
            raise _FakeClientError("404")

    with pytest.raises(FileNotFoundError):
        r2sync.download(_Missing(), "nope.db", tmp_path / "nope.db")


# --- rate limiter --------------------------------------------------------

def test_rate_limit_window():
    rl = RateLimitMiddleware(None, per_minute=3)
    t = 1000.0
    assert all(rl.allow("a", t + i) for i in range(3))
    assert rl.allow("a", t + 3) is False       # 4th within the window
    assert rl.allow("b", t + 3) is True        # other clients unaffected
    assert rl.allow("a", t + 61.5) is True     # window slid


def test_rate_limit_client_key_from_forwarded_header():
    rl = RateLimitMiddleware(None)
    scope = {"headers": [(b"x-forwarded-for", b"1.2.3.4, 10.0.0.1")],
             "client": ("10.0.0.9", 1234)}
    assert rl._client(scope) == "1.2.3.4"
    assert rl._client({"headers": [], "client": ("10.0.0.9", 1)}) == "10.0.0.9"


# --- server refresher ----------------------------------------------------

def _run_refresher(tmp_path, monkeypatch, download, ticks=2):
    from deploy import boot

    class Stop(Exception):
        pass

    n = {"sleeps": 0}

    def sleep(_):
        n["sleeps"] += 1
        if n["sleeps"] > ticks:
            raise Stop

    monkeypatch.setattr(boot.time, "sleep", sleep)
    monkeypatch.setattr(boot.r2sync, "client", lambda: object())
    monkeypatch.setattr(boot.r2sync, "download", download)
    with pytest.raises(Stop):
        boot.refresher(tmp_path, 6)


def test_refresher_installs_new_archive_before_current(tmp_path,
                                                       monkeypatch):
    """Review finding: archive.db used to sync only at boot, so after
    publish_archive the server could serve a rolled-over current.db
    beside an archive without the outgoing session."""
    calls = []
    _run_refresher(tmp_path, monkeypatch,
                   lambda s3, key, dest: calls.append(key) or True)
    assert calls == ["archive.db", "current.db"] * 2


def test_refresher_holds_current_when_archive_fails(tmp_path, monkeypatch):
    calls = []

    def download(s3, key, dest):
        calls.append(key)
        if key == "archive.db":
            raise OSError("No space left on device")
        return True

    _run_refresher(tmp_path, monkeypatch, download)
    assert calls == ["archive.db", "archive.db"]
