"""
Build the ClickHouse rollups that the FT8 Grafana dashboards read.

Replaces the hand-edited build_rollups.sql: the monthly source tables are
discovered from system.tables and each day is assigned to exactly one of them,
so a new spots_sum_grid_ll_YYYY_MM needs no edit here.

    venv\\Scripts\\python.exe grafana/build_rollups.py        # everything
    py grafana/build_rollups.py --only sun,derived           # some stages
    py grafana/build_rollups.py --chunk-days 2               # smaller passes
    py grafana/build_rollups.py --dump-sql out.sql           # print, run nothing
    py grafana/build_rollups.py --check                      # row counts only

Stages, in order:

  view     default.spots           - de-overlapped union of the monthly tables
  hourly   default.spots_hourly    - (d, hour, band, zone1, zone2)         [scan]
  sun      default.spots_sun       - (d, hour, band, sun state, path lat)  [scan]
  tx       default.spots_tx        - (band, d, TX grid)                    [scan]
  dx       default.spots_dx        - (band, d, hour, grid pair) > 12000 km [scan]
  derived  everything small, read from spots_hourly rather than the source:
           spots_day_hour, spots_days, spots_daily, spots_monthly, muf_hourly,
           muf_zone_hourly, space_wx_ext, space_wx_acf, and the three
           space-weather join VIEWs (spots_wx, spots_wx_hourly, muf_wx).

The four scanning stages dominate the runtime; `derived` finishes in about a
minute because it reads the hourly rollup rather than the source.

Each of those four runs as one aggregation pass per --chunk-days window rather
than a single pass over the whole range, because a single pass no longer fits in
memory. The peak is the result a pass holds, not the rows it reads: the tDigest
state columns cost about 5 KB per group and every one of these rollups keys on
`d`, so the group count grows with the days in the window - 572 MiB for one day
of the hourly stage, 2.2 GiB for four, ~50 GiB for the 95-day range that killed
it. See CHUNK_DAYS for the measured peaks. Windows are whole days, cut on the
same toDate() expression the stages group `d` by, so every key lands in exactly
one pass and the result is row-for-row what one full-range pass produced.

Anything that aggregates is a TABLE, not a view: ClickHouse inlines views, so
`sum(spots)` over a view whose `spots` is itself a `sum(spots)` fails with
ILLEGAL_AGGREGATION, and a dashboard has to be free to aggregate what it reads.
Only the space-weather joins are views - they aggregate nothing, and keeping
them live means an hourly KAextractor run shows up without a rebuild.

`space_wx_ext` is the exception that *is* a table, so re-run `--only derived`
after importing new space-weather days. Panels showing current conditions read
`space_wx_daily` directly and are always live.
"""
import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

CH_URL = "http://localhost:8123/"
CH_USER, CH_PWD = "default", "1q2w3e$R"
DB = "default"

# Real amateur bands, low -> high. Junk/microwave bands are dropped here, and the
# list is mirrored by BANDS in build_dashboards.py - keep the two in sync.
BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "4m", "2m"]
# Representative frequency per band, so "highest band open" can be plotted in MHz.
BAND_MHZ = [1.8, 3.5, 5.3, 7.0, 10.1, 14.0, 18.1, 21.0, 24.9, 28.0, 50.0, 70.0, 144.0]
HF_MAX_MHZ = 28.0          # above this an opening is Es/meteor, not F2

BAND_IN = "(" + ", ".join(f"'{b}'" for b in BANDS) + ")"
BAND_LIST = "[" + ", ".join(f"'{b}'" for b in BANDS) + "]"
MHZ_LIST = "[" + ", ".join(str(m) for m in BAND_MHZ) + "]"

# Sun elevation (deg) above/below which an endpoint counts as lit/dark. The band
# between is the grey line: roughly 40 min either side of sunrise and sunset.
GREY_DEG = 6
# How many >3000 km spots in an hour make a band "open to DX" for the MUF proxy.
MUF_MIN_DX = 50

QUANTILES = "0.5, 0.9"
AGG_Q = f"AggregateFunction(quantilesTDigestWeighted({QUANTILES}), Float64, UInt32)"
AGG_ZONE = "AggregateFunction(uniqExact, Int16)"

# Days of source per aggregation pass for the four scanning stages.
#
# What costs memory in those stages is the result a pass holds, not the rows it
# reads, and every one of them keys on `d` - so the group count, and with it the
# peak, grows with the days in the window. The hourly stage shows it most
# clearly, its two tDigest state columns running ~5 KB per group: 111 k groups
# and 572 MiB for one day, 446 k and 2.2 GiB for four, i.e. linear. One pass
# over the 95-day range therefore wants ~50 GiB and dies with
# MEMORY_LIMIT_EXCEEDED - and the limit it dies against is not the 27 GiB of
# max_server_memory_usage but whatever memory_worker_dynamic_hard_limit has
# shrunk that to under load, 12.67 GiB when this was first hit.
#
# Measured peaks at four days over 95 days, worst window per stage: dx 3.8 GiB
# (the worst of the four - no digests, but 6 M rows written per window), hourly
# 2.5 GiB, sun 1.0 GiB, tx 0.3 GiB. Raise it for fewer, longer passes; lower it
# on a tighter box. Peak is a function of this alone, not of the range, so it
# does not creep back up as months are imported.
CHUNK_DAYS = 4

# If a window still comes out denser than that, spill to disk rather than die.
# Set above the 3.8 GiB dx peak so an ordinary pass stays in memory, and well
# under the shrunk limit so there is headroom to spill in. ClickHouse's own
# max_bytes_ratio_before_external_group_by is no help here: it is a ratio of a
# limit that shrinks as the box gets busy, so the shrinking limit can overtake
# the threshold before it ever triggers. A fixed byte count cannot be overtaken.
CHUNK_SETTINGS = "SETTINGS max_bytes_before_external_group_by = 6000000000"


