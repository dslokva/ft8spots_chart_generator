import os
import re
import sys
import time
import queue
import base64
import argparse
import threading
import http.client
import urllib.parse
import multiprocessing
from collections import deque
from functools import wraps
from datetime import datetime, timedelta, timezone
from concurrent.futures import ProcessPoolExecutor

import mysql.connector
import maidenhead as mh
import indexed_bzip2 as ibz2
from clickhouse_driver import Client

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DUMP_DIR      = "E:/PSKReporterLocal"
DEST_DUMP_DIR = "D:/PSKReporterLocal"
CH_HOST       = "127.0.0.1"
CH_PORT_TCP   = 9000
CH_PORT_HTTP  = 8123
CH_USER       = "default"
CH_PASSWORD   = "1q2w3e$R"
CH_DB         = "default"

MYSQL_CFG     = dict(host='localhost', database='main', user='root', password='1q2w3e$R')
STATION_TABLE = "main.ft8_stationinfo_2026"

# Which dumps have already been imported is tracked here rather than in a
# hand-maintained list in the source. Keyed by file name.
TRACKING_TABLE = "main.ft8_report_imports"
ARCHIVE_DIR    = f"{DUMP_DIR}/archive"

# Dumps whose name does not fit report-YYYY-MM-DD[-N].sql.bz2 but should still
# be imported. The name must contain a YYYY-MM-DD somewhere, because the target
# spots table is derived from that month. Listing a file here is equivalent to
# naming it in --only, except that it applies to every run.
EXTRA_REPORT_FILES = [
    # e.g. "report-2026-09-01-final.sql.bz2". Multi-part dumps such as
    # report-2026-08-20-1.sql.bz2 do NOT belong here — the mask's optional -N
    # part already accepts those, and relying on it means a later -2 or -3 is
    # picked up without editing this list.
]

