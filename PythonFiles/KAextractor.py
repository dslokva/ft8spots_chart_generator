#!/usr/bin/env python3
"""
KAextractor.py - ionosphere state updater from NOAA/SWPC Daily Geomagnetic Data.

Mirrors the DGD (Daily Geomagnetic Data) files published at

  https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/annual_reports/
  daily_solar_indices_summaries/daily_geomagnetic_data/

into PythonFiles/Geo-Mag-Data/DGD-raw and loads them into ClickHouse for the
Grafana dashboards.

Each DGD file holds, per UT day, the 24-hour A index and the eight 3-hourly
K indices for three sources:

  fredericksburg  middle latitude station
  college         high latitude station
  planetary       estimated planetary (Kp/Ap), published in thirds since 2022Q4

The directory mixes final annual files with quarterly ones, and the current
quarter (e.g. 2026Q4_DGD.txt) is rewritten every three hours, so the same day
arrives repeatedly with different values. Both target tables are
ReplacingMergeTree keyed on (station, day) and versioned by the file's
":Issued:" timestamp, so the most recently issued figure for a day wins and
re-importing a growing file is cheap and idempotent.

Typical use:

  python KAextractor.py                 # sync: fetch changed files, import them
  python KAextractor.py --current       # only the current year/quarter (cron)
  python KAextractor.py --force         # re-download and re-import everything
  python KAextractor.py --reimport      # re-parse local raw files, no network
  python KAextractor.py --parse-only    # parse and report, touch no database
"""

import os
import re
import ssl
import sys
import glob
import time
import socket
import fnmatch
import hashlib
import argparse
import urllib.error
import urllib.request
from datetime import datetime, date, timedelta, timezone

from clickhouse_driver import Client

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_URL = ("https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/"
            "annual_reports/daily_solar_indices_summaries/"
            "daily_geomagnetic_data/")

dir_path = os.path.dirname(os.path.realpath(__file__))

GEOMAG_DIR = os.path.join(dir_path, "Geo-Mag-Data")
RAW_DIR    = os.path.join(GEOMAG_DIR, "DGD-raw")

# Historical DGD files already present on disk. They are parsed alongside the
# downloaded mirror: the folder still holds final annual files for 2019-2024
# that NOAA has since dropped from the web listing.
EXTRA_LOCAL_DIRS = [
    os.path.join(GEOMAG_DIR, "K-A-SFI-Data-1994-2022"),
]

CH_HOST     = "127.0.0.1"
CH_PORT_TCP = 9000
CH_USER     = "default"
CH_PASSWORD = "1q2w3e$R"
CH_DB       = "default"

T_DAILY = "geomag_daily"
T_K3H   = "geomag_k_3h"
T_FILES = "geomag_dgd_files"

STATIONS = ("fredericksburg", "college", "planetary")

HTTP_TIMEOUT = 60
USER_AGENT   = "ft8spots-chart-generator/KAextractor (local research use)"
INSERT_BATCH = 100_000

# ---------------------------------------------------------------------------
# K -> amplitude conversions
# ---------------------------------------------------------------------------

# Station ak scale (SWPC): ak for K = 0..9.
_AK_BY_K = (0, 3, 7, 15, 27, 48, 80, 140, 240, 400)

# Planetary ap scale indexed by round(Kp * 3) = 0..27, i.e. Kp in thirds
# (Mayaud 1980). Planetary K has been published in thirds since 2022Q4.
_AP_BY_THIRD = (0, 2, 3, 4, 5, 6, 7, 9, 12, 15, 18, 22, 27, 32, 39, 48,
                56, 67, 80, 94, 111, 132, 154, 179, 207, 236, 300, 400)


def amplitude_from_k(k, station):
    """Equivalent 3-hourly amplitude (ak / ap) for one K value, or None."""
    if k is None:
        return None
    if station == "planetary":
        idx = int(round(k * 3))
        return _AP_BY_THIRD[max(0, min(idx, len(_AP_BY_THIRD) - 1))]
    idx = int(round(k))
    return _AK_BY_K[max(0, min(idx, len(_AK_BY_K) - 1))]


def g_scale(k_max):
    """NOAA G storm scale from the day's largest K index."""
    if k_max is None:
        return 0
    for level, threshold in ((5, 9), (4, 8), (3, 7), (2, 6), (1, 5)):
        if k_max >= threshold:
            return level
    return 0


