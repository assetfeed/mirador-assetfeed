"""A Mirador external panel that shows which names on your watchlist are getting talked about.

Speaks Mirador's external panel protocol v1 (JSON lines on stdin and stdout) and uses only
the standard library. The watchlist is read, never written.
"""

from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

PROTOCOL = 1
TITLE = "AssetFeed mentions"
API_PATH = "/api/v2/get_chart_data"
# The API only accepts these window sizes, so a request for 15 days has to ask for 30.
ALLOWED_DAYS = (7, 30, 90, 365)
SPARK = "▁▂▃▄▅▆▇█"
MAX_SYMBOLS = 60
MAX_LINES = 200

# Crypto coins we have checked by name against the API. Yahoo-style "BTC-USD" symbols map here.
CRYPTO = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "DOGE": "dogecoin",
    "ADA": "cardano",
    "TRX": "tron",
}


def api_base() -> str:
    return os.environ.get("ASSETFEED_API_BASE", "https://api.assetfeed.com").rstrip("/")


def data_dir() -> Path:
    """The directory Mirador itself keeps its files in, for the current platform."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base)


def clean(text: str) -> str:
    """Drop control characters: Mirador refuses them anywhere in a frame."""
    return "".join(" " if (ord(c) < 32 or 127 <= ord(c) < 160) else c for c in str(text))


@dataclass
class Settings:
    watchlist: Path
    state_dir: Path
    days: int = 14
    spike: float = 2.0
    min_mentions: int = 20
    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "Settings":
        config = config or {}
        watchlist = config.get("watchlist")
        base = data_dir()
        extra = config.get("symbols") if isinstance(config.get("symbols"), dict) else {}
        return cls(
            watchlist=Path(watchlist).expanduser() if watchlist else base / "mirador" / "watchlist.toml",
            state_dir=base / "mirador-assetfeed",
            days=_clamped_int(config.get("days"), 14, 8, 60),
            spike=_clamped_float(config.get("spike"), 2.0, 1.2, 20.0),
            min_mentions=_clamped_int(config.get("min_mentions"), 20, 0, 100000),
            extra={str(k).upper(): str(v) for k, v in extra.items()},
        )


def _clamped_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


def _clamped_float(value: Any, default: float, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, float(value)))


def read_watchlist(path: Path) -> list[str]:
    """Symbols from Mirador's watchlist.toml. A missing or unreadable file is an empty list."""
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    symbols = data.get("symbols")
    if not isinstance(symbols, list):
        return []
    seen: list[str] = []
    for item in symbols:
        if isinstance(item, str) and item.strip():
            name = item.strip().upper()
            if name not in seen:
                seen.append(name)
    return seen[:MAX_SYMBOLS]


def resolve(symbol: str, extra: dict[str, str] | None = None) -> tuple[str, str] | None:
    """Map a watchlist symbol to the (class, identifier) pair AssetFeed uses, or None."""
    name = symbol.strip().upper()
    if extra and name in extra:
        kind, _, identifier = extra[name].partition(":")
        if kind in ("crypto", "stock") and identifier:
            return kind, identifier
        return None
    pair = re.fullmatch(r"([A-Z0-9]{2,10})-USD", name)
    if pair:
        coin = CRYPTO.get(pair.group(1))
        return ("crypto", coin) if coin else None
    if re.fullmatch(r"[A-Z]{1,5}", name):
        return "stock", name
    return None


class FetchError(Exception):
    """A readable reason a symbol could not be loaded. Never carries the API key."""


Fetcher = Callable[[str, str, int, str], list[tuple[str, float | None]]]


def window_for(days: int) -> int:
    """The smallest window the API accepts that still covers the days we want."""
    return next((size for size in ALLOWED_DAYS if size >= days), ALLOWED_DAYS[-1])


