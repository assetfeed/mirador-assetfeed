import io
import json
import threading
from pathlib import Path

import pytest

from mirador_assetfeed import plugin
from mirador_assetfeed.plugin import (
    FetchError,
    Panel,
    Row,
    Settings,
    build_frame,
    clean,
    parse_series,
    read_watchlist,
    resolve,
    sort_rows,
    sparkline,
    summarize,
)


def settings(tmp_path, **kw):
    return Settings(watchlist=tmp_path / "watchlist.toml", state_dir=tmp_path / "state", **kw)


def series(values, start_day=1):
    return [(f"2026-12-{start_day + i:02d}", v) for i, v in enumerate(values)]


# watchlist ---------------------------------------------------------------

def test_watchlist_is_read_and_normalised(tmp_path):
    path = tmp_path / "watchlist.toml"
    path.write_text('symbols = ["aapl", " BTC-USD ", "AAPL", ""]\n')
    assert read_watchlist(path) == ["AAPL", "BTC-USD"]


def test_watchlist_missing_or_broken_is_empty(tmp_path):
    assert read_watchlist(tmp_path / "none.toml") == []
    bad = tmp_path / "bad.toml"
    bad.write_text("symbols = [")
    assert read_watchlist(bad) == []
    odd = tmp_path / "odd.toml"
    odd.write_text('symbols = "AAPL"\n')
    assert read_watchlist(odd) == []


def test_watchlist_file_is_never_modified(tmp_path):
    path = tmp_path / "watchlist.toml"
    path.write_text('symbols = ["AAPL"]\n')
    before = path.read_bytes()
    read_watchlist(path)
    assert path.read_bytes() == before


# symbol mapping ------------------------------------------------------------

@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("AAPL", ("stock", "AAPL")),
        ("nvda", ("stock", "NVDA")),
        ("BTC-USD", ("crypto", "bitcoin")),
        ("ETH-USD", ("crypto", "ethereum")),
        ("EURUSD=X", None),
        ("^GSPC", None),
        ("SHIB-USD", None),
        ("BRK.B", None),
    ],
)
def test_resolve(symbol, expected):
    assert resolve(symbol) == expected


def test_resolve_uses_own_mapping_first():
    assert resolve("SHIB-USD", {"SHIB-USD": "crypto:shiba-inu"}) == ("crypto", "shiba-inu")
    assert resolve("AAPL", {"AAPL": "nope"}) is None


# API answer ------------------------------------------------------------------

def body(identifier="AAPL", values=(1, 2, 3)):
    return {
        "success": True,
        "data": {
            "asset": {"identifier": identifier},
            "series": [{"date": f"2026-12-0{i + 1}", "value": v} for i, v in enumerate(values)],
        },
    }


def test_parse_series_reads_points():
    assert parse_series(body(), "AAPL") == [("2026-12-01", 1.0), ("2026-12-02", 2.0), ("2026-12-03", 3.0)]


def test_parse_series_rejects_a_substituted_asset():
    with pytest.raises(FetchError):
        parse_series(body("Ripple USD"), "ripple")


@pytest.mark.parametrize("bad", [None, [], {"success": False}, {"success": True}, {"success": True, "data": {"series": "x"}}])
def test_parse_series_rejects_bad_shapes(bad):
    with pytest.raises(FetchError):
        parse_series(bad, "AAPL")


def test_parse_series_keeps_missing_values_as_none():
    out = parse_series({"success": True, "data": {"series": [{"date": "2026-12-01", "value": None}]}}, "X")
    assert out == [("2026-12-01", None)]


# maths -------------------------------------------------------------------

def test_summarize_flags_a_spike(tmp_path):
    s = settings(tmp_path)
    points = series([100] * 13 + [350, 999])  # last day (the 15th) is today and partial
    row = summarize("AAPL", points, "2026-12-15", s)
    assert row.status == "ok" and row.last == 350 and row.loud
    assert row.ratio == pytest.approx(3.5)


def test_summarize_ignores_todays_partial_day(tmp_path):
    s = settings(tmp_path)
    points = series([100] * 14 + [5000])
    row = summarize("AAPL", points, "2026-12-15", s)
    assert row.last == 100 and not row.loud


def test_summarize_needs_min_mentions(tmp_path):
    s = settings(tmp_path, min_mentions=20)
    row = summarize("X", series([1] * 13 + [9]), "2026-12-15", s)
    assert row.ratio == pytest.approx(9.0) and not row.loud