# ---------------------------------------------------------------------------
# DGD parsing
# ---------------------------------------------------------------------------

# "2017 10 01    10  3 1 3 2 ..."  (1997 onwards)
DATE_NEW_RE = re.compile(r'^\s*(\d{4})\s+(\d{1,2})\s+(\d{1,2})\s')
# "01 Jan 94      21  3-3-4-4-..."  (1994-1996)
DATE_OLD_RE = re.compile(r'^\s*(\d{1,2})\s+([A-Za-z]{3})\s+(\d{2})\s')
# Numbers keep their sign so the packed "2-1-1" reads as 2, -1, -1. "*" is the
# pre-1997 missing marker, "-1" the modern one.
TOKEN_RE    = re.compile(r'-?\d+(?:\.\d+)?|\*')
# Pre-1997 K indices are dash separated ("3-3-4"); turn the separators into
# spaces before tokenising so they are not read as negative numbers.
OLD_SEP_RE  = re.compile(r'(?<=[\d*])-(?=[\d*])')
# The issue stamp is the row version, and its spelling drifted over 30 years:
# ":Issued: 2130 UT 07 Jan 2018", ":Issued: 1640 UTC 29 Feb 2024",
# ":Created: 1900 UT 17 Dec 1998", ":Issued: Jan 02 2017". Rather than one
# regex per shape, pull the time, month, year and day out of the line in that
# order - each is unambiguous once the previous one has been removed.
HEADER_RE = re.compile(r'^:(?:Issued|Created):\s*(.+)$', re.IGNORECASE)
HHMM_RE   = re.compile(r'(\d{4})\s*UTC?\b', re.IGNORECASE)
YEAR_IN_RE = re.compile(r'\b(\d{4})\b')
DAY_IN_RE  = re.compile(r'\b(\d{1,2})\b')
MON_IN_RE  = re.compile(r'[A-Za-z]{3}')

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


class DayRecord:
    """One UT day of one station: the daily A index and eight 3-hourly K."""

    __slots__ = ("day", "station", "a_index", "k")

    def __init__(self, day, station, a_index, k):
        self.day = day
        self.station = station
        self.a_index = a_index
        self.k = k          # list of 8 floats / None

    @property
    def k_present(self):
        return [v for v in self.k if v is not None]

    @property
    def k_max(self):
        present = self.k_present
        return max(present) if present else None

    @property
    def k_avg(self):
        present = self.k_present
        return round(sum(present) / len(present), 3) if present else None

    @property
    def a_from_k(self):
        """A index rebuilt from the K indices.

        The source leaves A at -1 until the UT day is complete, so this fills
        the gap for today's row on a dashboard. Averages the amplitudes of the
        K values that are present rather than assuming all eight are.
        """
        amps = [amplitude_from_k(v, self.station) for v in self.k if v is not None]
        return int(round(sum(amps) / len(amps))) if amps else None


def _num(token):
    """DGD token -> float, or None when the value is missing."""
    if token == "*":
        return None
    value = float(token)
    return None if value < 0 else value


def parse_issued(text):
    """The file's issue timestamp, or None when the header is absent."""
    for line in text.splitlines()[:12]:
        m = HEADER_RE.match(line)
        if not m:
            continue
        rest = m.group(1)

        hhmm = "0000"
        tm = HHMM_RE.search(rest)
        if tm:
            hhmm = tm.group(1)
            rest = rest[:tm.start()] + " " + rest[tm.end():]

        month = None
        for token in MON_IN_RE.findall(rest):
            if token.lower() in _MONTHS:
                month = _MONTHS[token.lower()]
                rest = rest.replace(token, " ", 1)
                break

        ym = YEAR_IN_RE.search(rest)
        if month is None or ym is None:
            continue
        year = int(ym.group(1))
        rest = rest[:ym.start()] + " " + rest[ym.end():]

        dm = DAY_IN_RE.search(rest)
        try:
            return datetime(year, month, int(dm.group(1)) if dm else 1,
                            int(hhmm[:2]), int(hhmm[2:]))
        except ValueError:
            return None
    return None