# Tuning. Defaults measured on this 16-core box against report-2026-08-06.sql.bz2:
# 8 parse workers / 6 upload threads gave the best wall time; going wider spends
# more on inter-process copying than it wins back in parsing.
PARSE_WORKERS  = min(8, os.cpu_count() or 4)
UPLOAD_THREADS = 6
DECOMP_THREADS = max(2, (os.cpu_count() or 4) // 2)
READ_CHUNK     = 32 << 20      # decompressed bytes handed to one parse worker
CSV_BATCH      = 500_000       # rows per insert when re-uploading an existing CSV

# Writing the intermediate CSV costs roughly 8 GB of disk writes per dump file.
# It only buys the ability to re-upload without re-decompressing, which matters
# much less now that decompression is parallel. Flip to True if you want it.
WRITE_CSV_CHECKPOINT = False

COLUMNS       = "utc,band,zone1,zone2,grid1,grid2,lat1,lon1,lat2,lon2,cnt,snr"
CSV_HEADER    = COLUMNS + "\n"
INSERT_PREFIX = "INSERT INTO `report` VALUES ("

workDir = os.path.dirname(os.path.realpath(__file__))

# The progress output uses box-drawing and arrow characters. A bare Windows
# console is cp1251 here and would raise UnicodeEncodeError on them, so pin
# stdout to UTF-8 and never let a progress line kill a long-running import.
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except (AttributeError, OSError):
    pass


def spots_table_name(reportSuffix: str) -> str:
    return f"spots_sum_grid_ll_{reportSuffix[:7].replace('-', '_')}"


# Where stray one-off lines go. Dashboard.open() swaps this for its own emit()
# so they land above the live block instead of inside it, where the next redraw
# would move up over them and leave a duplicated border behind.
_emit = print


def benchmark(method):
    @wraps(method)
    def timed(*args, **kw):
        ts = time.monotonic()
        result = method(*args, **kw)
        te = time.monotonic()
        _emit(f'{method.__name__}: {te - ts:2.3f} sec.')
        return result
    return timed


def _enable_ansi(force: bool = False) -> bool:
    """
    Turn on VT escape processing and report whether live redrawing is usable.

    False for anything that is not a terminal — a pipe, a log file, PyCharm's
    captured output — so those get plain scrolling lines instead of a screenful
    of escape codes.

    `force` overrides the isatty() test for a consumer that does understand VT
    but does not look like a terminal. Note that PyCharm's Run console is the
    opposite case: it renders colour but ignores cursor movement, so forcing it
    there produces a mess. The fix for PyCharm is its "Emulate terminal in
    output console" option, which makes isatty() true and needs no flag.
    """
    if not force and not sys.stdout.isatty():
        return False
    if os.name == 'nt':
        try:
            import ctypes
            k = ctypes.windll.kernel32
            # ENABLE_PROCESSED_OUTPUT | ENABLE_WRAP_AT_EOL | ENABLE_VT_PROCESSING
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            # Not a real console handle. Caller asked for it anyway, so take
            # them at their word rather than silently dropping to plain lines.
            return force
    return True


LIVE = _enable_ansi()

# 8-bit colour, dimmed labels, so the numbers are what the eye lands on
C_RST, C_DIM, C_HI = '\033[0m', '\033[2m', '\033[1m'
C_ACC, C_OK, C_WARN, C_BAD = '\033[38;5;39m', '\033[38;5;78m', '\033[38;5;214m', '\033[38;5;203m'


_ANSI_RE = re.compile(r'\033\[[0-9;?]*[A-Za-z]')


def _vislen(s: str) -> int:
    """Printable width, ignoring colour escapes — what the padding must use."""
    return len(_ANSI_RE.sub('', s))


def _hms(seconds: float) -> str:
    if seconds < 0 or seconds != seconds or seconds > 359999:
        return '--:--'
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _bar(frac: float, width: int, colour: str = C_ACC) -> str:
    """Block bar with an eighth-block leading edge, so it moves smoothly."""
    frac = 0.0 if frac < 0 else (1.0 if frac > 1 else frac)
    full, rem = divmod(int(frac * width * 8), 8)
    # index 0 of the eighth-block table is a space, which would show as a gap
    head = '' if (full >= width or rem == 0) else ' ▏▎▍▌▋▊▉'[rem]
    body = '█' * full + head
    return f"{colour}{body}{C_DIM}{'·' * (width - len(body))}{C_RST}"


# Widest the right-hand "  100.0%  ETA 0:00:00" suffix ever gets. Bars are sized
# against this rather than against the text actually rendered, so the bar keeps
# its length when an ETA crosses an hour and grows two characters. In a block
# that redraws in place, a bar that shortens reads as progress going backwards.
_SUFFIX_W = len("  100.0%  ETA 0:00:00")

# Rows/s is averaged over this many seconds. Long enough not to flicker between
# redraws, short enough that a slowdown shows up while it is still happening.
_RATE_WINDOW = 5.0


class Dashboard:
    """
    Live, in-place status for a multi-file import.

    Redraws one block in place on a terminal; on anything else it falls back to
    the same throttled one-line-per-tick output this script used before, so
    piping to a log stays readable.

    On a terminal the redrawing is driven by a background thread rather than by
    the pipeline calling tick(). The pipeline blocks whenever the upload queue
    is full, which is exactly when the operator most wants to see something, and
    a display driven from inside that loop freezes there — indistinguishable
    from a hung process. The thread keeps the clocks, the rate and the stall
    counter moving no matter where the import is parked.
    """

    WIDTH = 74

    def __init__(self, files: list, interval: float = 0.25,
                 line_interval: float = 5.0):
        self.files = files
        self.total_bytes = sum(f['size'] for f in files) or 1
        self.bytes_before = 0          # compressed bytes of finished files
        self.idx = 0
        self.done = 0
        self.failed = 0
        self.run_rows = 0
        # perf_counter, not monotonic: monotonic has ~15.6 ms granularity on
        # Windows, which makes the rate read 0/s for the first few redraws.
        self._start = time.perf_counter()
        # Redrawing in place is cheap, so it runs often. Scrolling lines are
        # not: at the redraw interval a 50-minute file would log 12,000 of
        # them, which is why the plain path gets its own, much slower clock.
        self._interval = interval
        self._line_interval = line_interval
        self._last = 0.0
        self._lines = 0
        # Serialises every write to stdout: the heartbeat thread's redraws
        # against the main thread's per-file result lines.
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.reset_file(files[0] if files else None)

    # -- per-file state ---------------------------------------------------
    def reset_file(self, f):
        # Under the lock: the heartbeat must not catch this half-applied and
        # draw the new file's name above the previous file's row counts.
        with self._lock:
            self.cur = f
            self.cur_compressed = 0
            self.cur_rows = 0
            self.cur_malformed = 0
            self.cur_decompressed = 0
            self.parse_q = 0
            self.upload_q = 0
            self._file_start = time.perf_counter()
            self._last_progress = self._file_start
            # Seeded, so the first chunk's rows are divided by the time since
            # the file opened, not by the millisecond since the first sample.
            self._rate_win = deque([(self._file_start, 0)])

    def start_file(self, i: int, f):
        self.idx = i
        self.reset_file(f)
        if not LIVE:
            print(f"\n[{f['suffix']}] starting — {f['size'] / 1024**2:,.0f} MB "
                  f"({i}/{len(self.files)})", flush=True)

    def end_file(self, f, ok: bool, rows: int):
        self.bytes_before += f['size']
        self.run_rows += rows
        if ok:
            self.done += 1
        else:
            self.failed += 1
        if LIVE:
            with self._lock:
                # Leave the finished block in the scrollback as that file's
                # record and start the next one below it.
                self._lines = 0
                sys.stdout.write('\n')
                sys.stdout.flush()

    def emit(self, text: str):
        """
        Print a line without the heartbeat thread scribbling over it.

        Anything the import wants to say outside the block goes through here;
        a bare print() would land between the cursor-up and the redraw.
        """
        if not LIVE:
            print(text, flush=True)
            return
        with self._lock:
            sys.stdout.write(text + '\n')
            sys.stdout.flush()
            self._lines = 0          # next redraw paints a fresh block below

    # -- feeding -----------------------------------------------------------
    def update(self, *, compressed=None, decompressed=None, rows=0,
               malformed=0, parse_q=None, upload_q=None):
        if compressed is not None:
            self.cur_compressed = max(self.cur_compressed, compressed)
        if decompressed is not None:
            self.cur_decompressed = decompressed
        self.cur_rows += rows
        self.cur_malformed += malformed
        if parse_q is not None:
            self.parse_q = parse_q
        if upload_q is not None:
            self.upload_q = upload_q
        if rows:
            now = time.perf_counter()
            with self._lock:
                self._last_progress = now
                self._rate_win.append((now, self.cur_rows))

    # -- rendering ----------------------------------------------------------
    @property
    def elapsed(self) -> float:
        """Seconds since the run started. Use this rather than reading _start,
        which is a perf_counter value and must not be mixed with monotonic."""
        return time.perf_counter() - self._start

    @property
    def rate(self) -> float:
        """
        Rows/s over the last few seconds, not since the file started.

        A cumulative average is useless live: it stops responding after the
        first minute and cannot show a slowdown at all. Measuring to `now`
        rather than to the newest sample is what makes this decay towards 0
        while the pipeline is parked, instead of holding the last good number.
        """
        now = time.perf_counter()
        with self._lock:
            cutoff = now - _RATE_WINDOW
            while len(self._rate_win) > 1 and self._rate_win[0][0] < cutoff:
                self._rate_win.popleft()
            t0, r0 = self._rate_win[0]
            span = now - t0
            # Until the window has some width, a whole chunk's rows divided by
            # the microsecond since the file opened reads as billions per
            # second. Report nothing rather than a number that is pure noise.
            if span < 0.5:
                return 0.0
            return (self.cur_rows - r0) / span

    @property
    def stalled(self) -> float:
        """Seconds since the last row arrived — non-zero only when parked."""
        return time.perf_counter() - self._last_progress

    @property
    def file_frac(self) -> float:
        return self.cur_compressed / self.cur['size'] if self.cur else 0.0

    @property
    def run_frac(self) -> float:
        return (self.bytes_before + self.cur_compressed) / self.total_bytes

    def tick(self, force: bool = False):
        # With the heartbeat running the block redraws itself, so the pipeline
        # only has to feed update() — and a tick() from inside the read loop
        # would just add lock traffic to the hot path.
        if LIVE and self._thread is not None:
            return
        now = time.perf_counter()
        gap = self._interval if LIVE else self._line_interval
        if not force and (now - self._last) < gap:
            return
        self._last = now
        if LIVE:
            self._redraw()
        else:
            self._print_line()

    def _print_line(self):
        el = time.perf_counter() - self._file_start
        print(f"  [{self.cur['suffix']}] {self.file_frac*100:5.1f}%  "
              f"{self.cur_rows:,} rows  {self.rate:,.0f}/s  "
              f"ETA {_hms((1 - self.file_frac) * el / max(self.file_frac, 1e-9))}",
              flush=True)

    def _rows(self) -> list:
        w = self.WIDTH
        el_f = time.perf_counter() - self._file_start
        el_r = time.perf_counter() - self._start
        rate = self.rate
        ff, rf = self.file_frac, self.run_frac
        eta_f = (1 - ff) * el_f / ff if ff > 0.001 else -1
        eta_r = (1 - rf) * el_r / rf if rf > 0.005 else -1
        name = self.cur['name'] if self.cur else '-'
        inner = w - 2

        def row(content: str) -> str:
            """One framed line, padded to the frame by printable width."""
            pad = max(0, inner - 2 - _vislen(content))
            return f"{C_DIM}│{C_RST} {content}{' ' * pad} {C_DIM}│{C_RST}"

        def bar_row(frac: float, eta: float, colour: str) -> str:
            suffix = f"  {C_HI}{frac*100:5.1f}%{C_RST}  {C_DIM}ETA{C_RST} {_hms(eta)}"
            # Sized against the widest possible suffix, not this one — see
            # _SUFFIX_W. Short ETAs leave the slack before the right border.
            return row(_bar(frac, inner - 2 - _SUFFIX_W, colour) + suffix)

        def pair(left: str, right: str) -> str:
            """Left-aligned content with one field pushed to the right edge."""
            gap = max(1, inner - 2 - _vislen(left) - _vislen(right))
            return row(f"{left}{' ' * gap}{right}")

        head, tail = ' FT8 spot import ', f" file {self.idx}/{len(self.files)} "
        fill = max(0, inner - len(head) - len(tail) - 2)
        out = [f"{C_DIM}╭─{C_RST}{C_HI}{head}{C_RST}{C_DIM}{'─' * fill}{tail}─╮{C_RST}"]

        size = f"{self.cur['size'] / 1024**2:,.0f} MB" if self.cur else ''
        out.append(pair(f"{C_HI}{name}{C_RST}", f"{C_DIM}{size}{C_RST}"))
        out.append(bar_row(ff, eta_f, C_ACC))
        out.append(row(''))
        out.append(row(f"{C_DIM}rows{C_RST} {C_ACC}{self.cur_rows:>13,}{C_RST}   "
                       f"{C_DIM}rate{C_RST} {C_ACC}{rate:>11,.0f}/s{C_RST}   "
                       f"{C_DIM}read{C_RST} {self.cur_decompressed / 1024**3:>5.2f} GB"))
        mal = (f"{C_WARN}{self.cur_malformed:,}{C_RST}" if self.cur_malformed
               else f"{C_DIM}none{C_RST}")
        # A full upload queue parks the read loop; say so rather than leaving a
        # block that has simply stopped changing, which reads as a hung process.
        held = self.stalled
        wait = (f"   {C_WARN}waiting{C_RST} {_hms(held)}" if held > 3 else '')
        out.append(row(f"{C_DIM}queue{C_RST} parse {self.parse_q:>2} {C_DIM}·{C_RST} "
                       f"upload {self.upload_q:>2}   {C_DIM}malformed{C_RST} {mal}"
                       f"{wait}"))
        out.append(f"{C_DIM}├{'─' * inner}┤{C_RST}")
        stat = (f"{C_OK}{self.done} done{C_RST} {C_DIM}·{C_RST} "
                f"{(C_BAD if self.failed else C_DIM)}{self.failed} failed{C_RST} "
                f"{C_DIM}·{C_RST} {len(self.files) - self.done - self.failed} left")
        out.append(pair(stat, f"{C_DIM}rows{C_RST} {C_ACC}"
                              f"{self.run_rows + self.cur_rows:,}{C_RST}"))
        out.append(bar_row(rf, eta_r, C_OK))
        out.append(f"{C_DIM}╰{'─' * inner}╯{C_RST}")
        return out

    def _redraw(self):
        buf = []
        with self._lock:
            rows = self._rows()
            if self._lines:
                buf.append(f"\033[{self._lines}A")
            for line in rows:
                buf.append(f"\033[2K{line}\n")
            self._lines = len(rows)
            sys.stdout.write(''.join(buf))
            sys.stdout.flush()

    def _heartbeat(self):
        while not self._stop.wait(self._interval):
            try:
                self._redraw()
            except Exception:
                # A redraw must never be what kills a multi-hour import.
                pass

    def open(self):
        global _emit
        if not LIVE:
            return
        _emit = self.emit
        sys.stdout.write('\033[?25l')
        sys.stdout.flush()
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._thread.start()

    def close(self):
        global _emit
        if not LIVE:
            return
        _emit = print
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        sys.stdout.write('\033[?25h')
        sys.stdout.flush()


class Progress:
    """
    Time-throttled progress printer for long-running pipeline steps.
    Each printed line is self-contained and prefixed with a label, so
    output from concurrent threads stays readable when lines interleave.
    """

    def __init__(self, label: str, total: int = 0, interval: float = 2.0,
                 silent: bool = False):
        self.label     = label
        self.total     = total
        self.count     = 0
        self._start    = time.monotonic()
        self._last     = 0.0
        self._interval = interval
        # Set when a Dashboard owns the screen. It already shows everything
        # this would say, and a scrolling line printed into a block that
        # redraws in place pushes the cursor down a row, so the next redraw
        # falls one short and strands a copy of the top border on screen.
        self.silent    = silent

    def update(self, n: int = 1):
        self.count += n

    @property
    def _elapsed(self) -> float:
        return time.monotonic() - self._start

    @property
    def _rate(self) -> float:
        e = self._elapsed
        return self.count / e if e > 0 else 0.0

    def tick(self, extra: str = '', force: bool = False):
        if self.silent:
            return
        now = time.monotonic()
        if not force and (now - self._last) < self._interval:
            return
        self._last = now
        self._print(extra)

    # Output goes through _emit, not print, so that a Progress left printing
    # while a block is live degrades to a message above it rather than
    # corrupting it.
    def _print(self, extra: str = ''):
        rate = self._rate
        if self.total > 0:
            pct   = self.count / self.total
            bw    = 28
            bar   = '█' * int(bw * pct) + '░' * (bw - int(bw * pct))
            eta_s = str(timedelta(seconds=int((self.total - self.count) / rate))) if rate > 0 else '?'
            _emit(f"  {self.label}  [{bar}] {pct*100:5.1f}%  "
                  f"{self.count:,}/{self.total:,}  {rate:,.0f}/s  ETA {eta_s}{extra}")
        else:
            elapsed_s = str(timedelta(seconds=int(self._elapsed)))
            _emit(f"  {self.label}  {self.count:,}  {rate:,.0f}/s  elapsed {elapsed_s}{extra}")

    def finish(self, extra: str = ''):
        if self.silent:
            return
        elapsed_s = str(timedelta(seconds=int(self._elapsed)))
        rate      = self._rate
        if self.total > 0:
            _emit(f"  {self.label}  done: {self.count:,}/{self.total:,} in {elapsed_s}  ({rate:,.0f}/s){extra}")
        else:
            _emit(f"  {self.label}  done: {self.count:,} in {elapsed_s}  ({rate:,.0f}/s){extra}")


# ---------------------------------------------------------------------------
# Station zone lookup tables
# ---------------------------------------------------------------------------
#
# The hot loop used to do, for every spot row: two dict lookups returning
# (ituZone, grid) tuples, two mh.to_location() calls and four float->str
# conversions. Grid and lat/lon depend only on the station, and the 2.6M
# stations collapse to ~175k distinct (zone, grid) pairs, so all of that is
# precomputed once here. The loop is left with two int lookups and some
# string concatenation.
#
# Layout:
#   id2combo[station_id] -> combo index (int), missing => unknown station
#   zone_str[i]   = "14"            (ituZone, already stringified)
#   grid_str[i]   = "KO85kv"
#   latlon_str[i] = "55.9583,37.5"  (both coords, preformatted)
#
# Two stations share a combo index exactly when they share both zone AND grid,
# so comparing combo indices reproduces the old `zone1 == zone2` tuple
# comparison bit for bit.


@benchmark
def getStationZonesInfo():
    connection = connectToMySQLDB('main')
    cursor = connection.cursor()
    cursor.execute(f"select id, ituZone, grid FROM {STATION_TABLE} WHERE ituZone != 0;")
    rows = cursor.fetchall()
    cursor.close()
    connection.close()

    combos: dict = {}
    zone_str, grid_str, latlon_str = [], [], []
    id2combo: dict = {}
    unusable = 0

    for station_id, zone, grid in rows:
        key = (zone, grid)
        idx = combos.get(key)
        if idx is None:
            try:
                lat, lon = mh.to_location(grid)
            except ValueError:
                # Malformed locator (e.g. odd length). This used to raise
                # mid-file and abort the whole import; now the station is
                # dropped once, and the count is reported below.
                unusable += 1
                continue
            idx = len(zone_str)
            combos[key] = idx
            zone_str.append(str(zone))
            grid_str.append(grid)
            latlon_str.append(f"{lat},{lon}")
        id2combo[station_id] = idx

    print(f"Zone tables: {len(id2combo):,} stations, {len(zone_str):,} distinct "
          f"(zone, grid) combos, {unusable} unusable grid(s)")
    return id2combo, zone_str, grid_str, latlon_str


# ---------------------------------------------------------------------------
# Parse workers
# ---------------------------------------------------------------------------
# Parsing is pure Python, so it runs in separate processes — threads would be
# serialised by the GIL and gain nothing.

_ID2COMBO = _ZONE_STR = _GRID_STR = _LATLON_STR = None


def _init_parse_worker(id2combo, zone_str, grid_str, latlon_str):
    global _ID2COMBO, _ZONE_STR, _GRID_STR, _LATLON_STR
    _ID2COMBO, _ZONE_STR, _GRID_STR, _LATLON_STR = id2combo, zone_str, grid_str, latlon_str


def _parse_chunk(chunk: bytes):
    """
    Turn a slice of the decompressed dump (always whole lines) into a block of
    CSV bytes ready to be POSTed to ClickHouse.

    Returns (csv_bytes, row_count, malformed_count).
    """
    get  = _ID2COMBO.get
    zone, grid, latlon = _ZONE_STR, _GRID_STR, _LATLON_STR
    plen = len(INSERT_PREFIX)
    out  = []
    ap   = out.append
    malformed = 0

    for line in chunk.decode().splitlines():
        if not line.startswith(INSERT_PREFIX):
            continue
        # strip the "INSERT INTO ... VALUES (" head and the trailing ");"
        for record in line[plen:-2].split('),('):
            fields = record.split(',')
            if len(fields) != 15:
                malformed += 1
                continue
            if fields[4] != "'FT8'":
                continue
            c1 = get(int(fields[1]), -1)
            if c1 < 0:
                continue
            c2 = get(int(fields[2]), -1)
            if c2 < 0 or c1 == c2:
                continue
            snr = fields[7]
            ap(f"{fields[9]},{fields[14][1:-1]},{zone[c1]},{zone[c2]},"
               f"{grid[c1]},{grid[c2]},{latlon[c1]},{latlon[c2]},1,"
               f"{'0' if snr == 'NULL' else snr}\n")

    return ''.join(out).encode(), len(out), malformed


# ---------------------------------------------------------------------------
# ClickHouse
# ---------------------------------------------------------------------------

_CH_AUTH = base64.b64encode(f"{CH_USER}:{CH_PASSWORD}".encode()).decode()


class ClickHouseHTTP:
    """
    Minimal HTTP client with a persistent connection. One instance per thread.

    The native driver serialises every row in Python before sending it. POSTing
    a preformatted CSV block instead hands that work to the server, and leaves
    the upload thread parked in a socket write (GIL released) while the parse
    workers keep going.
    """

    def __init__(self):
        self.conn = None

    def _connect(self):
        if self.conn is None:
            self.conn = http.client.HTTPConnection(CH_HOST, CH_PORT_HTTP, timeout=600)

    def execute(self, sql: str, body: bytes = None) -> bytes:
        for attempt in (1, 2):
            try:
                self._connect()
                self.conn.request(
                    'POST',
                    '/?query=' + urllib.parse.quote(sql),
                    body=body,
                    headers={'Authorization': 'Basic ' + _CH_AUTH,
                             'Content-Length': str(len(body) if body else 0)},
                )
                resp = self.conn.getresponse()
                data = resp.read()
                if resp.status != 200:
                    raise RuntimeError(
                        f"ClickHouse HTTP {resp.status}: {data[:500].decode(errors='replace')}")
                return data
            except (http.client.HTTPException, OSError):
                # stale keep-alive connection — drop it and retry once
                self.close()
                if attempt == 2:
                    raise
        return b''

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def connectToClickHouseDB():
    try:
        client = Client(host=CH_HOST, port=CH_PORT_TCP, user=CH_USER,
                        password=CH_PASSWORD, database=CH_DB)
        server_version = client.execute('SELECT version()')
        print("Connected to Clickhouse Server, version: {}".format(server_version[0][0]))
        return client
    except Exception as e:
        print("Error while connecting to Clickhouse", e)


def connectToMySQLDB(schemaName):
    try:
        connection = mysql.connector.connect(**dict(MYSQL_CFG, database=schemaName))
        if connection.is_connected():
            print("Connected to MySQL Server, version: {}".format(connection.get_server_info()))
            return connection
    except Exception as e:
        print("Error while connecting to MySQL", e)


def determineUTCminMax(reportSuffix, clickhouseClient):
    utcMin = 0
    utcMax = 0
    tableSuffix = reportSuffix[:7].replace("-", "_")
    result = clickhouseClient.execute(
        f'SELECT min(utc) AS minUTC, max(utc) AS maxUTC FROM spots_{tableSuffix}')

    if result and len(result[0]) == 2:
        utcMin = datetime.fromtimestamp(result[0][0], timezone.utc)
        utcMax = datetime.fromtimestamp(result[0][1], timezone.utc)

    print(f"UTC from table spots_{tableSuffix}, min: {utcMin}, max: {utcMax}")
    return utcMin, utcMax


def count_csv_rows(path: str) -> int:
    """Fast data-row count for large CSV files. Reads in 4 MB chunks, excludes header."""
    count = 0
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b''):
            count += chunk.count(b'\n')
    return max(0, count - 1)