def fetch_mentions(kind: str, identifier: str, days: int, key: str) -> list[tuple[str, float | None]]:
    query = urllib.parse.urlencode(
        {"class": kind, "identifier": identifier, "kind": "mentions", "days": window_for(days)}
    )
    request = urllib.request.Request(
        f"{api_base()}{API_PATH}?{query}",
        headers={"X-Api-Token": key, "Accept": "application/json", "User-Agent": "mirador-assetfeed"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise FetchError("key rejected") from None
        if error.code == 404:
            raise FetchError("no data") from None
        if error.code == 429:
            raise FetchError("rate limit") from None
        raise FetchError(f"http {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise FetchError("offline") from None
    except (ValueError, UnicodeDecodeError):
        raise FetchError("bad answer") from None
    return parse_series(body, identifier)[-days:]


def parse_series(body: Any, identifier: str) -> list[tuple[str, float | None]]:
    if not isinstance(body, dict) or not body.get("success"):
        raise FetchError("no data")
    data = body.get("data")
    if not isinstance(data, dict):
        raise FetchError("no data")
    asset = data.get("asset")
    # The API answers about a different asset when it does not know the one asked for.
    if isinstance(asset, dict) and str(asset.get("identifier", "")).casefold() != identifier.casefold():
        raise FetchError("no data")
    series = data.get("series")
    if not isinstance(series, list):
        raise FetchError("no data")
    points: list[tuple[str, float | None]] = []
    for item in series:
        if isinstance(item, dict) and isinstance(item.get("date"), str):
            value = item.get("value")
            points.append((item["date"], float(value) if isinstance(value, (int, float)) else None))
    return points


@dataclass
class Row:
    symbol: str
    status: str  # ok | no data | key rejected | ...
    last: float | None = None
    ratio: float | None = None
    spark: str = ""
    loud: bool = False


def summarize(symbol: str, points: list[tuple[str, float | None]], today: str, settings: Settings) -> Row:
    """Yesterday's mentions against the average of the days before. Today's partial day is ignored."""
    finished = [(d, v) for d, v in points if d < today]
    values = [v for _, v in finished]
    known = [v for v in values if v is not None]
    if len(values) < 3 or values[-1] is None:
        return Row(symbol, "no data")
    last = values[-1]
    earlier = [v for v in values[:-1] if v is not None]
    spark = sparkline(values[-14:])
    if len(earlier) < 5:
        return Row(symbol, "ok", last, None, spark, False)
    average = sum(earlier) / len(earlier)
    ratio = last / average if average > 0 else None
    loud = ratio is not None and ratio >= settings.spike and last >= settings.min_mentions
    del known
    return Row(symbol, "ok", last, ratio, spark, loud)


def sparkline(values: list[float | None]) -> str:
    known = [v for v in values if v is not None]
    if not known:
        return ""
    low, high = min(known), max(known)
    out = []
    for value in values:
        if value is None:
            out.append(" ")
        elif high == low:
            out.append(SPARK[3])
        else:
            out.append(SPARK[min(7, int((value - low) / (high - low) * 7.999))])
    return "".join(out)


def span(text: str, fg: str | None = None, **style: bool) -> dict[str, Any]:
    item: dict[str, Any] = {"text": clean(text)}
    if fg:
        item["fg"] = fg
    item.update({k: True for k, v in style.items() if v})
    return item


def build_frame(
    revision: int,
    rows: list[Row],
    *,
    has_key: bool,
    entering_key: bool,
    typed: int,
    loading: bool,
    updated: str | None,
    message: str | None,
    watchlist_found: bool,
) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    bindings: list[dict[str, Any]] = []
    if entering_key:
        lines.append({"spans": [span("AssetFeed API key", "theme:title", bold=True)]})
        lines.append({"spans": [span("Paste or type the key, then press Enter. Esc cancels.", "theme:muted")]})
        lines.append({"spans": [span("> " + "*" * min(typed, 80), "theme:text")]})
        lines.append({"spans": [span("It is stored in this plugin's own file, never in Mirador's config.", "theme:muted")]})
        return {
            "type": "frame",
            "revision": revision,
            "title": TITLE,
            "counter": "key",
            "lines": lines,
            "bindings": [],
            "input": {"capture": True, "keys": [], "paste": True, "mouse": False},
        }
    bindings.append({"key": "k", "action": "set key"})
    if not has_key:
        lines.append({"spans": [span("Needs an AssetFeed API key.", "theme:warning", bold=True)]})
        lines.append({"spans": [span("Press k to enter it, or set ASSETFEED_API_KEY.", "theme:text")]})
        return _passive(revision, "no key", lines, bindings)
    bindings.insert(0, {"key": "r", "action": "refresh", "primary": True})
    if not watchlist_found or not rows:
        lines.append({"spans": [span("Your watchlist is empty.", "theme:muted")]})
        lines.append({"spans": [span("Add tickers in the Markets panel.", "theme:muted")]})
    else:
        lines.append({"spans": [span("Mentions yesterday, against the average before", "theme:muted")]})
        for row in rows[: MAX_LINES - 4]:
            lines.append(row_line(row))
    footer = message or (f"updated {updated} UTC" if updated else ("loading" if loading else ""))
    if footer:
        lines.append({"spans": [span(footer, "theme:muted")]})
    counter = "loading" if loading else (f"{sum(1 for r in rows if r.loud)} loud" if rows else "")
    return _passive(revision, counter, lines, bindings)


def _passive(revision: int, counter: str, lines: list[dict[str, Any]], bindings: list[dict[str, Any]]) -> dict[str, Any]:
    keys = [b["key"] for b in bindings]
    return {
        "type": "frame",
        "revision": revision,
        "title": TITLE,
        "counter": counter,
        "lines": lines,
        "bindings": bindings,
        "input": {"capture": False, "keys": keys, "paste": False, "mouse": False},
    }


def row_line(row: Row) -> dict[str, Any]:
    name = f"{row.symbol[:10]:<10}"
    if row.status != "ok" or row.last is None:
        return {"spans": [span(name, "theme:text"), span(row.status, "theme:muted")]}
    count = f"{int(round(row.last)):>7}"
    ratio = f"{row.ratio:>5.1f}x" if row.ratio is not None else "     -"
    spans = [span(name, "theme:text"), span(count, "theme:text"), span(" " + ratio + " ", "theme:accent" if row.loud else "theme:muted"), span(row.spark, "theme:muted")]
    if row.loud:
        spans.append(span("  loud", "theme:warning", bold=True))
    return {"spans": spans}


def sort_rows(rows: list[Row]) -> list[Row]:
    def order(row: Row) -> tuple[int, float, str]:
        if row.status != "ok":
            return (2, 0.0, row.symbol)
        return (0 if row.loud else 1, -(row.ratio or 0.0), row.symbol)

    return sorted(rows, key=order)


class Cache:
    """One small JSON file of the last answer per symbol, so one run a day is enough."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {}
        try:
            loaded = json.loads(path.read_text("utf-8"))
            if isinstance(loaded, dict):
                self.data = loaded
        except (OSError, ValueError):
            pass

    def get(self, symbol: str, today: str) -> list[tuple[str, float | None]] | None:
        entry = self.data.get(symbol)
        if not isinstance(entry, dict) or entry.get("fetched") != today:
            return None
        series = entry.get("series")
        if not isinstance(series, list):
            return None
        return [(str(d), v if isinstance(v, (int, float)) else None) for d, v in series]

    def put(self, symbol: str, today: str, series: list[tuple[str, float | None]]) -> None:
        self.data[symbol] = {"fetched": today, "series": [[d, v] for d, v in series]}

    def drop_unknown(self, symbols: list[str]) -> None:
        for name in [k for k in self.data if k not in symbols]:
            del self.data[name]

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data), "utf-8")
            tmp.replace(self.path)
        except OSError:
            pass


def read_key(settings: Settings) -> str:
    env = os.environ.get("ASSETFEED_API_KEY", "").strip()
    if env:
        return env
    try:
        return (settings.state_dir / "key").read_text("utf-8").strip()
    except OSError:
        return ""


def save_key(settings: Settings, key: str) -> bool:
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        path = settings.state_dir / "key"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(key)
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


class Panel:
    def __init__(self, settings: Settings, send: Callable[[dict[str, Any]], None], fetcher: Fetcher = fetch_mentions):
        self.settings = settings
        self.send = send
        self.fetcher = fetcher
        self.lock = threading.Lock()
        self.revision = 0
        self.rows: list[Row] = []
        self.loading = False
        self.updated: str | None = None
        self.message: str | None = None
        self.entering = False
        self.typed = ""
        self.key = read_key(settings)
        self.cache = Cache(settings.state_dir / "cache.json")
        self.announced: set[tuple[str, str]] = set()
        self.last_forced = 0.0
        self.worker: threading.Thread | None = None
        self.watchlist_found = True

    def today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def publish(self) -> None:
        with self.lock:
            self.revision += 1
            frame = build_frame(
                self.revision,
                self.rows,
                has_key=bool(self.key),
                entering_key=self.entering,
                typed=len(self.typed),
                loading=self.loading,
                updated=self.updated,
                message=self.message,
                watchlist_found=self.watchlist_found,
            )
        self.send(frame)

    def start_refresh(self, force: bool = False) -> None:
        if not self.key or (self.worker and self.worker.is_alive()):
            return
        if force:
            if time.monotonic() - self.last_forced < 60 and self.last_forced:
                self.message = "refreshed a moment ago"
                return
            self.last_forced = time.monotonic()
        self.loading = True
        self.worker = threading.Thread(target=self._refresh, args=(force,), daemon=True)
        self.worker.start()

    def _refresh(self, force: bool) -> None:
        today = self.today()
        symbols = read_watchlist(self.settings.watchlist)
        self.watchlist_found = self.settings.watchlist.exists()
        self.cache.drop_unknown(symbols)
        rows: list[Row] = []
        problem: str | None = None
        for symbol in symbols:
            target = resolve(symbol, self.settings.extra)
            if target is None:
                rows.append(Row(symbol, "not covered"))
                continue
            series = None if force else self.cache.get(symbol, today)
            if series is None:
                try:
                    series = self.fetcher(target[0], target[1], self.settings.days + 1, self.key)
                    self.cache.put(symbol, today, series)
                except FetchError as error:
                    reason = str(error)
                    if reason in ("key rejected", "rate limit", "offline"):
                        problem = reason
                        rows.append(Row(symbol, reason))
                        if reason == "key rejected":
                            break
                        continue
                    rows.append(Row(symbol, reason))
                    continue
            rows.append(summarize(symbol, series, today, self.settings))
        self.cache.save()
        rows = sort_rows(rows)
        with self.lock:
            self.rows = rows
            self.loading = False
            self.message = None if not problem else problem
            if not problem:
                self.updated = datetime.now(timezone.utc).strftime("%H:%M")
        for row in rows:
            marker = (row.symbol, today)
            if row.loud and marker not in self.announced and row.ratio is not None:
                self.announced.add(marker)
                self.send({"type": "watch", "text": clean(f"{row.symbol} mentions are {row.ratio:.1f}x the recent average")})
        self.publish()

    def on_key(self, message: dict[str, Any]) -> None:
        key = message.get("key")
        if self.entering:
            if key == "Esc":
                self.entering, self.typed = False, ""
            elif key == "Enter":
                typed = self.typed.strip()
                self.entering, self.typed = False, ""
                if typed and save_key(self.settings, typed):
                    self.key = typed
                    self.message = None
                    self.start_refresh(force=True)
                else:
                    self.message = "key not saved"
            elif key == "Backspace":
                self.typed = self.typed[:-1]
            elif message.get("code") == "char" and isinstance(message.get("text"), str):
                mods = message.get("modifiers") or []
                if "Ctrl" not in mods and "Alt" not in mods:
                    self.typed += message["text"]
        elif key == "k":
            self.entering, self.typed = True, ""
        elif key == "r":
            self.start_refresh(force=True)
        self.publish()

    def handle(self, message: dict[str, Any]) -> bool:
        """Handle one host message. Returns False when the panel should exit."""
        kind = message.get("type")
        if kind == "shutdown":
            return False
        if kind == "key":
            self.on_key(message)
        elif kind == "paste" and self.entering and isinstance(message.get("text"), str):
            self.typed += "".join(c for c in message["text"] if c.isprintable())
            self.publish()
        elif kind == "tick":
            today = self.today()
            if not self.loading and self.key and self.updated is not None and self._stale(today):
                self.start_refresh()
        return True

    def _stale(self, today: str) -> bool:
        return any(self.cache.get(s, today) is None for s in read_watchlist(self.settings.watchlist)[:1])


def main(stdin=None, stdout=None, fetcher: Fetcher = fetch_mentions) -> int:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    write_lock = threading.Lock()

    def send(message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            stdout.write(line.encode("utf-8"))
            stdout.flush()

    if os.environ.get("MIRADOR_PLUGIN_PROTOCOL") not in (None, str(PROTOCOL)):
        print("this plugin speaks Mirador panel protocol 1", file=sys.stderr)
        return 2
    first = stdin.readline()
    try:
        hello = json.loads(first.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        print("no hello from Mirador", file=sys.stderr)
        return 2
    if not isinstance(hello, dict) or hello.get("type") != "hello" or hello.get("protocol") != PROTOCOL:
        print("unsupported protocol", file=sys.stderr)
        return 2
    settings = Settings.from_config(hello.get("config") if isinstance(hello.get("config"), dict) else {})
    send({"type": "ready", "protocol": PROTOCOL, "title": TITLE, "refresh_ms": 250})
    panel = Panel(settings, send, fetcher)
    inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def reader() -> None:
        for raw in stdin:
            try:
                message = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(message, dict):
                inbox.put(message)
        inbox.put(None)

    threading.Thread(target=reader, daemon=True).start()
    panel.publish()
    panel.start_refresh()
    while True:
        message = inbox.get()
        if message is None or not panel.handle(message):
            return 0
