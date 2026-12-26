#!/usr/bin/env python3
"""
KAextractor.py - ionosphere / space-weather state updater from NOAA/SWPC.

Mirrors the three daily summaries published under

  https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/annual_reports/
  daily_solar_indices_summaries/

into PythonFiles/Geo-Mag-Data/<PROD>-raw and loads them into ClickHouse for the
Grafana dashboards.

  DGD  daily_geomagnetic_data   A index + eight 3-hourly K indices for the
                                Fredericksburg, College and estimated planetary
                                sources. 1994 -> today, updated every 3 hours.
  DSD  daily_solar_data         10.7 cm radio flux, sunspot number and area,
                                new regions, X-ray background, flare counts.
                                1994 -> today, updated several times a day.
  DPD  daily_particle_data      proton and electron fluence, neutron monitor.
                                1994 -> 2020-03 only: SWPC stopped publishing
                                it when GOES-15 was retired.

Why all three, for an HF operator: K/A say how *disturbed* the field is, F10.7
says how *ionised* the F2 layer is - the first decides whether a path is
degraded, the second decides whether 15/12/10 m open at all. Flare counts and
X-ray background cover short-wave fadeouts on the daylit side, and the >10 MeV
proton fluence marks the polar-cap absorption events that close polar paths.

The directory mixes final annual files with quarterly ones, and the current
quarter (e.g. 2026Q4_DGD.txt) is rewritten every few hours, so the same day
arrives repeatedly with different values. Every target table is a
ReplacingMergeTree versioned by the file's ":Issued:" timestamp, so the most
recently issued figure for a day wins and re-importing a growing file is cheap
and idempotent.

Typical use:

  python KAextractor.py                 # sync: fetch changed files, import them
  python KAextractor.py --current       # only the current year/quarter (cron)
  python KAextractor.py --products dsd  # just one product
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
            "annual_reports/daily_solar_indices_summaries/")

# The module lives inside the data folder, so everything it reads and writes
# hangs off its own location and the working directory does not matter.
GEOMAG_DIR = os.path.dirname(os.path.realpath(__file__))

# Historical files already present on disk. They are parsed alongside the
# downloaded mirror: the folder still holds final annual files (DGD/DSD for
# 2019-2024) that NOAA has since dropped from the web listing.
EXTRA_LOCAL_DIRS = [
    os.path.join(GEOMAG_DIR, "K-A-SFI-Data-1994-2022"),
]

CH_HOST     = "127.0.0.1"
CH_PORT_TCP = 9000
CH_USER     = "default"
CH_PASSWORD = "1q2w3e$R"
CH_DB       = "default"

T_DAILY    = "geomag_daily"
T_K3H      = "geomag_k_3h"
T_SOLAR    = "solar_daily"
T_PARTICLE = "particle_daily"
T_FILES    = "geomag_dgd_files"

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
# Shared line / header parsing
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
HEADER_RE  = re.compile(r'^:(?:Issued|Created):\s*(.+)$', re.IGNORECASE)
HHMM_RE    = re.compile(r'(\d{4})\s*UTC?\b', re.IGNORECASE)
YEAR_IN_RE = re.compile(r'\b(\d{4})\b')
DAY_IN_RE  = re.compile(r'\b(\d{1,2})\b')
MON_IN_RE  = re.compile(r'[A-Za-z]{3}')

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


def _num(token):
    """Numeric token -> float, or None when the value is missing.

    Every one of these products marks a missing value with a negative
    sentinel ("-1", "-999", "-1.0e+00", "-999.99") or "*", and none of them has
    a legitimately negative field except the neutron monitor, which is handled
    separately.
    """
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


def iter_data_lines(text):
    """Yield (lineno, day, rest_of_line) for every data line in a summary file.

    Handles both date spellings; `rest` has the pre-1997 dash separators
    between packed values turned back into spaces.
    """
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
            yield lineno, None, line.rstrip()
            continue
        yield lineno, when, rest


def _report_problems(problems, source_name):
    if problems and source_name:
        for lineno, why, line in problems[:5]:
            print(f"    ! {source_name}:{lineno} {why}: {line[:80]}")
        if len(problems) > 5:
            print(f"    ! {source_name}: {len(problems) - 5} more bad line(s)")


# ---------------------------------------------------------------------------
# DGD - geomagnetic K and A
# ---------------------------------------------------------------------------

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


def parse_dgd(text, source_name=""):
    """Parse a Daily Geomagnetic Data file into three DayRecords per line."""
    issued = parse_issued(text)
    records, problems = [], []

    for lineno, when, rest in iter_data_lines(text):
        if when is None:
            problems.append((lineno, "bad date", rest))
            continue

        tokens = TOKEN_RE.findall(rest)
        if len(tokens) != 27:
            problems.append((lineno, f"{len(tokens)} values, expected 27", rest))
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

    _report_problems(problems, source_name)
    return issued, records, problems


def build_dgd_rows(records, issued, version, source_file):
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
    return [(T_DAILY, DAILY_COLS, daily), (T_K3H, K3H_COLS, k3h)]


# ---------------------------------------------------------------------------
# DSD - solar flux, sunspots, flares
# ---------------------------------------------------------------------------

# X-ray background is published in NOAA flare-class notation ("B7.9"), which is
# not plottable, so it is decoded to W/m^2 alongside the original string.
XRAY_RE    = re.compile(r'^([ABCMX])(\d+(?:\.\d+)?)$', re.IGNORECASE)
_XRAY_BASE = {"a": 1e-8, "b": 1e-7, "c": 1e-6, "m": 1e-5, "x": 1e-4}


def xray_class_to_wm2(token):
    m = XRAY_RE.match(token)
    if not m:
        return None
    return _XRAY_BASE[m.group(1).lower()] * float(m.group(2))


class SolarRecord:
    """One UT day of solar activity indices."""

    __slots__ = ("day", "f107", "ssn", "area", "new_regions", "mean_field",
                 "xray_bkgd", "flares")

    def __init__(self, day, f107, ssn, area, new_regions, mean_field,
                 xray_bkgd, flares):
        self.day = day
        self.f107 = f107
        self.ssn = ssn
        self.area = area
        self.new_regions = new_regions
        self.mean_field = mean_field
        self.xray_bkgd = xray_bkgd          # as published, "" when missing
        self.flares = flares                # dict c/m/x/s/opt1/opt2/opt3

    @property
    def xray_bkgd_wm2(self):
        return xray_class_to_wm2(self.xray_bkgd) if self.xray_bkgd else None

    @property
    def flares_mx(self):
        """M plus X flares - the ones that cause a short-wave fadeout."""
        m, x = self.flares.get("m"), self.flares.get("x")
        if m is None and x is None:
            return None
        return int((m or 0) + (x or 0))


def parse_dsd(text, source_name=""):
    """Parse a Daily Solar Data file.

    Three column sets exist and are told apart by how many values the line
    carries: 1994 has no flare counts at all, 1995-1996 add the x-ray flare
    counts, and 1997 onwards add the optical ones.
    """
    issued = parse_issued(text)
    records, problems = [], []

    for lineno, when, rest in iter_data_lines(text):
        if when is None:
            problems.append((lineno, "bad date", rest))
            continue

        t = rest.split()
        if len(t) == 5:                         # 1994
            f107, ssn, area, mean_field, xray = t
            new_regions, flare_tokens = None, []
        elif len(t) == 9:                       # 1995-1996
            f107, ssn, area, new_regions, mean_field, xray = t[:6]
            flare_tokens = t[6:]
        elif len(t) == 13:                      # 1997 onwards
            f107, ssn, area, new_regions, mean_field, xray = t[:6]
            flare_tokens = t[6:]
        else:
            problems.append((lineno, f"{len(t)} values, expected 5/9/13", rest))
            continue

        try:
            names = ("c", "m", "x", "s", "opt1", "opt2", "opt3")
            flares = {n: (None if (v := _num(tok)) is None else int(v))
                      for n, tok in zip(names, flare_tokens)}
            records.append(SolarRecord(
                day=when,
                f107=_num(f107),
                ssn=None if (v := _num(ssn)) is None else int(v),
                area=None if (v := _num(area)) is None else int(v),
                new_regions=(None if new_regions is None or
                             (v := _num(new_regions)) is None else int(v)),
                # Stanford mean field has been -999 since 2003; kept for the
                # 1994-2002 span, useless after that.
                mean_field=None if (v := _num(mean_field)) is None else int(v),
                xray_bkgd="" if xray == "*" or xray.startswith("-") else xray,
                flares=flares,
            ))
        except ValueError:
            problems.append((lineno, "unparsable value", rest))

    _report_problems(problems, source_name)
    return issued, records, problems


def build_dsd_rows(records, issued, version, source_file):
    rows = [(
        r.day, r.f107, r.ssn, r.area, r.new_regions, r.mean_field,
        r.xray_bkgd, r.xray_bkgd_wm2,
        r.flares.get("c"), r.flares.get("m"), r.flares.get("x"),
        r.flares.get("s"), r.flares.get("opt1"), r.flares.get("opt2"),
        r.flares.get("opt3"), r.flares_mx,
        issued, source_file, version,
    ) for r in records]
    return [(T_SOLAR, SOLAR_COLS, rows)]


# ---------------------------------------------------------------------------
# DPD - proton / electron fluence, neutron monitor
# ---------------------------------------------------------------------------

# Seconds in a UT day: daily fluence / this = the day-averaged flux, which is
# what the NOAA S radiation-storm scale is defined on (>10 MeV, pfu).
SECONDS_PER_DAY = 86400


class ParticleRecord:
    """One UT day of energetic-particle fluence."""

    __slots__ = ("day", "p_gt1", "p_gt10", "p_gt100", "e_gt08", "e_gt2",
                 "neutron")

    def __init__(self, day, p_gt1, p_gt10, p_gt100, e_gt08, e_gt2, neutron):
        self.day = day
        self.p_gt1 = p_gt1
        self.p_gt10 = p_gt10
        self.p_gt100 = p_gt100
        self.e_gt08 = e_gt08
        self.e_gt2 = e_gt2
        self.neutron = neutron

    @property
    def p10_pfu_day_avg(self):
        """Day-averaged >10 MeV proton flux in pfu.

        The S scale (S1 at 10 pfu) is defined on peak flux, so this is a lower
        bound on the day's storm level - but it is the only flux figure the
        daily fluence allows, and quiet days land at the expected 0.1-0.3 pfu.
        """
        if self.p_gt10 is None:
            return None
        return self.p_gt10 / SECONDS_PER_DAY

    # No normalised neutron column on purpose. The field changed meaning
    # mid-archive - early files publish a deviation from background (0.1,
    # -0.3, with a trailing "%"), later ones percent *of* background (99.9,
    # 100.2) - and the changeover around 2003 is inconsistent in the source
    # itself: 1997-98 carry a few ratio-scale values among the deviations and
    # 2003-04 the reverse. Any rule that guesses from the value or the date is
    # wrong on a few hundred days, so `neutron_raw` is published as-is and a
    # query that plots it should pick an era explicitly.


def parse_dpd(text, source_name=""):
    """Parse a Daily Particle Data file.

    A trailing bare "%" appears in the early files and is dropped first; what
    is left is five values before the >0.8 MeV electron channel was added and
    six after.
    """
    issued = parse_issued(text)
    records, problems = [], []

    for lineno, when, rest in iter_data_lines(text):
        if when is None:
            problems.append((lineno, "bad date", rest))
            continue

        t = rest.split()
        if t and t[-1] == "%":
            t = t[:-1]

        if len(t) == 5:
            p1, p10, p100, e2, neutron = t
            e08 = None
        elif len(t) == 6:
            p1, p10, p100, e08, e2, neutron = t
        else:
            problems.append((lineno, f"{len(t)} values, expected 5/6", rest))
            continue

        try:
            # The neutron monitor is the one genuinely signed field in these
            # files (a Forbush decrease reads -0.3), so only "*" and the -999.99
            # sentinel count as missing. NOAA's own README also calls -1.00
            # missing, which is indistinguishable from a real -1% reading; it is
            # kept as a value here rather than silently dropped.
            if neutron == "*" or float(neutron) <= -999:
                neutron_val = None
            else:
                neutron_val = float(neutron)

            records.append(ParticleRecord(
                day=when,
                p_gt1=_num(p1), p_gt10=_num(p10), p_gt100=_num(p100),
                e_gt08=None if e08 is None else _num(e08),
                e_gt2=_num(e2),
                neutron=neutron_val,
            ))
        except ValueError:
            problems.append((lineno, "unparsable value", rest))

    _report_problems(problems, source_name)
    return issued, records, problems


def build_dpd_rows(records, issued, version, source_file):
    rows = [(
        r.day, r.p_gt1, r.p_gt10, r.p_gt100, r.e_gt08, r.e_gt2,
        r.neutron, r.p10_pfu_day_avg,
        issued, source_file, version,
    ) for r in records]
    return [(T_PARTICLE, PARTICLE_COLS, rows)]


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

class Product:
    """One of the three daily summaries: where it lives and how it is read."""

    def __init__(self, code, subdir, parse, build, note=""):
        self.code = code                        # "DGD"
        self.subdir = subdir                    # URL directory
        self.parse = parse
        self.build = build
        self.note = note

    @property
    def key(self):
        return self.code.lower()

    @property
    def base_url(self):
        return BASE_URL + self.subdir + "/"

    @property
    def suffix(self):
        return f"_{self.code}.txt"

    def raw_dir(self, root):
        return os.path.join(root, f"{self.code}-raw")


PRODUCTS = {p.key: p for p in (
    Product("DGD", "daily_geomagnetic_data", parse_dgd, build_dgd_rows,
            "geomagnetic K/A indices"),
    Product("DSD", "daily_solar_data", parse_dsd, build_dsd_rows,
            "solar flux, sunspots, flares"),
    Product("DPD", "daily_particle_data", parse_dpd, build_dpd_rows,
            "particle fluence (ends 2020-03, GOES-15 retired)"),
)}


# ---------------------------------------------------------------------------
# Remote listing / download
# ---------------------------------------------------------------------------

def listing_re(product):
    return re.compile(
        r'<a href="(?P<name>[^"/?]*' + product.code + r'\.txt)">[^<]*</a></td>'
        r'\s*<td[^>]*>\s*(?P<mtime>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*</td>'
        r'\s*<td[^>]*>\s*(?P<size>[^<]*?)\s*</td>',
        re.IGNORECASE)


class RemoteFile:
    __slots__ = ("name", "mtime", "size", "url")

    def __init__(self, name, mtime, size, url):
        self.name = name
        self.mtime = mtime
        self.size = size
        self.url = url


def _urlopen(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)


def fetch_listing(product):
    """Scrape one product's directory index into RemoteFile objects."""
    with _urlopen(product.base_url) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    files = []
    for m in listing_re(product).finditer(html):
        try:
            mtime = datetime.strptime(m.group("mtime"), "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        name = m.group("name")
        files.append(RemoteFile(name, mtime, m.group("size"),
                                product.base_url + name))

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

DDL_SOLAR = """
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    `day`            Date,
    `f107`           Nullable(Float32),
    `sunspot_number` Nullable(UInt16),
    `sunspot_area`   Nullable(UInt32),
    `new_regions`    Nullable(UInt16),
    `mean_field`     Nullable(Int16),
    `xray_bkgd`      LowCardinality(String),
    `xray_bkgd_wm2`  Nullable(Float32),
    `flares_c`       Nullable(UInt16),
    `flares_m`       Nullable(UInt16),
    `flares_x`       Nullable(UInt16),
    `flares_s`       Nullable(UInt16),
    `flares_opt1`    Nullable(UInt16),
    `flares_opt2`    Nullable(UInt16),
    `flares_opt3`    Nullable(UInt16),
    `flares_mx`      Nullable(UInt16),
    `issued`         DateTime,
    `source_file`    LowCardinality(String),
    `version`        UInt64
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYear(day)
ORDER BY day
"""

DDL_PARTICLE = """
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    `day`                  Date,
    `proton_gt1`           Nullable(Float32),
    `proton_gt10`          Nullable(Float32),
    `proton_gt100`         Nullable(Float32),
    `electron_gt08`        Nullable(Float32),
    `electron_gt2`         Nullable(Float32),
    `neutron_raw`          Nullable(Float32),
    `p10_pfu_day_avg`      Nullable(Float32),
    `issued`               DateTime,
    `source_file`          LowCardinality(String),
    `version`              UInt64
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYear(day)
ORDER BY day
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
SOLAR_COLS = ("day, f107, sunspot_number, sunspot_area, new_regions, "
              "mean_field, xray_bkgd, xray_bkgd_wm2, flares_c, flares_m, "
              "flares_x, flares_s, flares_opt1, flares_opt2, flares_opt3, "
              "flares_mx, issued, source_file, version")
PARTICLE_COLS = ("day, proton_gt1, proton_gt10, proton_gt100, electron_gt08, "
                 "electron_gt2, neutron_raw, p10_pfu_day_avg, "
                 "issued, source_file, version")
FILES_COLS = ("file_name, url, remote_mtime, remote_size, local_bytes, sha256, "
              "issued, rows_daily, rows_k3h, day_min, day_max, imported_at")

TABLE_DDL = (
    (T_DAILY, DDL_DAILY),
    (T_K3H, DDL_K3H),
    (T_SOLAR, DDL_SOLAR),
    (T_PARTICLE, DDL_PARTICLE),
    (T_FILES, DDL_FILES),
)

# Views that apply FINAL so no dashboard panel has to remember the keyword.
FINAL_VIEWS = (T_DAILY, T_K3H, T_SOLAR, T_PARTICLE)

# The one-stop daily row for a "what are conditions like" panel: disturbance
# from the planetary K/A, ionisation from F10.7, fadeout risk from the flare
# counts. LEFT JOIN because DGD and DSD do not always reach the same last day.
DDL_SPACE_WX = """
CREATE OR REPLACE VIEW {db}.space_wx_daily AS
SELECT
    g.day                              AS day,
    coalesce(g.a_index, g.a_from_k)    AS ap,
    g.k_max                            AS kp_max,
    g.k_avg                            AS kp_avg,
    g.g_scale                          AS g_scale,
    s.f107                             AS f107,
    s.sunspot_number                   AS sunspot_number,
    s.flares_c                         AS flares_c,
    s.flares_mx                        AS flares_mx,
    s.xray_bkgd_wm2                    AS xray_bkgd_wm2
FROM (SELECT * FROM {db}.{daily} FINAL WHERE station = 'planetary') AS g
LEFT JOIN (SELECT * FROM {db}.{solar} FINAL) AS s USING (day)
"""


def connect(args):
    client = Client(host=args.host, port=args.port, user=args.user,
                    password=args.password, database=args.db)
    version = client.execute("SELECT version()")[0][0]
    print(f"Connected to ClickHouse {version} at {args.host}:{args.port}, "
          f"database {args.db}")
    return client


def create_tables(client, db, recreate=False):
    if recreate:
        for table, _ in TABLE_DDL:
            client.execute(f"DROP VIEW IF EXISTS {db}.{table}_latest")
            client.execute(f"DROP TABLE IF EXISTS {db}.{table}")
        client.execute(f"DROP VIEW IF EXISTS {db}.space_wx_daily")
        print("Dropped " + ", ".join(t for t, _ in TABLE_DDL))

    for table, ddl in TABLE_DDL:
        client.execute(ddl.format(db=db, table=table))
    for table in FINAL_VIEWS:
        client.execute(f"CREATE OR REPLACE VIEW {db}.{table}_latest AS "
                       f"SELECT * FROM {db}.{table} FINAL")
    client.execute(DDL_SPACE_WX.format(db=db, daily=T_DAILY, solar=T_SOLAR))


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

YEAR_RE = re.compile(r'^(\d{4})(?:Q([1-4]))?_(DGD|DSD|DPD)\.txt$', re.IGNORECASE)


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


def local_files(product, args):
    """One product's raw mirror plus the historical folders.

    The mirror wins on a name clash, since it is the copy the tracking table
    describes.
    """
    seen = {}
    directories = (([] if args.no_extra else EXTRA_LOCAL_DIRS)
                   + [product.raw_dir(args.raw_dir)])
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for path in sorted(glob.glob(os.path.join(directory,
                                                  "*" + product.suffix))):
            seen[os.path.basename(path)] = path
    return [seen[name] for name in sorted(seen)]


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
    every few hours - while the annual roll-up is the corrected archive, so it
    has to win for days both cover regardless of issue dates. Packing the rank
    above the timestamp keeps a single UInt64 ordering both ways: newer issue
    wins within a rank, annual wins across ranks.
    """
    _, quarter = file_year_quarter(file_name)
    rank = 0 if quarter else 1
    return (rank << 32) | int(issued.replace(tzinfo=timezone.utc).timestamp())


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

class Totals:
    def __init__(self):
        self.files = 0
        self.skipped = 0
        self.failed = 0
        self.rows = 0
        self.problems = 0


def import_file(client, args, product, name, body, url, remote_mtime,
                remote_size, totals):
    """Parse one summary file and load it. True when rows were produced."""
    text = body.decode("utf-8", errors="replace")
    issued, records, problems = product.parse(text, name)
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
    batches = product.build(records, issued, version, name)
    total_rows = sum(len(rows) for _, _, rows in batches)

    shape = " / ".join(f"{len(rows):,}" for _, _, rows in batches)
    print(f"  {name:<18} {day_min} .. {day_max}  {shape:>16} rows  "
          f"issued {issued:%Y-%m-%d %H:%M}{'' if stamped else ' (assumed)'}")

    totals.files += 1
    totals.rows += total_rows

    if args.parse_only or args.dry_run:
        return True

    for table, columns, rows in batches:
        insert_rows(client, args.db, table, columns, rows)

    insert_rows(client, args.db, T_FILES, FILES_COLS, [(
        name, url, remote_mtime or issued, remote_size, len(body),
        hashlib.sha256(body).hexdigest(), issued,
        len(batches[0][2]), len(batches[1][2]) if len(batches) > 1 else 0,
        day_min, day_max,
        datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
    )])
    return True


def sync_remote(client, args, product, totals):
    """Download the files the listing shows as new or changed, and import them.

    Returns the set of file names that are now accounted for - imported, or
    confirmed already current. A name whose download failed is deliberately
    left out so that import_local() can still fall back to a local copy.
    """
    raw_dir = product.raw_dir(args.raw_dir)
    os.makedirs(raw_dir, exist_ok=True)

    print(f"[{product.code}] {product.base_url}")
    try:
        listing = fetch_listing(product)
    except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as e:
        print(f"  ! cannot read the directory listing: {e}")
        return None

    selected = [rf for rf in listing if matches_filters(rf.name, args)]
    print(f"  {len(listing)} file(s) published"
          + (f", {len(selected)} selected by filters"
             if len(selected) != len(listing) else ""))

    tracked = ({} if (args.parse_only or args.dry_run)
               else load_tracking(client, args.db))
    covered = set()
    skipped = 0

    for rf in selected:
        known = tracked.get(rf.name)
        mirrored = os.path.join(raw_dir, rf.name)
        # The current quarter is rewritten every few hours; a changed
        # mtime/size in the listing is what marks it for a refresh.
        unchanged = (known is not None
                     and known["remote_mtime"] == rf.mtime
                     and known["remote_size"] == rf.size
                     and os.path.exists(mirrored))
        if unchanged and not args.force:
            skipped += 1
            covered.add(rf.name)
            continue

        body = download(rf, raw_dir)
        if body is None:
            totals.failed += 1
            continue

        if (known is not None and not args.force
                and known["sha256"] == hashlib.sha256(body).hexdigest()):
            # The listing moved but the bytes did not - no need to reload rows.
            print(f"  {rf.name:<18} re-stamped, content unchanged")
            restamp_tracking(client, args.db, known, rf, body)
            skipped += 1
            covered.add(rf.name)
            continue

        if import_file(client, args, product, rf.name, body, rf.url, rf.mtime,
                       rf.size, totals):
            covered.add(rf.name)

    if skipped:
        print(f"  {skipped} file(s) already up to date")
    totals.skipped += skipped

    return covered


def import_local(client, args, product, totals, skip_names=()):
    paths = [p for p in local_files(product, args)
             if os.path.basename(p) not in skip_names
             and matches_filters(os.path.basename(p), args)]
    if not paths:
        return
    print(f"[{product.code}] local files: {len(paths)}")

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
        import_file(client, args, product, name, body, path, None,
                    f"{len(body) / 1024:.1f}K", totals)


def report(client, db):
    print("\nClickHouse contents")

    rows = client.execute(
        f"SELECT station, count(), min(day), max(day), "
        f"       countIf(a_index IS NULL), round(avg(a_index), 1) "
        f"FROM {db}.{T_DAILY}_latest GROUP BY station ORDER BY station")
    if rows:
        print(f"  {T_DAILY}")
        print(f"    {'station':<16}{'days':>8}{'from':>13}{'to':>13}"
              f"{'A missing':>11}{'avg A':>8}")
        for station, n, dmin, dmax, missing, avg_a in rows:
            print(f"    {station:<16}{n:>8,}{str(dmin):>13}{str(dmax):>13}"
                  f"{missing:>11,}{avg_a if avg_a is not None else 0:>8}")
        total_k = client.execute(f"SELECT count() FROM {db}.{T_K3H}_latest")[0][0]
        print(f"    {T_K3H}: {total_k:,} rows")

    solar = client.execute(
        f"SELECT count(), min(day), max(day), round(min(f107)), "
        f"       round(max(f107)), round(avg(f107), 1), sum(flares_mx) "
        f"FROM {db}.{T_SOLAR}_latest")
    if solar and solar[0][0]:
        n, dmin, dmax, fmin, fmax, favg, mx = solar[0]
        print(f"  {T_SOLAR}: {n:,} days  {dmin} .. {dmax}  "
              f"F10.7 {fmin:.0f}..{fmax:.0f} (avg {favg})  M+X flares {mx:,}")

    part = client.execute(
        f"SELECT count(), min(day), max(day), "
        f"       countIf(proton_gt10 IS NOT NULL), round(max(p10_pfu_day_avg)) "
        f"FROM {db}.{T_PARTICLE}_latest")
    if part and part[0][0]:
        n, dmin, dmax, have, peak = part[0]
        peak_txt = f"  peak day-avg {peak:.0f} pfu" if peak else ""
        print(f"  {T_PARTICLE}: {n:,} days  {dmin} .. {dmax}  "
              f">10 MeV present on {have:,}{peak_txt}")

    latest = client.execute(
        f"SELECT day, ap, f107, sunspot_number, kp_max, g_scale, flares_mx "
        f"FROM {db}.space_wx_daily ORDER BY day DESC LIMIT 5")
    if latest:
        print("  space_wx_daily - last days "
              "(day, Ap, F10.7, SSN, max Kp, G, M+X):")
        for row in latest:
            print("   ", "  ".join("-" if v is None else str(v) for v in row))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Mirror the NOAA/SWPC daily solar-indices summaries "
                    "(geomagnetic, solar and particle data) into ClickHouse.")

    p.add_argument("--products", default="dgd,dsd,dpd",
                   help="comma separated subset of dgd,dsd,dpd "
                        "(default: all three)")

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
                   help="drop and recreate the tables first")
    p.add_argument("--no-optimize", action="store_true",
                   help="skip the final OPTIMIZE ... FINAL")

    p.add_argument("--raw-dir", default=GEOMAG_DIR,
                   help=f"parent of the <PROD>-raw mirrors "
                        f"(default: {GEOMAG_DIR})")
    p.add_argument("--host", default=CH_HOST)
    p.add_argument("--port", type=int, default=CH_PORT_TCP)
    p.add_argument("--user", default=CH_USER)
    p.add_argument("--password", default=CH_PASSWORD)
    p.add_argument("--db", default=CH_DB)

    args = p.parse_args(argv)

    keys = [k.strip().lower() for k in args.products.split(",") if k.strip()]
    unknown = [k for k in keys if k not in PRODUCTS]
    if unknown:
        p.error(f"unknown product(s): {', '.join(unknown)}. "
                f"Choose from {', '.join(PRODUCTS)}")
    args.selected = [PRODUCTS[k] for k in keys]
    return args