def ensure_table_snr_column(table_name, clickhouseClient):
    """Add snr Int32 column to existing tables that predate the SNR change."""
    columns = clickhouseClient.execute(
        f"SELECT name FROM system.columns WHERE database='{CH_DB}' AND table='{table_name}'"
    )
    existing = {row[0] for row in columns}
    if 'snr' not in existing:
        clickhouseClient.execute(
            f'ALTER TABLE {CH_DB}.`{table_name}` ADD COLUMN `snr` Int32 DEFAULT 0')
        _emit(f"Added snr column to {table_name}")
    if 'cnt' in existing:
        col_type = clickhouseClient.execute(
            f"SELECT type FROM system.columns WHERE database='{CH_DB}' "
            f"AND table='{table_name}' AND name='cnt'"
        )
        if col_type and col_type[0][0] == 'UInt8':
            clickhouseClient.execute(
                f'ALTER TABLE {CH_DB}.`{table_name}` MODIFY COLUMN `cnt` UInt32')
            _emit(f"Upgraded cnt UInt8→UInt32 in {table_name}")


def create_spots_table(table_name, clickhouseClient):
    clickhouseClient.execute(
        f'CREATE TABLE IF NOT EXISTS {CH_DB}.{table_name}'
        '(`utc` Int32, `band` String, `zone1` Int32, `zone2` Int32, '
        '`grid1` String, `grid2` String, '
        '`lat1` Float64, `lon1` Float64, `lat2` Float64, `lon2` Float64, '
        '`cnt` UInt32, `snr` Int32) '
        'ENGINE = SummingMergeTree '
        'ORDER BY (utc, band, zone1, zone2, grid1, grid2, lat1, lon1, lat2, lon2) '
        'PARTITION BY toYYYYMMDD(toDateTime(utc)) '
        'PRIMARY KEY (utc, band, zone1, zone2, grid1, grid2, lat1, lon1, lat2, lon2);'
    )
    ensure_table_snr_column(table_name, clickhouseClient)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def _upload_worker(upload_q: queue.Queue, table_name: str, errors: list):
    """Drain CSV blocks from the queue and POST them to ClickHouse."""
    ch  = ClickHouseHTTP()
    sql = f'INSERT INTO {CH_DB}.{table_name} ({COLUMNS}) FORMAT CSV'
    try:
        while True:
            body = upload_q.get()
            if body is None:
                break
            if body:
                try:
                    ch.execute(sql, body)
                except Exception as exc:
                    errors.append(exc)
    finally:
        ch.close()