# ------------------------------------------------------------------ plumbing --
def ch(sql, timeout=1800, summary=False):
    req = urllib.request.Request(CH_URL, data=sql.encode(), method="POST")
    req.add_header("Authorization", "Basic " +
                   base64.b64encode(f"{CH_USER}:{CH_PWD}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode()
            if summary:
                # X-ClickHouse-Summary carries written_rows and the peak the
                # query actually reached - what --chunk-days is tuned against,
                # and free, where asking system.query_log costs a FLUSH LOGS.
                head = r.headers.get("X-ClickHouse-Summary") or "{}"
                return body, json.loads(head)
            return body
    except urllib.error.HTTPError as e:
        # ClickHouse puts the useful part (the exception text) in the body, and
        # urllib hides it behind a bare "400 Bad Request" otherwise.
        sys.exit(f"\nClickHouse {e.code} on:\n{sql.strip()[:600]}\n\n{e.read().decode()[:1200]}")


def tsv(sql):
    return [ln.split("\t") for ln in ch(sql).split("\n") if ln]


def split_statements(sql):
    """Split on `;`, ignoring the ones inside `-- comments` and 'string literals'.

    The column comments explain units with things like "sum(dist_m * cnt);
    / spots -> mean m", so a plain sql.split(";") cuts statements in half.
    """
    out, buf, i, n = [], [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            buf.append(sql[i:j])
            i = j
        elif c == "'":
            j = sql.find("'", i + 1)
            j = n - 1 if j < 0 else j
            buf.append(sql[i:j + 1])
            i = j + 1
        elif c == ";":
            out.append("".join(buf))
            buf = []
            i += 1
        else:
            buf.append(c)
            i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def run_script(sql, label):
    """Send a multi-statement stage one statement at a time, so a failure names
    the statement that failed instead of the whole stage."""
    stmts = split_statements(sql)
    t0 = time.monotonic()
    for i, s in enumerate(stmts, 1):
        head = " ".join(s.split())[:68]
        print(f"    [{i}/{len(stmts)}] {head}", flush=True)
        ch(s)
    print(f"  {label}: {time.monotonic() - t0:.1f}s", flush=True)


def size(n):
    n = int(n)
    return f"{n / 1024 ** 3:.1f} GiB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} MiB"


def run_chunked(ddl, insert, wins, label):
    """Build one scanning rollup: the table once, then a pass per window.

    Each pass reports the rows it wrote and the peak it reached, so a range that
    has outgrown --chunk-days shows up as a climbing peak rather than as a dead
    query an hour in.
    """
    t0 = time.monotonic()
    for s in split_statements(ddl):
        print(f"    {' '.join(s.split())[:68]}", flush=True)
        ch(s)
    rows = 0
    for i, (a, b) in enumerate(wins, 1):
        t1 = time.monotonic()
        _, info = ch(insert(window_where(a, b)), summary=True)
        rows += int(info.get("written_rows", 0))
        print(f"    [{i:>2}/{len(wins)}] {a} .. {b}  "
              f"{int(info.get('written_rows', 0)):>10,} rows  "
              f"{size(info.get('memory_usage', 0)):>8} peak  "
              f"{time.monotonic() - t1:5.1f}s", flush=True)
    print(f"  {label}: {time.monotonic() - t0:.1f}s, {rows:,} rows", flush=True)


# ----------------------------------------------------------- source discovery --
def monthly_tables():
    """The spots_sum_grid_ll_* tables with the UTC range each one actually holds."""
    names = tsv(
        f"SELECT name FROM system.tables WHERE database = '{DB}' "
        f"AND name LIKE 'spots\\_sum\\_grid\\_ll\\_%' AND engine NOT LIKE '%View' "
        f"ORDER BY name FORMAT TSV")
    out = []
    for (name,) in names:
        lo, hi = tsv(f"SELECT min(utc), max(utc) FROM {DB}.{name} FORMAT TSV")[0]
        out.append({"name": name, "lo": int(lo), "hi": int(hi)})
    return out


def claim_ranges(tables):
    """Assign every UTC second to exactly one table.

    A dump named report-YYYY-MM-01 lands in that month's table but carries the
    tail of the previous month with it, so consecutive tables overlap by a few
    days. Walking them in name order and letting the earlier table keep what it
    already covers reproduces the cut that used to be written out by hand.
    """
    cursor = 0
    for t in tables:
        t["from"] = max(cursor, t["lo"])
        t["to"] = t["hi"] + 1                 # utc is second-resolution Int32
        cursor = t["to"]
    return [t for t in tables if t["from"] < t["to"]]


# -------------------------------------------------------------- chunk windows --
def claimed_dates(claims):
    """First and last `d` the rollups will cover, as *ClickHouse* reckons days.

    Worth asking rather than computing: `d` is toDate(toDateTime(utc)) and the
    server is not on UTC (Asia/Qyzylorda here), so the day a given second falls
    in is the server's call. The dumps happen to be cut on UTC midnight, which
    lands at 05:00 local - a local day therefore straddles the seam between two
    monthly tables, which is exactly why the windows below read the `spots` view
    and let its own claim cut sort that out.
    """
    lo, hi = claims[0]["from"], claims[-1]["to"] - 1
    a, b = tsv(f"SELECT toDate(toDateTime({lo})), toDate(toDateTime({hi})) FORMAT TSV")[0]
    return date.fromisoformat(a), date.fromisoformat(b)


def windows(first, last, chunk_days):
    """[start, end) date pairs covering first..last inclusive.

    Whole days, because every chunked rollup groups by `d`: a window cut
    mid-day would give two passes a share of the same key and leave two partial
    rows behind it, which `derived` would then read as two zone pairs where
    there is one. A day is the finest key any of them uses, so whole-day windows
    hand each key to exactly one pass and the result is row-for-row what the
    single full-range pass produced.
    """
    out, a, end = [], first, last + timedelta(days=1)
    while a < end:
        b = min(a + timedelta(days=chunk_days), end)
        out.append((a.isoformat(), b.isoformat()))
        a = b
    return out


def window_where(a, b):
    """The window predicate, written with the same expression the stages group
    `d` by, so the cut and the key cannot drift apart. `utc` leads the source
    PRIMARY KEY and its partition expression, so this prunes to whole day
    partitions - a one-day window reads one day, in ~35 ms of planning."""
    return (f"  AND toDate(toDateTime(utc)) >= toDate('{a}')\n"
            f"  AND toDate(toDateTime(utc)) <  toDate('{b}')")


# -------------------------------------------------------------- sun geometry --
def sun_cte():
    """WITH terms giving the solar elevation at both ends of a spot's path.

    NOAA's low-precision solar position (Spencer's Fourier fit for the
    declination and the equation of time), good to ~0.1 deg - far inside the
    hour this rollup buckets to. Checked against known sunrise, local noon and
    midnight elevations for London, Sydney and Tokyo.

    midlat is the great-circle midpoint latitude: a London-Tokyo path leaves
    both endpoints near 50 N but crosses 69 N, and only the midpoint shows it.
    """
    return f"""
    toDateTime(utc) AS t,
    2 * pi() / 365 * (toDayOfYear(t) - 1 + (toHour(t) + toMinute(t) / 60 - 12) / 24) AS g,
    0.006918 - 0.399912 * cos(g) + 0.070257 * sin(g)
             - 0.006758 * cos(2 * g) + 0.000907 * sin(2 * g)
             - 0.002697 * cos(3 * g) + 0.00148 * sin(3 * g)             AS decl,
    229.18 * (0.000075 + 0.001868 * cos(g) - 0.032077 * sin(g)
                       - 0.014615 * cos(2 * g) - 0.040849 * sin(2 * g)) AS eqt,
    toHour(t) * 60 + toMinute(t) + eqt                                  AS tst0,
    degrees(asin(sin(radians(lat1)) * sin(decl) + cos(radians(lat1)) * cos(decl)
                 * cos(radians((tst0 + 4 * lon1) / 4 - 180))))          AS elev1,
    degrees(asin(sin(radians(lat2)) * sin(decl) + cos(radians(lat2)) * cos(decl)
                 * cos(radians((tst0 + 4 * lon2) / 4 - 180))))          AS elev2,
    radians(lat1) AS f1,
    radians(lat2) AS f2,
    cos(f2) * cos(radians(lon2 - lon1)) AS bx,
    cos(f2) * sin(radians(lon2 - lon1)) AS by,
    degrees(atan2(sin(f1) + sin(f2),
                  sqrt((cos(f1) + bx) * (cos(f1) + bx) + by * by)))     AS midlat"""


# ---------------------------------------------------------------- stage: view --
def sql_view(claims):
    def utc(x):
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(x))

    parts = []
    for t in claims:
        parts.append(
            f"-- {t['name']}: {utc(t['from'])} .. {utc(t['to'])} UTC\n"
            f"SELECT *, greatCircleDistance(lat1, lon1, lat2, lon2) AS dist_m\n"
            f"FROM {DB}.{t['name']}\n"
            f"WHERE utc >= {t['from']} AND utc < {t['to']}")
    return f"CREATE OR REPLACE VIEW {DB}.spots AS\n" + "\nUNION ALL\n".join(parts)


# -------------------------------------------------------------- stage: hourly --
def sql_hourly_ddl():
    return f"""
DROP TABLE IF EXISTS {DB}.spots_hourly;

CREATE TABLE {DB}.spots_hourly
(
    d             Date,
    hour          UInt8,
    band          LowCardinality(String),
    zone1         Int16,                       -- TX ITU zone
    zone2         Int16,                       -- RX ITU zone
    spots         UInt64,
    src_rows      UInt64,
    snr_sum       Int64,
    dist_spot_sum Float64,                     -- sum(dist_m * cnt); / spots -> mean m
    dist_max      Float64,
    dx1k          UInt64,                      -- spots over 1000 km, cumulative
    dx3k          UInt64,
    dx6k          UInt64,
    dx10k         UInt64,
    dx15k         UInt64,
    dist_q        {AGG_Q},
    snr_q         {AGG_Q}
)
ENGINE = MergeTree
ORDER BY (band, zone1, zone2, d, hour)
"""


def sql_hourly_insert(window):
    return f"""
INSERT INTO {DB}.spots_hourly
SELECT toDate(toDateTime(utc))  AS d,
       toHour(toDateTime(utc))  AS hour,
       band, zone1, zone2,
       sum(cnt)                                                    AS spots,
       count()                                                     AS src_rows,
       sum(snr)                                                    AS snr_sum,
       sum(dist_m * cnt)                                           AS dist_spot_sum,
       max(dist_m)                                                 AS dist_max,
       sumIf(cnt, dist_m > 1000000)                                AS dx1k,
       sumIf(cnt, dist_m > 3000000)                                AS dx3k,
       sumIf(cnt, dist_m > 6000000)                                AS dx6k,
       sumIf(cnt, dist_m > 10000000)                               AS dx10k,
       sumIf(cnt, dist_m > 15000000)                               AS dx15k,
       quantilesTDigestWeightedState({QUANTILES})(toFloat64(dist_m), toUInt32(cnt)),
       quantilesTDigestWeightedState({QUANTILES})(snr / cnt, toUInt32(cnt))
FROM {DB}.spots
WHERE band IN {BAND_IN}
{window}
GROUP BY d, hour, band, zone1, zone2
{CHUNK_SETTINGS}
"""


# ----------------------------------------------------------------- stage: sun --
def sql_sun_ddl():
    """Spots keyed by how lit each end of the path is and how far north or south
    the path reaches - the axis none of the original rollups had. It is what
    turns "20 m is busy at 14:00" into "20 m is a day-day band", and the only
    way to see grey-line and trans-polar behaviour."""
    return f"""
DROP TABLE IF EXISTS {DB}.spots_sun;

CREATE TABLE {DB}.spots_sun
(
    d             Date,
    hour          UInt8,
    band          LowCardinality(String),
    tx_sun        Int8,     -- +1 TX in daylight, 0 grey line, -1 TX in darkness
    rx_sun        Int8,
    path_lat      UInt8,    -- 15 deg bucket of the highest |latitude| the path reaches
    xeq           UInt8,    -- 1 = path crosses the equator (TEP / inter-hemisphere)
    spots         UInt64,
    snr_sum       Int64,
    dist_spot_sum Float64,
    dist_max      Float64,
    dx1k          UInt64,
    dx3k          UInt64,
    dx6k          UInt64,
    dx10k         UInt64,
    dx15k         UInt64,
    dist_q        {AGG_Q},
    snr_q         {AGG_Q}
)
ENGINE = MergeTree
ORDER BY (band, tx_sun, rx_sun, d, hour)
"""


def sql_sun_insert(window):
    return f"""
INSERT INTO {DB}.spots_sun
WITH {sun_cte().strip()}
SELECT toDate(t) AS d,
       toHour(t) AS hour,
       band,
       toInt8(if(elev1 > {GREY_DEG}, 1, if(elev1 < -{GREY_DEG}, -1, 0)))   AS tx_sun,
       toInt8(if(elev2 > {GREY_DEG}, 1, if(elev2 < -{GREY_DEG}, -1, 0)))   AS rx_sun,
       toUInt8(least(intDiv(toUInt8(greatest(greatest(abs(lat1), abs(lat2)),
                                             abs(midlat))), 15) * 15, 75)) AS path_lat,
       toUInt8(lat1 * lat2 < 0)                                            AS xeq,
       sum(cnt)                                                            AS spots,
       sum(snr)                                                            AS snr_sum,
       sum(dist_m * cnt)                                                   AS dist_spot_sum,
       max(dist_m)                                                         AS dist_max,
       sumIf(cnt, dist_m > 1000000)                                        AS dx1k,
       sumIf(cnt, dist_m > 3000000)                                        AS dx3k,
       sumIf(cnt, dist_m > 6000000)                                        AS dx6k,
       sumIf(cnt, dist_m > 10000000)                                       AS dx10k,
       sumIf(cnt, dist_m > 15000000)                                       AS dx15k,
       quantilesTDigestWeightedState({QUANTILES})(toFloat64(dist_m), toUInt32(cnt)),
       quantilesTDigestWeightedState({QUANTILES})(snr / cnt, toUInt32(cnt))
FROM {DB}.spots
WHERE band IN {BAND_IN}
{window}
GROUP BY d, hour, band, tx_sun, rx_sun, path_lat, xeq
{CHUNK_SETTINGS}
"""


# ------------------------------------------------------------------ stage: tx --
def sql_tx_ddl():
    return f"""
DROP TABLE IF EXISTS {DB}.spots_tx;

CREATE TABLE {DB}.spots_tx
(
    band          LowCardinality(String),
    d             Date,
    grid1         String,
    lat1          Float64,
    lon1          Float64,
    spots         UInt64,
    dist_spot_sum Float64,
    dist_max      Float64
)
ENGINE = MergeTree
ORDER BY (band, grid1, d)
"""


def sql_tx_insert(window):
    return f"""
INSERT INTO {DB}.spots_tx
SELECT band, toDate(toDateTime(utc)) AS d, grid1, lat1, lon1,
       sum(cnt)          AS spots,
       sum(dist_m * cnt) AS dist_spot_sum,
       max(dist_m)       AS dist_max
FROM {DB}.spots
WHERE band IN {BAND_IN}
{window}
GROUP BY band, d, grid1, lat1, lon1
{CHUNK_SETTINGS}
"""


# ------------------------------------------------------------------ stage: dx --
def sql_dx_ddl():
    return f"""
DROP TABLE IF EXISTS {DB}.spots_dx;

CREATE TABLE {DB}.spots_dx
(
    band    LowCardinality(String),
    d       Date,
    hour    UInt8,
    grid1   String,
    grid2   String,
    lat1    Float64,
    lon1    Float64,
    lat2    Float64,
    lon2    Float64,
    zone1   Int16,
    zone2   Int16,
    dist_km UInt32,
    spots   UInt64,
    snr_sum Int64
)
ENGINE = MergeTree
ORDER BY (band, dist_km, d)
"""


def sql_dx_insert(window):
    return f"""
INSERT INTO {DB}.spots_dx
SELECT band, toDate(toDateTime(utc)) AS d, toHour(toDateTime(utc)) AS hour,
       grid1, grid2, lat1, lon1, lat2, lon2, zone1, zone2,
       toUInt32(round(dist_m / 1000)) AS dist_km,
       sum(cnt)  AS spots,
       sum(snr)  AS snr_sum
FROM {DB}.spots
WHERE band IN {BAND_IN}
  AND dist_m > 12000000
{window}
GROUP BY band, d, hour, grid1, grid2, lat1, lon1, lat2, lon2, zone1, zone2, dist_km
{CHUNK_SETTINGS}
"""


# ------------------------------------------------------------- stage: derived --
def sql_derived():
    """The small rollups, read from spots_hourly rather than from the source.

    Everything that aggregates is a TABLE, not a view: ClickHouse inlines views,
    so `sum(spots)` over a view whose `spots` is itself `sum(spots)` fails with
    ILLEGAL_AGGREGATION, and a dashboard must be free to aggregate whatever it
    reads. Only the space-weather joins stay views - they aggregate nothing, and
    keeping them live means an hourly KAextractor run shows up without a
    rebuild.

    All of it is seconds: the inputs are millions of rows, not billions.
    """
    qm = f"quantilesTDigestWeightedMerge({QUANTILES})"
    return f"""
DROP TABLE IF EXISTS {DB}.spots_day_hour;

CREATE TABLE {DB}.spots_day_hour
(
    d             Date,
    hour          UInt8,
    band          LowCardinality(String),
    spots         UInt64,
    snr_sum       Int64,
    dist_spot_sum Float64,
    dist_max      Float64,
    dx1k          UInt64,
    dx3k          UInt64,
    dx6k          UInt64,
    dx10k         UInt64,
    dx15k         UInt64,
    zone_pairs    UInt32,              -- distinct TX->RX ITU zone pairs carried
    rx_zones      UInt16,              -- distinct RX zones heard: how wide it is open
    tx_zones      UInt16,
    mean_km       Float32,
    median_km     Float32,             -- plain columns as well as the states below,
    p90_km        Float32,             -- so the views on top can be pure joins
    median_snr    Float32,
    rx_zones_st   {AGG_ZONE},          -- state form, so day/month rollups stay exact
    tx_zones_st   {AGG_ZONE},
    dist_q        {AGG_Q},
    snr_q         {AGG_Q}
)
ENGINE = MergeTree
ORDER BY (band, d, hour);

INSERT INTO {DB}.spots_day_hour
SELECT d, hour, band,
       sum(spots),
       sum(snr_sum),
       sum(dist_spot_sum),
       max(dist_max),
       sum(dx1k), sum(dx3k), sum(dx6k), sum(dx10k), sum(dx15k),
       count(),
       uniqExact(zone2),
       uniqExact(zone1),
       round(sum(dist_spot_sum) / sum(spots) / 1000),
       round({qm}(dist_q)[1] / 1000),
       round({qm}(dist_q)[2] / 1000),
       round({qm}(snr_q)[1], 1),
       uniqExactState(zone2),
       uniqExactState(zone1),
       quantilesTDigestWeightedMergeState({QUANTILES})(dist_q),
       quantilesTDigestWeightedMergeState({QUANTILES})(snr_q)
FROM {DB}.spots_hourly
GROUP BY d, hour, band;


-- Which days are whole. A dump starts partway through its first day, so the
-- first and last day of an import are partial and would read as a dead band in
-- any day-over-day or month-over-month comparison. Every rollup below carries
-- `complete` so a panel can exclude them.
DROP TABLE IF EXISTS {DB}.spots_days;

CREATE TABLE {DB}.spots_days
(
    d        Date,
    hours    UInt8,
    complete UInt8,
    spots    UInt64,
    bands    UInt8
)
ENGINE = MergeTree ORDER BY d;

INSERT INTO {DB}.spots_days
SELECT d,
       uniqExact(hour),
       toUInt8(uniqExact(hour) = 24),
       sum(spots),
       uniqExact(band)
FROM {DB}.spots_day_hour
GROUP BY d;


-- (d, band): one row per band per day, already in km and dB.
DROP TABLE IF EXISTS {DB}.spots_daily;

CREATE TABLE {DB}.spots_daily
(
    d            Date,
    band         LowCardinality(String),
    spots        UInt64,
    dx1k         UInt64,
    dx3k         UInt64,
    dx6k         UInt64,
    dx10k        UInt64,
    dx15k        UInt64,
    mean_km      Float32,
    median_km    Float32,
    p90_km       Float32,
    max_km       Float32,
    median_snr   Float32,
    rx_zones     UInt16,          -- distinct RX zones over the whole day
    rx_zones_max UInt16,          -- best single hour
    hours_active UInt8,           -- hours this band had any spot at all
    day_hours    UInt8,           -- hours the import covers for this day
    complete     UInt8,
    dist_q       {AGG_Q},
    snr_q        {AGG_Q}
)
ENGINE = MergeTree ORDER BY (band, d);

INSERT INTO {DB}.spots_daily
SELECT dh.d AS d, dh.band AS band,
       sum(dh.spots),
       sum(dh.dx1k), sum(dh.dx3k), sum(dh.dx6k), sum(dh.dx10k), sum(dh.dx15k),
       round(sum(dh.dist_spot_sum) / sum(dh.spots) / 1000),
       round({qm}(dh.dist_q)[1] / 1000),
       round({qm}(dh.dist_q)[2] / 1000),
       round(max(dh.dist_max) / 1000),
       round({qm}(dh.snr_q)[1], 1),
       uniqExactMerge(dh.rx_zones_st),
       max(dh.rx_zones),
       uniqExact(dh.hour),
       any(dd.hours),
       any(dd.complete),
       quantilesTDigestWeightedMergeState({QUANTILES})(dh.dist_q),
       quantilesTDigestWeightedMergeState({QUANTILES})(dh.snr_q)
FROM {DB}.spots_day_hour AS dh
INNER JOIN {DB}.spots_days AS dd ON dd.d = dh.d
GROUP BY d, band;


-- (month, band), normalised per whole day: months differ in length, and the
-- first and last day of an import are partial, so raw monthly totals are not
-- comparable. Compare *_per_day; use `spots`/`days` only to see data volume.
DROP TABLE IF EXISTS {DB}.spots_monthly;

CREATE TABLE {DB}.spots_monthly
(
    month         Date,
    band          LowCardinality(String),
    spots         UInt64,
    dx3k          UInt64,
    dx6k          UInt64,
    dx10k         UInt64,
    days          UInt16,
    whole_days    UInt16,
    spots_per_day Float64,
    dx3k_per_day  Float64,
    dx6k_per_day  Float64,
    dx10k_per_day Float64,
    median_km     Float32,
    p90_km        Float32,
    max_km        Float32,
    median_snr    Float32,
    rx_zones      UInt16,          -- distinct RX zones over the whole month
    rx_zones_day  Float32          -- mean distinct RX zones on a whole day
)
ENGINE = MergeTree ORDER BY (band, month);

INSERT INTO {DB}.spots_monthly
SELECT toStartOfMonth(d) AS month, band,
       sum(spots),
       sum(dx3k), sum(dx6k), sum(dx10k),
       uniqExact(d),
       uniqExactIf(d, complete),
       round(sumIf(spots, complete) / nullIf(uniqExactIf(d, complete), 0)),
       round(sumIf(dx3k,  complete) / nullIf(uniqExactIf(d, complete), 0)),
       round(sumIf(dx6k,  complete) / nullIf(uniqExactIf(d, complete), 0)),
       round(sumIf(dx10k, complete) / nullIf(uniqExactIf(d, complete), 0)),
       round({qm}(dist_q)[1] / 1000),
       round({qm}(dist_q)[2] / 1000),
       max(max_km),
       round({qm}(snr_q)[1], 1),
       max(rx_zones),
       round(avgIf(rx_zones, complete), 1)
FROM {DB}.spots_daily
GROUP BY month, band;


-- Where in the spectrum the DX traffic actually sits, hour by hour.
--
-- "Highest band open" is useless globally: some sunlit part of the planet keeps
-- 10 m open every hour of every day, so any such measure pins at 28 MHz and
-- tells you nothing. What does move is the *distribution* of DX spots over
-- frequency, so these are >3000 km-spot-weighted quantiles of band frequency.
-- Over this month mean_mhz tracks F10.7 at r = +0.51, and p90_mhz tracks the
-- PREVIOUS day's Ap at r = -0.52 - the delayed negative storm phase.
--
-- HF only (<= {HF_MAX_MHZ:.0f} MHz); 6/4/2 m are counted separately in vhf_mhz
-- because up there a long path is sporadic-E or meteor scatter, not F2.
DROP TABLE IF EXISTS {DB}.muf_hourly;

CREATE TABLE {DB}.muf_hourly
(
    d          Date,
    hour       UInt8,
    mean_mhz   Float32,      -- DX-spot-weighted mean frequency
    median_mhz Float32,
    p90_mhz    Float32,      -- practical top of the usable range
    top_mhz    Float32,      -- highest HF band still carrying >= 1 % of the DX
    vhf_mhz    Float32,      -- highest band above 28 MHz with real DX (Es indicator)
    open_bands UInt8,        -- HF bands carrying >= 1 % of the hour's DX spots
    spots      UInt64,
    dx3k       UInt64,
    rx_zones   UInt16
)
ENGINE = MergeTree ORDER BY (d, hour);

INSERT INTO {DB}.muf_hourly
SELECT d, hour,
       round(sum(dx_hf * mhz) / nullIf(sum(dx_hf), 0), 2),
       quantileExactWeighted(0.5)(mhz, toUInt64(dx_hf)),
       quantileExactWeighted(0.9)(mhz, toUInt64(dx_hf)),
       arrayMax(arrayConcat([toFloat64(0)], groupArrayIf(mhz, share >= 0.01))),
       arrayMax(arrayConcat([toFloat64(0)],
                groupArrayIf(mhz, mhz > {HF_MAX_MHZ} AND dx3k >= {MUF_MIN_DX}))),
       length(groupArrayIf(mhz, share >= 0.01)),
       sum(spots),
       sum(dx3k),
       max(rx_zones)
FROM (
    SELECT d, hour, band, spots, dx3k, rx_zones,
           {MHZ_LIST}[indexOf({BAND_LIST}, band)]                      AS mhz,
           if(mhz <= {HF_MAX_MHZ}, dx3k, 0)                            AS dx_hf,
           dx_hf / nullIf(sum(dx_hf) OVER (PARTITION BY d, hour), 0)   AS share
    FROM {DB}.spots_day_hour
)
GROUP BY d, hour;


-- The same, per TX ITU zone. MUF is a regional quantity - zone 15 runs several
-- MHz above zone 8 at the same hour because of the equatorial anomaly - so this
-- is the version an operator can actually read their own conditions off.
-- Thin cells are dropped: a zone-hour needs {MUF_MIN_DX} DX spots to get a row.
DROP TABLE IF EXISTS {DB}.muf_zone_hourly;

CREATE TABLE {DB}.muf_zone_hourly
(
    d          Date,
    hour       UInt8,
    zone       Int16,        -- TX ITU zone
    mean_mhz   Float32,
    median_mhz Float32,
    p90_mhz    Float32,
    dx3k       UInt64,
    rx_zones   UInt16
)
ENGINE = MergeTree ORDER BY (zone, d, hour);

INSERT INTO {DB}.muf_zone_hourly
SELECT d, hour, zone1,
       round(sum(dx_hf * mhz) / nullIf(sum(dx_hf), 0), 2),
       quantileExactWeighted(0.5)(mhz, toUInt64(dx_hf)),
       quantileExactWeighted(0.9)(mhz, toUInt64(dx_hf)),
       sum(dx_hf),
       uniqExact(zone2)
FROM (
    SELECT d, hour, zone1, zone2, dx3k,
           {MHZ_LIST}[indexOf({BAND_LIST}, band)] AS mhz,
           if(mhz <= {HF_MAX_MHZ}, dx3k, 0)       AS dx_hf
    FROM {DB}.spots_hourly
)
WHERE dx_hf > 0
GROUP BY d, hour, zone1
HAVING sum(dx_hf) >= {MUF_MIN_DX};


-- ---------------------------------------------------------------------------
-- Space weather, 1994 -> today, with the derived columns a propagation panel
-- wants and space_wx_daily does not carry.
--
-- space_wx_daily has no missing days at all across 12 047 of them, so the row
-- offsets below are exact calendar lags and need no date arithmetic.
--
-- This one IS a table, so it goes stale when KAextractor imports new days;
-- re-run `--only derived` after an import. Panels showing *current* conditions
-- should read space_wx_daily directly, which is always live.
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS {DB}.space_wx_ext;

CREATE TABLE {DB}.space_wx_ext
(
    day         Date,
    ap          Nullable(Int32),
    kp_max      Nullable(Float32),
    kp_avg      Nullable(Float32),
    g_scale     UInt8,
    f107        Nullable(Float32),
    ssn         Nullable(UInt16),
    flares_c    Nullable(UInt16),
    flares_mx   Nullable(UInt16),
    xray_bkgd_wm2 Nullable(Float32),
    f107_81     Nullable(Float32),   -- 81-day trailing mean: the index VOACAP and
    ssn_81      Nullable(Float32),   -- the ITU models actually take as input
    f107_delta  Nullable(Float32),   -- today against that mean: is the sun rising?
    f107_prev   Nullable(Float32),
    ap_prev     Nullable(Int32),     -- yesterday's disturbance. The F2 depletion of
    kp_max_prev Nullable(Float32),   -- a storm peaks a day late, so this beats `ap`
    g_scale_prev UInt8,
    ap_27       Nullable(Int32),     -- 27 days back = one solar rotation: recurrent
    ap_27_next  Nullable(Int32),     -- coronal holes come round again on this beat
    rotation    UInt16,              -- Bartels-style rotation number since 1994-01-01
    rot_day     UInt8,               -- day within that 27-day rotation
    flux_class  String,
    geo_class   String
)
ENGINE = MergeTree ORDER BY day;

INSERT INTO {DB}.space_wx_ext
SELECT day, ap, kp_max, kp_avg, g_scale, f107, sunspot_number,
       flares_c, flares_mx, xray_bkgd_wm2,
       round(avg(f107) OVER w81, 1),
       round(avg(sunspot_number) OVER w81, 1),
       round(f107 - avg(f107) OVER w81, 1),
       lagInFrame(f107, 1)   OVER wd,
       lagInFrame(ap, 1)     OVER wd,
       lagInFrame(kp_max, 1) OVER wd,
       lagInFrame(g_scale, 1) OVER wd,
       lagInFrame(ap, 27)    OVER wd,
       leadInFrame(ap, 27)   OVER wd,
       toUInt16(intDiv(dateDiff('day', toDate('1994-01-01'), day), 27)),
       toUInt8(dateDiff('day', toDate('1994-01-01'), day) % 27),
       multiIf(f107 <  90, '1 low (<90)',
               f107 < 110, '2 fair (90-110)',
               f107 < 130, '3 good (110-130)',
               f107 < 150, '4 high (130-150)',
                           '5 very high (150+)'),
       multiIf(kp_max <  3, '1 quiet (Kp<3)',
               kp_max <  4, '2 unsettled (Kp 3-4)',
               kp_max <  5, '3 active (Kp 4-5)',
               kp_max <  6, '4 minor storm (Kp 5-6)',
                            '5 storm (Kp 6+)')
FROM {DB}.space_wx_daily
WINDOW wd  AS (ORDER BY day ASC ROWS BETWEEN 27 PRECEDING AND 27 FOLLOWING),
       w81 AS (ORDER BY day ASC ROWS BETWEEN 80 PRECEDING AND CURRENT ROW);


-- Autocorrelation of Ap and F10.7 against lag, over the whole 1994-> archive.
-- Both show the 27-day solar rotation: Ap recurs at r = 0.24 on lag 27 against
-- 0.10 at lag 13, because a coronal hole comes back round to face us. It is the
-- one genuinely predictive thing in the geomagnetic record, and the reason
-- "there was a disturbance 27 days ago" is worth knowing.
DROP TABLE IF EXISTS {DB}.space_wx_acf;

CREATE TABLE {DB}.space_wx_acf
(
    lag_days UInt8,
    r_ap     Float32,
    r_f107   Float32,
    n        UInt32
)
ENGINE = MergeTree ORDER BY lag_days;

INSERT INTO {DB}.space_wx_acf
SELECT lag_days,
       round(corr(a.ap, b.ap), 3),
       round(corr(a.f107, b.f107), 3),
       count()
FROM (
    SELECT day - lag AS target_day, lag AS lag_days,
           toFloat64(ap) AS ap, toFloat64(f107) AS f107
    FROM (SELECT day, ap, f107, arrayJoin(range(1, 61)) AS lag
          FROM {DB}.space_wx_ext
          WHERE ap IS NOT NULL AND f107 IS NOT NULL)
) AS a
INNER JOIN (
    SELECT day, toFloat64(ap) AS ap, toFloat64(f107) AS f107
    FROM {DB}.space_wx_ext
    WHERE ap IS NOT NULL AND f107 IS NOT NULL
) AS b ON b.day = a.target_day
GROUP BY lag_days;


-- ---------------------------------------------------------------------------
-- Space-weather joins. Views, so an hourly KAextractor run is picked up with no
-- rebuild; pure joins, so a dashboard can still aggregate them.
-- ---------------------------------------------------------------------------

-- The one every "does space weather actually do anything" panel starts from.
-- `*_prev` is yesterday, and for the upper bands it is usually the stronger
-- predictor of the two: an Ap spike empties the F2 layer for the day *after*.
CREATE OR REPLACE VIEW {DB}.spots_wx AS
SELECT s.* EXCEPT (dist_q, snr_q),
       w.* EXCEPT (day, rotation, rot_day, ap_27_next),
       intDiv(toUInt32(w.f107), 20) * 20 AS f107_bucket
FROM {DB}.spots_daily AS s
LEFT JOIN {DB}.space_wx_ext AS w ON w.day = s.d;

-- The same join at (d, hour, band), carrying the planetary K of the matching
-- 3-hour slot so a disturbance lines up with the hour it actually hit.
CREATE OR REPLACE VIEW {DB}.spots_wx_hourly AS
SELECT dh.* EXCEPT (dist_q, snr_q, rx_zones_st, tx_zones_st),
       dd.complete      AS complete,
       w.* EXCEPT (day),
       k.k              AS kp_3h
FROM {DB}.spots_day_hour AS dh
LEFT JOIN (SELECT d AS cday, complete FROM {DB}.spots_days) AS dd ON dd.cday = dh.d
LEFT JOIN (SELECT day, f107, f107_81, ap, ap_prev, kp_max, g_scale, flares_mx,
                  flux_class, geo_class
           FROM {DB}.space_wx_ext) AS w ON w.day = dh.d
LEFT JOIN (SELECT day, slot, k FROM {DB}.geomag_k_3h_latest WHERE station = 'planetary') AS k
       ON k.day = dh.d AND k.slot = intDiv(dh.hour, 3);

-- MUF proxy against the conditions of the hour. The payoff chart of the set.
CREATE OR REPLACE VIEW {DB}.muf_wx AS
SELECT m.*,
       dd.complete AS complete,
       w.* EXCEPT (day),
       k.k         AS kp_3h
FROM {DB}.muf_hourly AS m
LEFT JOIN (SELECT d AS cday, complete FROM {DB}.spots_days) AS dd ON dd.cday = m.d
LEFT JOIN (SELECT day, f107, f107_81, f107_delta, ssn, ap, ap_prev, kp_max,
                  kp_max_prev, g_scale, g_scale_prev, flares_mx,
                  flux_class, geo_class
           FROM {DB}.space_wx_ext) AS w ON w.day = m.d
LEFT JOIN (SELECT day, slot, k FROM {DB}.geomag_k_3h_latest WHERE station = 'planetary') AS k
       ON k.day = m.d AND k.slot = intDiv(m.hour, 3)
"""


# -------------------------------------------------------------------- checks --
# Every rollup, in build order. Counted one at a time so a half-built set still
# reports what it does have instead of failing on the first missing table.
ROLLUPS = ["spots_hourly", "spots_sun", "spots_tx", "spots_dx", "spots_day_hour",
           "spots_days", "spots_daily", "spots_monthly", "muf_hourly",
           "muf_zone_hourly", "spots_wx", "spots_wx_hourly", "muf_wx"]
EXTRA = ["space_wx_ext", "space_wx_acf"]


def report():
    have = {r[0] for r in tsv(f"SELECT name FROM system.tables WHERE database = '{DB}' "
                              f"FORMAT TSV")}
    for name in ROLLUPS + EXTRA:
        if name not in have:
            print(f"  {name:<18} {'(not built)':>20}")
            continue
        # muf_zone_hourly and space_wx_ext carry no spot count; just size those.
        cols = {r[0] for r in tsv(f"SELECT name FROM system.columns WHERE database = '{DB}' "
                                  f"AND table = '{name}' FORMAT TSV")}
        if "spots" in cols:
            rows, spots = tsv(f"SELECT count(), sum(spots) FROM {DB}.{name} FORMAT TSV")[0]
            print(f"  {name:<18} {int(rows):>12,} rows  {int(float(spots or 0)):>18,} spots")
        else:
            rows = tsv(f"SELECT count() FROM {DB}.{name} FORMAT TSV")[0][0]
            print(f"  {name:<18} {int(rows):>12,} rows")

STAGES = ["view", "hourly", "sun", "tx", "dx", "derived"]

# The stages that scan the source, and so run one pass per window instead of one
# pass over everything. Each is (table DDL, INSERT taking a window predicate).
CHUNKED = {"hourly": (sql_hourly_ddl, sql_hourly_insert),
           "sun":    (sql_sun_ddl,    sql_sun_insert),
           "tx":     (sql_tx_ddl,     sql_tx_insert),
           "dx":     (sql_dx_ddl,     sql_dx_insert)}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help=f"comma-separated subset of: {','.join(STAGES)}")
    ap.add_argument("--dump-sql", metavar="FILE",
                    help="write the generated SQL there and exit without running it")
    ap.add_argument("--check", action="store_true", help="print rollup row counts and exit")
    ap.add_argument("--chunk-days", type=int, default=CHUNK_DAYS, metavar="N",
                    help=f"days of source per aggregation pass for the scanning "
                         f"stages (default {CHUNK_DAYS}); lower it if a pass still "
                         f"hits the memory limit, raise it for fewer, longer passes")
    args = ap.parse_args()
    if args.chunk_days < 1:
        sys.exit("--chunk-days must be at least 1")

    if args.check:
        report()
        return

    tables = monthly_tables()
    if not tables:
        sys.exit("no spots_sum_grid_ll_* tables found - nothing to roll up")
    claims = claim_ranges(tables)
    for t in claims:
        span = (t["to"] - t["from"]) / 86400
        print(f"source: {t['name']:<28} {span:5.1f} days claimed")

    want = STAGES if not args.only else [s.strip() for s in args.only.split(",")]
    bad = [s for s in want if s not in STAGES]
    if bad:
        sys.exit(f"unknown stage(s): {', '.join(bad)}")

    builders = {"view": lambda: sql_view(claims), "derived": sql_derived}

    first, last = claimed_dates(claims)
    wins = windows(first, last, args.chunk_days)
    print(f"windows: {first} .. {last}, {len(wins)} x {args.chunk_days} day(s)")

    if args.dump_sql:
        with open(args.dump_sql, "w", encoding="utf-8") as fh:
            for s in want:
                fh.write(f"\n-- ===== stage: {s} {'=' * (60 - len(s))}\n")
                if s in CHUNKED:
                    ddl, insert = CHUNKED[s]
                    fh.write(f"{ddl().strip()};\n")
                    for a, b in wins:
                        fh.write(f"\n-- window {a} .. {b}\n"
                                 f"{insert(window_where(a, b)).strip()};\n")
                else:
                    fh.write(f"{builders[s]().strip()};\n")
        print(f"wrote {args.dump_sql}")
        return

    for s in want:
        print(f"\n== {s} ==", flush=True)
        if s in CHUNKED:
            ddl, insert = CHUNKED[s]
            run_chunked(ddl(), insert, wins, s)
        else:
            run_script(builders[s](), s)

    print("\n== row counts ==")
    report()


if __name__ == "__main__":
    main()