def test_summarize_short_history_has_no_ratio(tmp_path):
    row = summarize("X", series([5, 5, 5, 5]), "2026-12-15", settings(tmp_path))
    assert row.status == "ok" and row.ratio is None and not row.loud


def test_summarize_no_data(tmp_path):
    s = settings(tmp_path)
    assert summarize("X", [], "2026-12-15", s).status == "no data"
    assert summarize("X", series([1, 2]), "2026-12-15", s).status == "no data"
    assert summarize("X", series([1, 2, None]), "2026-12-15", s).status == "no data"


def test_summarize_zero_average_does_not_divide(tmp_path):
    row = summarize("X", series([0] * 13 + [50]), "2026-12-15", settings(tmp_path))
    assert row.ratio is None and not row.loud


def test_sparkline_shape():
    assert sparkline([]) == ""
    assert sparkline([None, None]) == ""
    assert sparkline([1, 1, 1]) == "▄▄▄"
    line = sparkline([1, None, 10])
    assert line[0] == "▁" and line[1] == " " and line[2] == "█"


def test_sort_puts_loud_first_then_ratio_then_errors():
    rows = [Row("B", "no data"), Row("C", "ok", 10, 1.0), Row("A", "ok", 10, 3.0, loud=True), Row("D", "ok", 10, 2.0)]
    assert [r.symbol for r in sort_rows(rows)] == ["A", "D", "C", "B"]


# frames: must satisfy Mirador's rules ---------------------------------------

HOST_KEYS = {"q", "Tab", "BackTab", "?", "w", "m", "t", "1", "2", "3", "4", "5", "6", "7", "8", "9"}


def all_strings(frame):
    for line in frame.get("lines", []):
        for sp in line.get("spans", []):
            yield sp["text"]
    yield frame.get("title", "")
    yield frame.get("counter", "")


def kwargs(**over):
    base = dict(has_key=True, entering_key=False, typed=0, loading=False, updated="10:00", message=None, watchlist_found=True)
    base.update(over)
    return base


@pytest.mark.parametrize(
    "extra",
    [
        dict(),
        dict(has_key=False),
        dict(entering_key=True, typed=5),
        dict(loading=True, updated=None),
        dict(message="offline"),
        dict(watchlist_found=False),
    ],
)
def test_frames_follow_the_protocol(extra):
    rows = [Row("AAPL", "ok", 120, 3.2, "▁▂▃", True), Row("ZZZ", "no data")]
    frame = build_frame(3, rows, **kwargs(**extra))
    assert frame["type"] == "frame" and frame["revision"] == 3
    for text in all_strings(frame):
        assert not any(ord(c) < 32 or 127 <= ord(c) < 160 for c in text)
    for binding in frame.get("bindings", []):
        assert binding["key"] not in HOST_KEYS
    for key in frame["input"]["keys"]:
        assert key not in HOST_KEYS
    assert len(json.dumps(frame).encode()) < 1_000_000


def test_key_entry_frame_captures_input_and_hides_the_key():
    frame = build_frame(1, [], **kwargs(entering_key=True, typed=6))
    assert frame["input"]["capture"] is True and frame["input"]["paste"] is True
    text = " ".join(all_strings(frame))
    assert "******" in text


def test_clean_removes_control_characters():
    assert clean("a\tb\x1b[31mc\n") == "a b [31mc "


# the key ---------------------------------------------------------------------

def test_key_is_saved_privately_and_read_back(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    s = settings(tmp_path)
    assert plugin.read_key(s) == ""
    assert plugin.save_key(s, "demo-key-123")
    assert plugin.read_key(s) == "demo-key-123"
    assert ((s.state_dir / "key").stat().st_mode & 0o077) == 0


def test_environment_key_wins(tmp_path, monkeypatch):
    s = settings(tmp_path)
    plugin.save_key(s, "from-file")
    monkeypatch.setenv("ASSETFEED_API_KEY", "from-env")
    assert plugin.read_key(s) == "from-env"


def test_key_never_appears_in_frames_or_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "SECRET-VALUE-XYZ")
    (tmp_path / "watchlist.toml").write_text('symbols = ["AAPL"]\n')
    sent = []
    panel = Panel(settings(tmp_path), sent.append, lambda *a: series([100] * 13 + [400, 1]))
    panel.today = lambda: "2026-12-15"
    panel._refresh(False)
    dump = json.dumps(sent) + (tmp_path / "state" / "cache.json").read_text()
    assert "SECRET-VALUE-XYZ" not in dump