def _csv_writer_worker(write_q: queue.Queue, path: str, errors: list):
    """Optional checkpoint writer — only started when WRITE_CSV_CHECKPOINT is on."""
    try:
        with open(path, 'wb') as fp:
            fp.write(CSV_HEADER.encode())
            while True:
                body = write_q.get()
                if body is None:
                    break
                fp.write(body)
    except Exception as exc:
        errors.append(exc)
        # keep draining so the producer does not block on a full queue
        while write_q.get() is not None:
            pass


def _upload_existing_csv(csv_path, table_name, reportSuffix):
    """Re-upload a CSV checkpoint produced by an earlier run. Returns row count."""
    _emit(f"[{reportSuffix}] CSV checkpoint found, uploading directly.")
    total_rows = count_csv_rows(csv_path)
    _emit(f"[{reportSuffix}] Uploading {total_rows:,} rows → ClickHouse")
    progress = Progress(f"[{reportSuffix}] →CH", total=total_rows)

    ch  = ClickHouseHTTP()
    sql = f'INSERT INTO {CH_DB}.{table_name} ({COLUMNS}) FORMAT CSV'
    try:
        with open(csv_path, 'rb') as f:
            f.readline()                       # skip header
            pending, rows = [], 0
            for line in f:
                pending.append(line)
                rows += 1
                if rows == CSV_BATCH:
                    ch.execute(sql, b''.join(pending))
                    progress.update(rows)
                    progress.tick()
                    pending, rows = [], 0
            if pending:
                ch.execute(sql, b''.join(pending))
                progress.update(rows)
    finally:
        ch.close()
    progress.finish()
    return total_rows