def parse_dgd(text, source_name=""):
    """Parse a DGD file body.

    Returns (issued, records, problems) where records is a flat list of
    DayRecord - three per data line - and problems lists lines that looked like
    data but did not yield the expected 27 values.
    """
    issued = parse_issued(text)
    records = []
    problems = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.startswith((":", "#")):
            continue

        m = DATE_NEW_RE.match(line)
        if m:
            year, month, day = (int(g) for g in m.groups())
            rest = line[m.end():]
        else:
            m = DATE_OLD_RE.match(line)
            if not m:
                continue
            day_s, mon_s, yy = m.groups()
            month = _MONTHS.get(mon_s.lower())
            if month is None:
                continue
            yy = int(yy)
            year = 1900 + yy if yy >= 50 else 2000 + yy
            day = int(day_s)
            rest = OLD_SEP_RE.sub(' ', line[m.end():])

        try:
            when = date(year, month, day)
        except ValueError:
            problems.append((lineno, "bad date", line.rstrip()))
            continue

        tokens = TOKEN_RE.findall(rest)
        if len(tokens) != 27:
            problems.append((lineno, f"{len(tokens)} values, expected 27",
                             line.rstrip()))
            continue

        for i, station in enumerate(STATIONS):
            chunk = tokens[i * 9:(i + 1) * 9]
            a_raw = _num(chunk[0])
            records.append(DayRecord(
                day=when,
                station=station,
                a_index=None if a_raw is None else int(a_raw),
                k=[_num(t) for t in chunk[1:]],
            ))

    if problems and source_name:
        for lineno, why, line in problems[:5]:
            print(f"    ! {source_name}:{lineno} {why}: {line[:80]}")
        if len(problems) > 5:
            print(f"    ! {source_name}: {len(problems) - 5} more bad line(s)")

    return issued, records, problems


def build_rows(records, issued, version, source_file):
    """DayRecord list -> (daily rows, 3-hourly rows) ready for INSERT."""
    daily, k3h = [], []

    for r in records:
        k_max = r.k_max
        daily.append((
            r.day, r.station, r.a_index,
            r.k[0], r.k[1], r.k[2], r.k[3], r.k[4], r.k[5], r.k[6], r.k[7],
            k_max, r.k_avg, r.a_from_k, g_scale(k_max),
            issued, source_file, version,
        ))
        midnight = datetime(r.day.year, r.day.month, r.day.day)
        for slot, k in enumerate(r.k):
            k3h.append((
                midnight + timedelta(hours=3 * slot), r.day, r.station, slot,
                k, amplitude_from_k(k, r.station),
                issued, source_file, version,
            ))

    return daily, k3h


def resolve_issued(issued, remote_mtime, day_max):
    """The timestamp a file's rows are versioned by.

    Prefers the ":Issued:" header, but takes the listing's modification time
    when that is later: several annual files carry a stale header that predates
    the data inside them (2011_DGD.txt claims 05 Jan 2011 yet covers all of
    2011), and the listing shows when the file was really rewritten. With
    neither available, fall back to the week after the period the file covers,
    which is when NOAA issues these - a guess, but a deterministic one that
    does not depend on local file timestamps.
    """
    if issued is None and remote_mtime is None:
        return datetime(day_max.year, day_max.month, day_max.day) + timedelta(days=7)
    if issued is None:
        return remote_mtime
    if remote_mtime is not None and remote_mtime > issued:
        return remote_mtime
    return issued


def row_version(file_name, issued):
    """Version for ReplacingMergeTree: annual files outrank quarterly ones.

    The quarterly files are preliminary - the current quarter is rewritten
    every three hours - while the annual roll-up is the corrected archive, so
    it has to win for days both cover regardless of issue dates. Packing the
    rank above the timestamp keeps a single UInt64 ordering both ways: newer
    issue wins within a rank, annual wins across ranks.
    """
    _, quarter = file_year_quarter(file_name)
    rank = 0 if quarter else 1
    return (rank << 32) | int(issued.replace(tzinfo=timezone.utc).timestamp())


# ---------------------------------------------------------------------------
# Remote listing / download
# ---------------------------------------------------------------------------