# panel -----------------------------------------------------------------------

def make_panel(tmp_path, monkeypatch, fetcher, symbols='["AAPL", "BTC-USD", "EURUSD=X"]'):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    (tmp_path / "watchlist.toml").write_text(f"symbols = {symbols}\n")
    sent = []
    panel = Panel(settings(tmp_path), sent.append, fetcher)
    panel.today = lambda: "2026-12-15"
    return panel, sent


def test_refresh_builds_rows_and_announces_once(tmp_path, monkeypatch):
    calls = []

    def fetcher(kind, identifier, days, key):
        calls.append((kind, identifier, days, key))
        return series([100] * 13 + [400, 1]) if identifier == "AAPL" else series([50] * 14 + [50])

    panel, sent = make_panel(tmp_path, monkeypatch, fetcher)
    panel._refresh(False)
    assert [c[:2] for c in calls] == [("stock", "AAPL"), ("crypto", "bitcoin")]
    by_symbol = {r.symbol: r for r in panel.rows}
    assert by_symbol["AAPL"].loud and not by_symbol["BTC-USD"].loud
    assert by_symbol["EURUSD=X"].status == "not covered"
    watches = [m for m in sent if m["type"] == "watch"]
    assert len(watches) == 1 and "AAPL" in watches[0]["text"]
    panel._refresh(False)
    assert len([m for m in sent if m["type"] == "watch"]) == 1
    assert len(calls) == 2  # second run came from the cache


def test_forced_refresh_asks_again(tmp_path, monkeypatch):
    calls = []
    panel, _ = make_panel(tmp_path, monkeypatch, lambda *a: calls.append(a) or series([10] * 15), '["AAPL"]')
    panel._refresh(False)
    panel._refresh(True)
    assert len(calls) == 2


def test_rejected_key_stops_early_and_says_so(tmp_path, monkeypatch):
    calls = []

    def fetcher(*a):
        calls.append(a)
        raise FetchError("key rejected")

    panel, sent = make_panel(tmp_path, monkeypatch, fetcher)
    panel._refresh(False)
    assert len(calls) == 1
    assert panel.message == "key rejected"
    assert any("key rejected" in t for t in all_strings(sent[-1]))


def test_offline_marks_symbols_and_continues(tmp_path, monkeypatch):
    def fetcher(*a):
        raise FetchError("offline")

    panel, _ = make_panel(tmp_path, monkeypatch, fetcher)
    panel._refresh(False)
    assert {r.symbol: r.status for r in panel.rows}["AAPL"] == "offline"
    assert panel.message == "offline"


def test_no_data_for_one_symbol_does_not_stop_others(tmp_path, monkeypatch):
    def fetcher(kind, identifier, days, key):
        if identifier == "AAPL":
            raise FetchError("no data")
        return series([10] * 15)

    panel, _ = make_panel(tmp_path, monkeypatch, fetcher)
    panel._refresh(False)
    statuses = {r.symbol: r.status for r in panel.rows}
    assert statuses["AAPL"] == "no data" and statuses["BTC-USD"] == "ok"


def test_removed_symbols_leave_the_cache(tmp_path, monkeypatch):
    panel, _ = make_panel(tmp_path, monkeypatch, lambda *a: series([10] * 15))
    panel._refresh(False)
    (tmp_path / "watchlist.toml").write_text('symbols = ["AAPL"]\n')
    panel._refresh(False)
    assert set(json.loads((tmp_path / "state" / "cache.json").read_text())) == {"AAPL"}