# Measured and rejected: sharing one parse pool across all files, to avoid
# re-shipping the 32.5 MB of zone tables to 8 workers per dump (~1.2 s of
# unpickling each). It gains nothing — ProcessPoolExecutor spawns workers
# lazily on the first submit, so that cost already overlaps decompression
# instead of stalling in front of it. Best-of-two over two real dumps was 91.3 s
# shared vs 93.3 s per-file, inside a 62% run-to-run spread, and the redundant
# unpickling is ~0.5% of the run's total CPU. A per-file pool also keeps a
# BrokenProcessPool from taking the rest of the run down with it.
@benchmark
def process_report_dump_file(reportSuffix, zone_tables, clickhouseClient,
                             file_name=None, stats=None, dash=None):
    """
    bz2 dump → ClickHouse in a single pass.

      * indexed_bzip2 decompresses on several C threads (GIL released)
      * newline-aligned chunks fan out to a process pool that does the parsing
      * finished CSV blocks fan out to upload threads that POST them

    All three stages run concurrently, so wall time is roughly the slowest
    single stage rather than the sum of the three.

    Returns (rows_uploaded, malformed_records) so the caller can record them
    in the tracking table.

    file_name defaults to the conventional report-<suffix>.sql.bz2, but is
    passed explicitly for dumps whose name does not follow it.

    stats, when given, is filled in with the rows and malformed counts even if
    this raises — the caller records them so a later run knows whether a failed
    attempt left anything behind in ClickHouse.
    """
    if not clickhouseClient:
        raise RuntimeError("No valid Clickhouse client")

    bz2_path   = f"{DUMP_DIR}/{file_name or f'report-{reportSuffix}.sql.bz2'}"
    csv_path   = f"{DEST_DUMP_DIR}/spots-sum-grid-ll-{reportSuffix}.csv"
    table_name = spots_table_name(reportSuffix)

    create_spots_table(table_name, clickhouseClient)

    if os.path.isfile(csv_path):
        return _upload_existing_csv(csv_path, table_name, reportSuffix), 0

    if not os.path.isfile(bz2_path):
        raise FileNotFoundError(bz2_path)

    file_size = os.path.getsize(bz2_path)
    if dash is None:
        print(f"[{reportSuffix}] Decompressing {file_size / 1024**2:.1f} MB  "
              f"→  {table_name}")

    errors: list = []
    upload_q: queue.Queue = queue.Queue(maxsize=UPLOAD_THREADS * 2)
    uploaders = [threading.Thread(target=_upload_worker,
                                  args=(upload_q, table_name, errors), daemon=True)
                 for _ in range(UPLOAD_THREADS)]
    for t in uploaders:
        t.start()

    write_q = None
    writer  = None
    if WRITE_CSV_CHECKPOINT:
        write_q = queue.Queue(maxsize=8)
        writer  = threading.Thread(target=_csv_writer_worker,
                                   args=(write_q, csv_path, errors), daemon=True)
        writer.start()

    progress  = Progress(f"[{reportSuffix}] rows", silent=dash is not None)
    malformed = 0
    pending: list = []

    def drain(fut):
        nonlocal malformed
        csv_bytes, n_rows, n_bad = fut.result()
        malformed += n_bad
        progress.update(n_rows)
        if dash is not None:
            dash.update(rows=n_rows, malformed=n_bad,
                        parse_q=len(pending), upload_q=upload_q.qsize())
        if csv_bytes:
            upload_q.put(csv_bytes)
            if write_q is not None:
                write_q.put(csv_bytes)

    try:
        with ProcessPoolExecutor(max_workers=PARSE_WORKERS,
                                 initializer=_init_parse_worker,
                                 initargs=zone_tables) as pool:
            buf = b''
            decompressed = 0
            with ibz2.open(bz2_path, parallelization=DECOMP_THREADS) as fin:
                while True:
                    block = fin.read(READ_CHUNK)
                    if not block:
                        break
                    decompressed += len(block)
                    if dash is not None:
                        # tell_compressed() is a bit offset and drops back to 0
                        # once the stream is exhausted, hence the clamp in
                        # Dashboard.update().
                        dash.update(compressed=fin.tell_compressed() // 8,
                                    decompressed=decompressed)
                    buf += block
                    nl = buf.rfind(b'\n')
                    if nl < 0:
                        continue
                    chunk, buf = buf[:nl + 1], buf[nl + 1:]
                    pending.append(pool.submit(_parse_chunk, chunk))

                    # Keep at most 2 chunks in flight per worker so the
                    # decompressor cannot run ahead and exhaust memory.
                    while len(pending) >= PARSE_WORKERS * 2:
                        drain(pending.pop(0))
                        progress.tick()
                    if dash is not None:
                        dash.tick()

            for fut in pending:
                drain(fut)
                if dash is not None:
                    dash.tick()
    finally:
        for _ in uploaders:
            upload_q.put(None)
        for t in uploaders:
            t.join()
        if writer is not None:
            write_q.put(None)
            writer.join()
        # Set after the uploaders have drained, so this is what actually
        # reached ClickHouse — including on the failure path.
        if stats is not None:
            stats['rows'] = progress.count
            stats['malformed'] = malformed

    progress.finish()
    if malformed:
        _emit(f"[{reportSuffix}] WARNING: skipped {malformed:,} malformed record(s)")
    if errors:
        raise errors[0]
    return progress.count, malformed