LISTING_RE = re.compile(
    r'<a href="(?P<name>[^"/?]*_DGD\.txt)">[^<]*</a></td>'
    r'\s*<td[^>]*>\s*(?P<mtime>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*</td>'
    r'\s*<td[^>]*>\s*(?P<size>[^<]*?)\s*</td>',
    re.IGNORECASE)


class RemoteFile:
    __slots__ = ("name", "mtime", "size")

    def __init__(self, name, mtime, size):
        self.name = name
        self.mtime = mtime
        self.size = size

    @property
    def url(self):
        return BASE_URL + self.name


def _urlopen(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)


def fetch_listing():
    """Scrape the directory index into RemoteFile objects."""
    with _urlopen(BASE_URL) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    files = []
    for m in LISTING_RE.finditer(html):
        try:
            mtime = datetime.strptime(m.group("mtime"), "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        files.append(RemoteFile(m.group("name"), mtime, m.group("size")))

    files.sort(key=lambda f: f.name)
    return files


def download(rf, dest_dir, retries=3):
    """Fetch one file into dest_dir. Returns its bytes, or None on failure."""
    path = os.path.join(dest_dir, rf.name)
    for attempt in range(1, retries + 1):
        try:
            with _urlopen(rf.url) as resp:
                body = resp.read()
            with open(path, "wb") as fh:
                fh.write(body)
            # Keep the mirror's mtime aligned with the server's.
            stamp = rf.mtime.replace(tzinfo=timezone.utc).timestamp()
            os.utime(path, (stamp, stamp))
            return body
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as e:
            if attempt == retries:
                print(f"    ! download failed for {rf.name}: {e}")
                return None
            time.sleep(2 * attempt)
    return None


# ---------------------------------------------------------------------------
# ClickHouse
# ---------------------------------------------------------------------------

DDL_DAILY = """
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    `day`         Date,
    `station`     LowCardinality(String),
    `a_index`     Nullable(Int16),
    `k0`          Nullable(Float32),
    `k1`          Nullable(Float32),
    `k2`          Nullable(Float32),
    `k3`          Nullable(Float32),
    `k4`          Nullable(Float32),
    `k5`          Nullable(Float32),
    `k6`          Nullable(Float32),
    `k7`          Nullable(Float32),
    `k_max`       Nullable(Float32),
    `k_avg`       Nullable(Float32),
    `a_from_k`    Nullable(UInt16),
    `g_scale`     UInt8,
    `issued`      DateTime,
    `source_file` LowCardinality(String),
    `version`     UInt64
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYear(day)
ORDER BY (station, day)
"""

DDL_K3H = """
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    `ts`          DateTime,
    `day`         Date,
    `station`     LowCardinality(String),
    `slot`        UInt8,
    `k`           Nullable(Float32),
    `amplitude`   Nullable(UInt16),
    `issued`      DateTime,
    `source_file` LowCardinality(String),
    `version`     UInt64
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYear(ts)
ORDER BY (station, ts)
"""

DDL_FILES = """
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    `file_name`    String,
    `url`          String,
    `remote_mtime` DateTime,
    `remote_size`  String,
    `local_bytes`  UInt64,
    `sha256`       String,
    `issued`       DateTime,
    `rows_daily`   UInt32,
    `rows_k3h`     UInt32,
    `day_min`      Date,
    `day_max`      Date,
    `imported_at`  DateTime
)
ENGINE = ReplacingMergeTree(imported_at)
ORDER BY file_name
"""

DAILY_COLS = ("day, station, a_index, k0, k1, k2, k3, k4, k5, k6, k7, "
              "k_max, k_avg, a_from_k, g_scale, issued, source_file, version")
K3H_COLS   = "ts, day, station, slot, k, amplitude, issued, source_file, version"
FILES_COLS = ("file_name, url, remote_mtime, remote_size, local_bytes, sha256, "
              "issued, rows_daily, rows_k3h, day_min, day_max, imported_at")


def connect(args):
    client = Client(host=args.host, port=args.port, user=args.user,
                    password=args.password, database=args.db)
    version = client.execute("SELECT version()")[0][0]
    print(f"Connected to ClickHouse {version} at {args.host}:{args.port}, "
          f"database {args.db}")
    return client


def create_tables(client, db, recreate=False):
    if recreate:
        for table in (T_DAILY, T_K3H, T_FILES):
            client.execute(f"DROP TABLE IF EXISTS {db}.{table}")
            client.execute(f"DROP VIEW IF EXISTS {db}.{table}_latest")
        print(f"Dropped {T_DAILY}, {T_K3H}, {T_FILES}")

    for ddl, table in ((DDL_DAILY, T_DAILY), (DDL_K3H, T_K3H),
                       (DDL_FILES, T_FILES)):
        client.execute(ddl.format(db=db, table=table))

    # Reading through FINAL is what hides the superseded copies of a day. The
    # dashboards query these views so no panel has to remember the keyword.
    for table in (T_DAILY, T_K3H):
        client.execute(f"CREATE OR REPLACE VIEW {db}.{table}_latest AS "
                       f"SELECT * FROM {db}.{table} FINAL")


TRACK_FIELDS = tuple(c.strip() for c in FILES_COLS.split(","))


def load_tracking(client, db):
    """file_name -> the whole tracking row of the last import, as a dict."""
    rows = client.execute(f"SELECT {FILES_COLS} FROM {db}.{T_FILES} FINAL")
    return {r[0]: dict(zip(TRACK_FIELDS, r)) for r in rows}


def restamp_tracking(client, db, known, rf, body):
    """Record new listing metadata for a file whose bytes did not change.

    Without this the comparison that skips the download never converges: the
    row would keep the old mtime and every future run would fetch the file
    again only to discard it. Keeps the parsed figures, which still hold.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    row = dict(known)
    row.update(url=rf.url, remote_mtime=rf.mtime, remote_size=rf.size,
               local_bytes=len(body),
               # imported_at is the version column, so it has to move forward
               # even when two runs land in the same second.
               imported_at=max(now, known["imported_at"] + timedelta(seconds=1)))
    insert_rows(client, db, T_FILES, FILES_COLS,
                [tuple(row[f] for f in TRACK_FIELDS)])


def insert_rows(client, db, table, columns, rows):
    for start in range(0, len(rows), INSERT_BATCH):
        client.execute(f"INSERT INTO {db}.{table} ({columns}) VALUES",
                       rows[start:start + INSERT_BATCH])


# ---------------------------------------------------------------------------
# Source selection
# ---------------------------------------------------------------------------

YEAR_RE = re.compile(r'^(\d{4})(?:Q([1-4]))?_DGD\.txt$', re.IGNORECASE)


def file_year_quarter(name):
    m = YEAR_RE.match(os.path.basename(name))
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2)) if m.group(2) else None


def is_current(name, today=None):
    """True for the files NOAA is still appending to: this year's annual file
    and this quarter's file."""
    today = today or datetime.now(timezone.utc).date()
    year, quarter = file_year_quarter(name)
    if year != today.year:
        return False
    return quarter is None or quarter == (today.month - 1) // 3 + 1


def matches_filters(name, args):
    year, _ = file_year_quarter(name)
    if year is None:
        return False
    if args.since and year < args.since:
        return False
    if args.only and not any(fnmatch.fnmatch(name, pat) for pat in args.only):
        return False
    if args.current and not is_current(name):
        return False
    return True


def local_dgd_files(args):
    """Raw mirror plus the historical folders; the mirror wins on name clash."""
    seen = {}
    directories = ([] if args.no_extra else EXTRA_LOCAL_DIRS) + [args.raw_dir]
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for path in sorted(glob.glob(os.path.join(directory, "*_DGD.txt"))):
            seen[os.path.basename(path)] = path
    return [seen[name] for name in sorted(seen)]


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

class Totals:
    def __init__(self):
        self.files = 0
        self.skipped = 0
        self.failed = 0
        self.daily = 0
        self.k3h = 0
        self.problems = 0


def import_file(client, args, name, body, url, remote_mtime, remote_size,
                totals):
    """Parse one DGD body and load it. Returns True when rows were produced."""
    text = body.decode("utf-8", errors="replace")
    issued, records, problems = parse_dgd(text, name)
    totals.problems += len(problems)

    if not records:
        print(f"  {name:<18} no data rows - skipped")
        totals.failed += 1
        return False

    days = [r.day for r in records]
    day_min, day_max = min(days), max(days)

    stamped = issued is not None
    issued = resolve_issued(issued, remote_mtime, day_max)
    version = row_version(name, issued)
    daily, k3h = build_rows(records, issued, version, name)

    print(f"  {name:<18} {day_min} .. {day_max}  "
          f"{len(daily):>5} daily / {len(k3h):>6} 3h rows  "
          f"issued {issued:%Y-%m-%d %H:%M}{'' if stamped else ' (assumed)'}")

    totals.files += 1
    totals.daily += len(daily)
    totals.k3h += len(k3h)

    if args.parse_only or args.dry_run:
        return True

    insert_rows(client, args.db, T_DAILY, DAILY_COLS, daily)
    insert_rows(client, args.db, T_K3H, K3H_COLS, k3h)
    insert_rows(client, args.db, T_FILES, FILES_COLS, [(
        name, url, remote_mtime or issued, remote_size, len(body),
        hashlib.sha256(body).hexdigest(), issued,
        len(daily), len(k3h), day_min, day_max,
        datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
    )])
    return True


def sync_remote(client, args, totals):
    """Download the files the listing shows as new or changed, and import them.

    Returns the set of file names that are now accounted for - imported, or
    confirmed already current. A name whose download failed is deliberately
    left out so that import_local() can still fall back to a local copy.
    """
    print(f"Listing {BASE_URL}")
    try:
        listing = fetch_listing()
    except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as e:
        print(f"  ! cannot read the directory listing: {e}")
        return None

    print(f"  {len(listing)} DGD file(s) published")
    selected = [rf for rf in listing if matches_filters(rf.name, args)]
    if len(selected) != len(listing):
        print(f"  {len(selected)} selected by filters")

    tracked = ({} if (args.parse_only or args.dry_run)
               else load_tracking(client, args.db))
    covered = set()

    for rf in selected:
        known = tracked.get(rf.name)
        mirrored = os.path.join(args.raw_dir, rf.name)
        # The current quarter is rewritten every three hours; a changed
        # mtime/size in the listing is what marks it for a refresh.
        unchanged = (known is not None
                     and known["remote_mtime"] == rf.mtime
                     and known["remote_size"] == rf.size
                     and os.path.exists(mirrored))
        if unchanged and not args.force:
            totals.skipped += 1
            covered.add(rf.name)
            continue

        body = download(rf, args.raw_dir)
        if body is None:
            totals.failed += 1
            continue

        if (known is not None and not args.force
                and known["sha256"] == hashlib.sha256(body).hexdigest()):
            # The listing moved but the bytes did not - no need to reload rows.
            print(f"  {rf.name:<18} re-stamped, content unchanged")
            restamp_tracking(client, args.db, known, rf, body)
            totals.skipped += 1
            covered.add(rf.name)
            continue

        if import_file(client, args, rf.name, body, rf.url, rf.mtime, rf.size,
                       totals):
            covered.add(rf.name)

    if totals.skipped:
        print(f"  {totals.skipped} file(s) already up to date")

    return covered


def import_local(client, args, totals, skip_names=()):
    paths = [p for p in local_dgd_files(args)
             if os.path.basename(p) not in skip_names
             and matches_filters(os.path.basename(p), args)]
    if not paths:
        return
    print(f"Local DGD files: {len(paths)}")

    # Local files carry no listing metadata, so content is the only change
    # signal: skip the ones whose bytes are already in the tracking table.
    recheck = args.force or args.reimport
    tracked = ({} if (recheck or args.parse_only or args.dry_run)
               else load_tracking(client, args.db))

    for path in paths:
        name = os.path.basename(path)
        with open(path, "rb") as fh:
            body = fh.read()

        known = tracked.get(name)
        if known is not None and known["sha256"] == hashlib.sha256(body).hexdigest():
            totals.skipped += 1
            continue

        # No remote mtime here on purpose: the local file's timestamp says when
        # this machine fetched or cloned it, not when NOAA wrote it, so it is
        # worthless as a version. resolve_issued() falls back to the period.
        import_file(client, args, name, body, path, None,
                    f"{len(body) / 1024:.1f}K", totals)


def report(client, db):
    print("\nClickHouse contents")
    rows = client.execute(
        f"SELECT station, count(), min(day), max(day), "
        f"       countIf(a_index IS NULL), round(avg(a_index), 1) "
        f"FROM {db}.{T_DAILY}_latest GROUP BY station ORDER BY station")
    print(f"  {'station':<16}{'days':>8}{'from':>13}{'to':>13}"
          f"{'A missing':>11}{'avg A':>8}")
    for station, n, dmin, dmax, missing, avg_a in rows:
        print(f"  {station:<16}{n:>8,}{str(dmin):>13}{str(dmax):>13}"
              f"{missing:>11,}{avg_a if avg_a is not None else 0:>8}")

    total_k = client.execute(f"SELECT count() FROM {db}.{T_K3H}_latest")[0][0]
    print(f"  {T_K3H}: {total_k:,} rows")

    latest = client.execute(
        f"SELECT day, a_index, a_from_k, k_max, g_scale "
        f"FROM {db}.{T_DAILY}_latest WHERE station = 'planetary' "
        f"ORDER BY day DESC LIMIT 5")
    if latest:
        print("  latest planetary days (day, A, A from K, max K, G):")
        for row in latest:
            print("   ", "  ".join(str(v) for v in row))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Mirror NOAA/SWPC Daily Geomagnetic Data (K and A indices) "
                    "into ClickHouse.")

    p.add_argument("--force", action="store_true",
                   help="re-download and re-import every selected file")
    p.add_argument("--reimport", action="store_true",
                   help="re-parse the local raw files, no network access")
    p.add_argument("--parse-only", action="store_true",
                   help="parse and report only, never touch ClickHouse")
    p.add_argument("--dry-run", action="store_true",
                   help="download and parse, but write no rows")

    p.add_argument("--only", action="append", metavar="GLOB",
                   help="restrict to file names matching GLOB "
                        "(e.g. '2026Q*_DGD.txt'); repeatable")
    p.add_argument("--since", type=int, metavar="YEAR",
                   help="skip files older than YEAR")
    p.add_argument("--current", action="store_true",
                   help="only the files NOAA is still appending to "
                        "(this year and this quarter)")
    p.add_argument("--no-extra", action="store_true",
                   help="do not read the historical K-A-SFI-Data-1994-2022 "
                        "folder")
    p.add_argument("--local-first", action="store_true",
                   help="also re-import local copies of files the listing "
                        "already covers")

    p.add_argument("--recreate", action="store_true",
                   help="drop and recreate the geomag tables first")
    p.add_argument("--no-optimize", action="store_true",
                   help="skip the final OPTIMIZE ... FINAL")

    p.add_argument("--raw-dir", default=RAW_DIR,
                   help=f"raw mirror directory (default: {RAW_DIR})")
    p.add_argument("--host", default=CH_HOST)
    p.add_argument("--port", type=int, default=CH_PORT_TCP)
    p.add_argument("--user", default=CH_USER)
    p.add_argument("--password", default=CH_PASSWORD)
    p.add_argument("--db", default=CH_DB)

    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    os.makedirs(args.raw_dir, exist_ok=True)

    client = None
    if not args.parse_only:
        client = connect(args)
        if client is None:
            return 2
        create_tables(client, args.db, recreate=args.recreate)

    totals = Totals()
    started = time.monotonic()
    covered = set()

    if not args.reimport:
        covered = sync_remote(client, args, totals) or set()

    # Historical files the listing no longer offers (the final 2019-2024
    # annuals) still carry the best values for those years, so they are loaded
    # too, along with anything the sync above could not fetch.
    skip = set() if (args.reimport or args.force or args.local_first) else covered
    import_local(client, args, totals, skip_names=skip)

    if client and not args.dry_run and totals.files and not args.no_optimize:
        for table in (T_DAILY, T_K3H, T_FILES):
            client.execute(f"OPTIMIZE TABLE {args.db}.{table} FINAL")

    elapsed = timedelta(seconds=int(time.monotonic() - started))
    print(f"\n{totals.files} file(s) imported, {totals.skipped} unchanged, "
          f"{totals.failed} failed, {totals.problems} unparsed line(s) "
          f"in {elapsed}")
    print(f"{totals.daily:,} daily rows / {totals.k3h:,} 3-hourly rows written")

    if client and not args.dry_run:
        report(client, args.db)

    return 1 if totals.failed else 0


if __name__ == "__main__":
    sys.exit(main())