def test_typing_a_key_then_enter_saves_it(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    (tmp_path / "watchlist.toml").write_text('symbols = ["AAPL"]\n')
    sent = []
    panel = Panel(settings(tmp_path), sent.append, lambda *a: series([10] * 15))
    panel.today = lambda: "2026-12-15"
    panel.on_key({"key": "k"})
    assert panel.entering
    for ch in "abc":
        panel.on_key({"key": ch, "code": "char", "text": ch, "modifiers": []})
    panel.on_key({"key": "Backspace"})
    panel.handle({"type": "paste", "text": "XY\n"})
    panel.on_key({"key": "Enter"})
    panel.worker.join(5)
    assert panel.key == "abXY"
    assert plugin.read_key(panel.settings) == "abXY"
    assert not panel.entering


def test_escape_cancels_key_entry(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    panel = Panel(settings(tmp_path), lambda m: None)
    panel.on_key({"key": "k"})
    panel.on_key({"key": "x", "code": "char", "text": "x", "modifiers": []})
    panel.on_key({"key": "Esc"})
    assert not panel.entering and panel.typed == "" and not (tmp_path / "state" / "key").exists()


def test_every_frame_is_acknowledged_after_a_named_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    sent = []
    panel = Panel(settings(tmp_path), sent.append)
    panel.on_key({"key": "k"})
    assert sent and sent[-1]["type"] == "frame"


# the whole process, speaking the protocol ----------------------------------

def run_process(tmp_path, monkeypatch, host_lines, fetcher):
    monkeypatch.setenv("ASSETFEED_API_KEY", "k")
    monkeypatch.setenv("MIRADOR_PLUGIN_PROTOCOL", "1")
    (tmp_path / "watchlist.toml").write_text('symbols = ["AAPL"]\n')
    stdin = io.BytesIO(("\n".join(json.dumps(m) for m in host_lines) + "\n").encode())
    stdout = io.BytesIO()
    code = plugin.main(stdin, stdout, fetcher)
    out = [json.loads(line) for line in stdout.getvalue().decode().splitlines()]
    return code, out


def test_process_handshake_and_shutdown(tmp_path, monkeypatch):
    hello = {"type": "hello", "protocol": 1, "host_version": "1.22.5", "plugin": "assetfeed",
             "config": {"watchlist": str(tmp_path / "watchlist.toml")}, "cwd": "/"}
    code, out = run_process(tmp_path, monkeypatch, [hello, {"type": "shutdown"}], lambda *a: series([10] * 15))
    assert code == 0
    assert out[0] == {"type": "ready", "protocol": 1, "title": "AssetFeed mentions", "refresh_ms": 250}
    assert all(m["type"] in ("frame", "watch") for m in out[1:])
    revisions = [m["revision"] for m in out if m["type"] == "frame"]
    assert revisions == sorted(set(revisions))


def test_process_refuses_another_protocol(tmp_path, monkeypatch):
    hello = {"type": "hello", "protocol": 2, "plugin": "x", "config": {}}
    code, out = run_process(tmp_path, monkeypatch, [hello], lambda *a: [])
    assert code == 2 and out == []


def test_process_survives_junk_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "k")
    monkeypatch.delenv("MIRADOR_PLUGIN_PROTOCOL", raising=False)
    hello = json.dumps({"type": "hello", "protocol": 1, "plugin": "a", "config": {"watchlist": str(tmp_path / "w.toml")}})
    stdin = io.BytesIO((hello + "\nnot json\n[1,2]\n" + json.dumps({"type": "shutdown"}) + "\n").encode())
    assert plugin.main(stdin, io.BytesIO(), lambda *a: []) == 0


# settings ----------------------------------------------------------------------

def test_settings_clamp_bad_config():
    s = Settings.from_config({"days": 9999, "spike": "x", "min_mentions": -5, "symbols": {"ab": "crypto:foo"}})
    assert s.days == 60 and s.spike == 2.0 and s.min_mentions == 0 and s.extra == {"AB": "crypto:foo"}
    assert Settings.from_config(None).days == 14
    assert Settings.from_config({"days": True}).days == 14


def test_window_for_picks_a_size_the_api_accepts():
    from mirador_assetfeed.plugin import ALLOWED_DAYS, window_for

    assert [window_for(n) for n in (1, 7, 8, 15, 30, 31, 61, 90, 91, 365, 9999)] == [7, 7, 30, 30, 30, 90, 90, 90, 365, 365, 365]
    assert all(window_for(n) in ALLOWED_DAYS for n in range(1, 400))


def test_fetch_asks_for_an_allowed_window_and_keeps_only_the_days_wanted(monkeypatch):
    import io
    import json as jsonlib
    import urllib.parse as parse

    from mirador_assetfeed import plugin

    asked = []

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=0):
        asked.append(dict(parse.parse_qsl(parse.urlparse(request.full_url).query)))
        series = [{"date": f"2026-11-{n:02d}", "value": n} for n in range(1, 31)]
        body = {"success": True, "data": {"asset": {"identifier": "bitcoin"}, "series": series}}
        return Answer(jsonlib.dumps(body).encode())

    monkeypatch.setattr(plugin.urllib.request, "urlopen", fake_urlopen)
    points = plugin.fetch_mentions("crypto", "bitcoin", 15, "test-key")
    assert asked[0]["days"] == "30"
    assert len(points) == 15 and points[-1] == ("2026-11-30", 30.0)