def main(argv=None):
    args = parse_args(argv)
    os.makedirs(args.raw_dir, exist_ok=True)

    client = None
    if not args.parse_only:
        client = connect(args)
        create_tables(client, args.db, recreate=args.recreate)

    totals = Totals()
    started = time.monotonic()

    for product in args.selected:
        covered = set()
        if not args.reimport:
            covered = sync_remote(client, args, product, totals) or set()

        # Historical files the listing no longer offers (the final 2019-2024
        # annuals) still carry the best values for those years, so they are
        # loaded too, along with anything the sync above could not fetch.
        skip = (set() if (args.reimport or args.force or args.local_first)
                else covered)
        import_local(client, args, product, totals, skip_names=skip)

    if client and not args.dry_run and totals.files and not args.no_optimize:
        for table, _ in TABLE_DDL:
            client.execute(f"OPTIMIZE TABLE {args.db}.{table} FINAL")

    elapsed = timedelta(seconds=int(time.monotonic() - started))
    print(f"\n{totals.files} file(s) imported, {totals.skipped} unchanged, "
          f"{totals.failed} failed, {totals.problems} unparsed line(s) "
          f"in {elapsed}")
    print(f"{totals.rows:,} rows written")

    if client and not args.dry_run:
        report(client, args.db)

    return 1 if totals.failed else 0


if __name__ == "__main__":
    sys.exit(main())