# ---------------------------------------------------------------------------
# Dump discovery and import tracking
# ---------------------------------------------------------------------------
#
# Which files to process used to be a hand-maintained list of date suffixes in
# this file, which drifted from what is actually on disk (it carried several
# 2024-xx-xx entries for files that are really 2026-xx-xx). Instead DUMP_DIR is
# scanned and every file is checked against a tracking table, so a dump is
# imported exactly once and new arrivals are picked up on their own.

# report-2026-08-20.sql.bz2 and report-2026-08-20-1.sql.bz2 are both real: when
# a day is dumped in more than one piece the parts get a -N suffix. The suffix
# stays part of the identity (so each part is tracked and CSV-named separately)
# while spots_table_name() only looks at the leading YYYY-MM, so every part of a
# month still lands in the same spots table.
REPORT_FILE_RE = re.compile(r"^report-(\d{4}-\d{2}-\d{2}(?:-\d+)?)\.sql\.bz2$")

# Any date inside a file name, for the EXTRA_REPORT_FILES escape hatch.
ANY_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

TRACKING_DDL = f"""
CREATE TABLE IF NOT EXISTS {TRACKING_TABLE} (
    `file_name`     varchar(128) NOT NULL,
    `report_date`   date         NOT NULL,
    `file_size`     bigint       NOT NULL,
    `file_mtime`    datetime     NOT NULL,
    `target_table`  varchar(64)  DEFAULT NULL,
    `status`        varchar(16)  NOT NULL,
    `rows_imported` bigint       DEFAULT NULL,
    `malformed`     bigint       DEFAULT NULL,
    `started_at`    datetime     DEFAULT NULL,
    `finished_at`   datetime     DEFAULT NULL,
    `duration_sec`  int          DEFAULT NULL,
    `error`         text,
    PRIMARY KEY (`file_name`),
    KEY `ft8_report_imports_status_IDX` (`status`, `report_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""


def ensure_tracking_table(conn):
    cur = conn.cursor()
    cur.execute(TRACKING_DDL)
    cur.close()


def describe_report_file(name: str, forced: bool = False):
    """
    Work out how one file name should be imported, or why it cannot be.

    Returns (file_dict, None) when the name is usable, else (None, reason).
    `forced` accepts a name that does not fit the mask — used for
    EXTRA_REPORT_FILES and for names given to --only — as long as a date can
    still be found in it, since the target spots table comes from that month.
    """
    m = REPORT_FILE_RE.match(name)
    if m is not None:
        suffix = m.group(1)
    elif forced:
        found = ANY_DATE_RE.search(name)
        if found is None:
            return None, ("no YYYY-MM-DD in the name, so the target spots "
                          "table cannot be determined")
        # Everything from the date up to the extension keeps the parts distinct.
        suffix = name[found.start():].removesuffix('.sql.bz2')
    else:
        return None, "name does not match report-YYYY-MM-DD[-N].sql.bz2"

    try:
        day = datetime.strptime(suffix[:10], '%Y-%m-%d').date()
    except ValueError:              # e.g. report-2026-13-45.sql.bz2
        return None, f"{suffix[:10]} is not a real date"

    path = os.path.join(DUMP_DIR, name)
    if not os.path.isfile(path):
        return None, "no such file in DUMP_DIR"

    st = os.stat(path)
    return dict(name=name, suffix=suffix, date=day, size=st.st_size,
                mtime=datetime.fromtimestamp(st.st_mtime).replace(microsecond=0),
                # only an exception if the mask itself rejected the name
                forced=m is None), None


def discover_report_files():
    """
    Every importable dump in DUMP_DIR, oldest first.

    Accepts report-YYYY-MM-DD[-N].sql.bz2 plus anything named in
    EXTRA_REPORT_FILES. Returns (matched, unmatched); `unmatched` holds
    (name, reason) pairs so odd files get reported rather than silently ignored.
    """
    extra = {n.lower() for n in EXTRA_REPORT_FILES}
    matched, unmatched = [], []

    for name in os.listdir(DUMP_DIR):
        if not name.endswith('.sql.bz2'):
            continue
        is_extra = name.lower() in extra
        if not (name.startswith('report-') or is_extra):
            continue

        f, reason = describe_report_file(name, forced=is_extra)
        if f is None:
            unmatched.append((name, reason))
        else:
            matched.append(f)

    # A listed exception that is not on disk is a config typo worth surfacing.
    present = {f['name'].lower() for f in matched}
    for name in EXTRA_REPORT_FILES:
        if name.lower() not in present:
            unmatched.append((name, "listed in EXTRA_REPORT_FILES but not "
                                    "found in DUMP_DIR"))

    matched.sort(key=lambda f: (f['date'], f['suffix']))
    return matched, sorted(unmatched)


def select_only(files, only: str):
    """
    Narrow the candidate list to the '|'-separated names in --only.

    Each selector is either a full file name or just the suffix, e.g.
    "report-2026-08-20-1.sql.bz2|2026-08-22". A selector that matches nothing
    on disk is reported rather than quietly ignored; one naming a file outside
    the mask is accepted, which makes --only the per-run escape hatch.
    """
    wanted = [s.strip() for s in only.split('|') if s.strip()]
    by_name = {f['name'].lower(): f for f in files}
    by_suffix = {f['suffix'].lower(): f for f in files}

    chosen, unknown = [], []
    for sel in wanted:
        key = sel.lower()
        f = by_name.get(key) or by_suffix.get(key)
        if f is None and not key.endswith('.sql.bz2'):
            f = by_name.get(f"report-{key}.sql.bz2")
        if f is not None:
            if f not in chosen:
                chosen.append(f)
            continue
        # Not discovered — maybe it is a file the mask rejects. Try it directly.
        name = sel if sel.endswith('.sql.bz2') else f"report-{sel}.sql.bz2"
        forced, reason = describe_report_file(name, forced=True)
        if forced is not None:
            chosen.append(forced)
        else:
            unknown.append((sel, reason))

    chosen.sort(key=lambda f: (f['date'], f['suffix']))
    return chosen, unknown


def load_tracking(conn):
    cur = conn.cursor(dictionary=True)
    cur.execute(f"SELECT file_name, file_size, status, rows_imported, "
                f"target_table, finished_at, error FROM {TRACKING_TABLE}")
    rows = {r['file_name']: r for r in cur.fetchall()}
    cur.close()
    return rows


def mark_started(conn, f, table_name):
    """Claim a file as in-flight, clearing any result from an earlier attempt."""
    cur = conn.cursor()
    cur.execute(f"""
        INSERT INTO {TRACKING_TABLE}
            (file_name, report_date, file_size, file_mtime, target_table,
             status, started_at)
        VALUES (%s, %s, %s, %s, %s, 'running', NOW()) AS new
        ON DUPLICATE KEY UPDATE
            report_date   = new.report_date,
            file_size     = new.file_size,
            file_mtime    = new.file_mtime,
            target_table  = new.target_table,
            status        = 'running',
            started_at    = NOW(),
            finished_at   = NULL,
            rows_imported = NULL,
            malformed     = NULL,
            duration_sec  = NULL,
            error         = NULL
    """, (f['name'], f['date'], f['size'], f['mtime'], table_name))
    cur.close()


def mark_finished(conn, f, rows, malformed, seconds):
    cur = conn.cursor()
    cur.execute(f"""UPDATE {TRACKING_TABLE}
                    SET status = 'done', rows_imported = %s, malformed = %s,
                        duration_sec = %s, finished_at = NOW(), error = NULL
                    WHERE file_name = %s""",
                (rows, malformed, int(seconds), f['name']))
    cur.close()


def mark_failed(conn, f, error, seconds, rows=0):
    """
    Record a failure, including how many rows had already been uploaded.

    That count is what makes the next run's retry decision possible: a file
    that failed having uploaded nothing can be reimported freely, while one
    that got part way through has rows in ClickHouse that a second import
    would add to rather than replace.
    """
    cur = conn.cursor()
    cur.execute(f"""UPDATE {TRACKING_TABLE}
                    SET status = 'failed', rows_imported = %s,
                        duration_sec = %s, finished_at = NOW(), error = %s
                    WHERE file_name = %s""",
                (rows, int(seconds), str(error)[:4000], f['name']))
    cur.close()


def plan_imports(files, tracked, skip_failed: bool = False):
    """
    Sort discovered files into what to do with each.

    todo      — never imported, plus anything left 'failed'/'running'
    imported  — status 'done'; left alone and recommended for archiving
    broken    — status 'failed' or 'running' (a run that died mid-file); these
                are retried unless skip_failed, and the ones that had already
                uploaded rows are called out, since the spots tables are
                SummingMergeTree and those rows will be counted twice
    changed   — 'done' but the file on disk is no longer the one imported
    """
    todo, imported, broken, changed = [], [], [], []
    for f in files:
        rec = tracked.get(f['name'])
        if rec is None:
            todo.append(f)
        elif rec['status'] == 'done':
            imported.append((f, rec))
            if rec['file_size'] != f['size']:
                changed.append((f, rec))
        else:
            broken.append((f, rec))
            if not skip_failed:
                todo.append(f)
    return todo, imported, broken, changed


def partial_rows(rec) -> int:
    """Rows a failed attempt had already pushed to ClickHouse."""
    return int(rec['rows_imported'] or 0)


def print_plan(files, unmatched, todo, imported, broken, changed, skip_failed):
    print(f"\n=== {DUMP_DIR}: {len(files)} report dump(s) found ===")

    if imported:
        total = sum(f['size'] for f, _ in imported)
        rows = sum(r['rows_imported'] or 0 for _, r in imported)
        print(f"\nAlready imported — not touched ({len(imported)} file(s), "
              f"{total / 1024**3:.1f} GB, {rows:,} rows):")
        width = max(len(f['name']) for f, _ in imported)
        for f, rec in imported:
            print(f"   {f['name']:<{width}}  {(rec['rows_imported'] or 0):>12,} "
                  f"rows  imported {rec['finished_at']}")

    if changed:
        print(f"\nWARNING: {len(changed)} imported file(s) differ on disk from "
              f"what was imported — replaced or still downloading:")
        for f, rec in changed:
            print(f"   {f['name']}  tracked {rec['file_size']:,} B, "
                  f"now {f['size']:,} B  (left alone; delete its tracking row "
                  f"to reimport)")

    if broken:
        dirty = [(f, rec) for f, rec in broken if partial_rows(rec)]
        print(f"\n{len(broken)} file(s) from an earlier run did not finish"
              f"{' — being retried' if not skip_failed else ''}:")
        width = max(len(f['name']) for f, _ in broken)
        for f, rec in broken:
            why = (rec['error'] or '').splitlines()[0][:100] if rec['error'] \
                else 'interrupted before it could finish'
            got = partial_rows(rec)
            landed = (f"{got:,} rows already uploaded" if got
                      else "nothing uploaded, clean retry")
            print(f"   {f['name']:<{width}}  [{rec['status']}]  {landed}")
            print(f"   {'':<{width}}   {why}")

        if skip_failed:
            print("\n   --skip-failed given, so these are left as they are.")
        elif dirty:
            print(f"\n   WARNING: {len(dirty)} of them had already uploaded rows. "
                  f"A dump spans many days,\n   so those rows cannot be dropped by "
                  f"partition — the spots tables are\n   SummingMergeTree, and "
                  f"reimporting will ADD to the cnt of the rows that\n   already "
                  f"landed rather than replacing them. Use --skip-failed if you "
                  f"would\n   rather clean up first.")

    if unmatched:
        print(f"\nIgnored ({len(unmatched)}) — add to EXTRA_REPORT_FILES or "
              f"name in --only to import anyway:")
        for name, reason in unmatched:
            print(f"   {name}  ({reason})")

    if todo:
        total = sum(f['size'] for f in todo)
        print(f"\nTo import ({len(todo)} file(s), {total / 1024**3:.1f} GB):")
        width = max(len(f['name']) for f in todo)
        for f in todo:
            print(f"   {f['name']:<{width}}  {f['size'] / 1024**2:>8,.0f} MB  "
                  f"-> {spots_table_name(f['suffix'])}"
                  f"{'   [exception]' if f.get('forced') else ''}")
    else:
        print("\nNothing new to import.")


def recommend_archive(imported):
    """Suggest moving finished dumps aside; never moves anything itself."""
    if not imported:
        return
    total = sum(f['size'] for f, _ in imported)
    print(f"\n--- Recommended: archive {len(imported)} imported dump(s), "
          f"{total / 1024**3:.1f} GB ---")
    print(f"They are recorded in {TRACKING_TABLE} and will never be imported "
          f"again, so they\nonly cost space in {DUMP_DIR}. To move them aside "
          f"(PowerShell):\n")
    names = ",".join(f"'{f['name']}'" for f, _ in imported)
    print(f"    New-Item -ItemType Directory -Force '{ARCHIVE_DIR}'")
    print(f"    {names} | ForEach-Object {{ "
          f"Move-Item (Join-Path '{DUMP_DIR}' $_) '{ARCHIVE_DIR}' }}")


def processReportFiles(zone_tables, skip_failed=False, dry_run=False, only=None):
    mysqlConn = connectToMySQLDB('main')
    if mysqlConn is None:
        return
    # Reads and writes share this connection for the whole run; without
    # autocommit the first SELECT would pin a REPEATABLE READ snapshot.
    mysqlConn.autocommit = True

    try:
        ensure_tracking_table(mysqlConn)
        files, unmatched = discover_report_files()

        if only:
            files, unknown = select_only(files, only)
            if unknown:
                print(f"\n--only: {len(unknown)} selector(s) matched nothing:")
                for sel, reason in unknown:
                    print(f"   {sel}  ({reason})")
            if not files:
                print("--only matched no importable file; nothing to do.")
                return
            unmatched = []          # the mask is irrelevant under --only
            print(f"\n--only: restricted to {len(files)} file(s): "
                  f"{', '.join(f['name'] for f in files)}")

        tracked = load_tracking(mysqlConn)
        todo, imported, broken, changed = plan_imports(files, tracked, skip_failed)

        print_plan(files, unmatched, todo, imported, broken, changed, skip_failed)
        if only and imported and not todo:
            print("\nThe selected file(s) are already imported. To redo one, "
                  f"delete its row from {TRACKING_TABLE} first — and remember "
                  "the\nspots tables are SummingMergeTree, so a second import "
                  "adds to cnt rather than replacing it.")
        if not only:
            recommend_archive(imported)

        if dry_run:
            print("\n[--dry-run] Stopping before any import.")
            return
        if not todo:
            return

        # One file at a time: a single file already keeps every core busy
        # (PARSE_WORKERS processes plus the decompressor's own threads), so
        # running files concurrently only adds memory pressure and ClickHouse
        # merge load.
        client = connectToClickHouseDB()
        if not client:
            return

        print(f"\n=== Importing {len(todo)} file(s), {PARSE_WORKERS} parse "
              f"workers / {UPLOAD_THREADS} upload threads ===")

        ok = failed = 0
        dash = Dashboard(todo)
        dash.open()
        try:
            for i, f in enumerate(todo, 1):
                table_name = spots_table_name(f['suffix'])
                mark_started(mysqlConn, f, table_name)
                dash.start_file(i, f)
                started = time.monotonic()
                stats: dict = {}
                try:
                    rows, malformed = process_report_dump_file(
                        f['suffix'], zone_tables, client, file_name=f['name'],
                        stats=stats, dash=dash)
                    mark_finished(mysqlConn, f, rows, malformed,
                                  time.monotonic() - started)
                    ok += 1
                    dash.end_file(f, True, rows)
                    dash.emit(f"  {C_OK}✓{C_RST} {f['name']} — {rows:,} rows -> "
                              f"{table_name} in {_hms(time.monotonic() - started)}")
                except KeyboardInterrupt:
                    got = stats.get('rows', 0)
                    mark_failed(mysqlConn, f, 'interrupted by user',
                                time.monotonic() - started, rows=got)
                    dash.end_file(f, False, got)
                    dash.emit(f"  {C_WARN}■{C_RST} {f['name']} INTERRUPTED after "
                              f"{got:,} row(s) — marked failed in {TRACKING_TABLE}")
                    raise
                except Exception as exc:
                    got = stats.get('rows', 0)
                    mark_failed(mysqlConn, f, exc, time.monotonic() - started,
                                rows=got)
                    failed += 1
                    dash.end_file(f, False, got)
                    dash.emit(f"  {C_BAD}✗{C_RST} {f['name']} FAILED after "
                              f"{got:,} row(s): {exc}")
        finally:
            dash.close()

        print(f"\n{C_HI}=== {ok} imported, {failed} failed, "
              f"{dash.run_rows:,} rows in {_hms(dash.elapsed)} ==={C_RST}")
        if failed:
            print(f"Failed files stay in {TRACKING_TABLE} with status 'failed'; "
                  f"see the note above before retrying.")
    finally:
        if mysqlConn.is_connected():
            mysqlConn.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Import every new report-YYYY-MM-DD.sql.bz2 from DUMP_DIR "
                    "into ClickHouse. Files already recorded as imported in "
                    f"{TRACKING_TABLE} are skipped.")
    p.add_argument('--dry-run', action='store_true',
                   help="show what would be imported and stop")
    p.add_argument('--skip-failed', action='store_true',
                   help="leave files left at 'failed' or 'running' by an "
                        "earlier run alone; by default they are reimported")
    p.add_argument('--retry-failed', action='store_true',
                   help="accepted for compatibility; retrying failed files is "
                        "now the default")
    live = p.add_mutually_exclusive_group()
    live.add_argument('--live', action='store_true',
                      help="force the live redrawing block even though stdout "
                           "does not look like a terminal. For a console that "
                           "handles VT but fails isatty(); in PyCharm prefer "
                           "its 'Emulate terminal in output console' option, "
                           "since its plain Run console ignores cursor moves.")
    live.add_argument('--no-live', action='store_true',
                      help="never redraw in place; log one plain progress "
                           "line every few seconds instead")
    p.add_argument('--only', metavar='A|B|C', default=None,
                   help="import only these dumps, '|'-separated. Each is a "
                        "file name or just its suffix, e.g. "
                        "\"report-2026-08-20-1.sql.bz2|2026-08-22\". Accepts "
                        "names the mask would otherwise reject.")
    return p.parse_args(argv)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    args = parse_args()

    # Autodetection happens at import, before the flags are known; honour an
    # explicit --live/--no-live over it.
    if args.live:
        LIVE = _enable_ansi(force=True)
    elif args.no_live:
        LIVE = False

    try:
        startDT = datetime.now()
        print("CSV import program started at: " + str(startDT))
        if LIVE:
            print("Live display on. If the block below is garbled, rerun with "
                  "--no-live.")

        # --dry-run only reports the plan; building the zone tables costs a
        # full scan of the station table and nothing in the plan needs them.
        zone_tables = ({}, [], [], []) if args.dry_run else getStationZonesInfo()

        if args.dry_run or len(zone_tables[0]) > 0:
            processReportFiles(zone_tables, skip_failed=args.skip_failed,
                               dry_run=args.dry_run, only=args.only)
        else:
            print('Error - station zone table is empty')

        print(f"CSV import program ended at: {str(datetime.now())}, "
              f"total time spent: {str(datetime.now() - startDT)}")
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
    except Exception as e:
        print("Processing error: ", e)
