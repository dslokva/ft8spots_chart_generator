# Space weather — NOAA/SWPC daily solar indices summaries

`KAextractor.py` mirrors the three daily summaries from

<https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/annual_reports/daily_solar_indices_summaries/>

into `DGD-raw/`, `DSD-raw/`, `DPD-raw/` and loads them into ClickHouse for the
Grafana dashboards.

Run it with the project venv — `clickhouse-driver` is not installed in the
system Python, so a bare `py` fails with `ModuleNotFoundError`:

```
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py                # sync all three, fetch only what changed
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py --current      # only this year/quarter (cron mode)
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py --products dsd # one product
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py --force        # re-download and re-import everything
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py --reimport     # re-parse the local raw files, no network
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py --parse-only   # parse and report, touch no database
venv\Scripts\python.exe PythonFiles\Geo-Mag-Data\KAextractor.py --recreate     # drop and rebuild the tables first
```

Paths inside the module are resolved from its own location, so the working
directory does not matter.

A no-op run writes nothing and takes ~3 s: the listing's modification time and
size decide what gets downloaded, and a sha256 comparison decides what gets
re-parsed. Safe to re-run as often as you like — hourly from Task Scheduler is
reasonable, since NOAA rewrites the current quarter every few hours.

## What is loaded, and why it matters below 28 MHz

| product | what it carries | coverage | HF relevance |
|---|---|---|---|
| **DGD** geomagnetic | A index + eight 3-hourly K, three sources | 1994-01-01 → today | how *disturbed* the field is — absorption, aurora, path degradation |
| **DSD** solar | F10.7, sunspot number/area, X-ray background, flare counts | 1994-01-01 → today | how *ionised* F2 is — whether 15/12/10 m open at all |
| **DPD** particle | proton/electron fluence, neutron monitor | 1994-01-01 → **2020-03-09 only** | polar-cap absorption; historical analysis only |

The two tables answer different questions and you need both. Kp alone cannot
tell a dead band from a disturbed one: an Ap of 5 on a day with F10.7 = 70 means
10 m is quiet *and* closed, while the same Ap at F10.7 = 180 means 10 m is quiet
*and* wide open. Specifically:

- **F10.7 (`f107`)** — the single most useful number for 28 MHz. It is a proxy
  for the EUV that ionises the F2 layer, so it sets foF2 and therefore MUF.
  Roughly: below ~90 the upper bands are dead most days, 110-150 opens 15/12 m,
  above ~150 10 m runs regularly. Published in sfu, not corrected for the
  Sun-Earth distance.
- **Sunspot number / area** — the same physics in the traditional units; useful
  because propagation prediction tools (VOACAP, etc.) take SSN as input.
- **Flare counts (`flares_c`, `flares_m`, `flares_x`, `flares_mx`)** — M and X
  flares drive the D-layer hard enough to black out the lower HF bands on the
  daylit side for minutes to hours (short-wave fadeout / Dellinger effect).
  `flares_mx` is the "was there a fadeout risk today" column.
- **X-ray background (`xray_bkgd_wm2`)** — the baseline D-layer absorption level;
  a high background means a permanently raised daytime noise/absorption floor on
  80/40 m even with no flare.
- **A / K indices** — a rising Ap means the F2 layer is depleted at mid and high
  latitudes (negative storm phase), the auroral oval expands, and paths crossing
  it lose out. `g_scale` ≥ 1 is where HF starts to suffer; polar paths go first.
- **>10 MeV proton fluence (`p10_pfu_day_avg`)** — solar protons reach the polar
  D-layer and cause polar-cap absorption, which closes trans-polar paths for
  days at a time. The only one of these with no current data.

Deliberately **not** emphasised: the Stanford mean field (`mean_field`) has been
`-999` since 2003 and says nothing about HF; `electron_gt2`/`electron_gt08`
matter for satellite charging, not propagation; the neutron monitor is only an
indirect CME indicator. They are stored because they come free in the same line.

### The DPD gap

SWPC stopped publishing Daily Particle Data after `2020Q1_DPD.txt`, which itself
ends on 2020-03-09 with all channels already at `-1.0e+00` — GOES-15 was retired.
So `particle_daily` is a **1994-2019 archive**, with no overlap with the FT8 spot
tables (2026+). It is loaded for historical work — "what did the Halloween 2003
or September 2017 proton events do" — not for current conditions. Any panel
built on it needs a fixed time range, or it will render empty.

## Source formats

All three products share the date spellings and the `:Issued:` header handling,
and each has its own column generations. Everything below is handled by the
parser; `--parse-only` reports any line it cannot read (currently zero across
167 files).

```
01 Jan 94      21  3-3-4-4-4-4-3-3   ...   # DGD 1994-1996: DD Mon YY, dashes, "*" = missing
2017 10 01     10  3 1 3 2 2 2 2 3   ...   # DGD 1997-2022Q3: integer K
2025 04 01      5  1 1 1 1 2 2 2 2  ... 5   1.00  1.33 ...   # DGD 2022Q4+: planetary K in thirds
2026 12 25     -1  2-1-1-1-1-1-1-1   ...   # day in progress; "2-1-1" is 2, -1, -1

01 Jan 94  148  130  1750     17  B7.9                       # DSD 1994: no flare columns
01 Jan 95   75    0     0  0   *  A1.6  0 0 0                # DSD 1995-96: + x-ray flares
1997 01 01  72    0     0  0   *  A0.5  0 0 0 -1 -1 -1 -1    # DSD 1997+: + optical flares

01 Jan 94    3.0e+05  1.1e+04  2.2e+03         3.8e+06    *      # DPD: no >0.8 MeV channel
2018 01 01   5.6e+05  1.6e+04  3.4e+03  5.0e+08  1.6e+06  -999.99  # DPD: + >0.8 MeV
```

Notes on individual fields:

- DSD line shape is identified by value count (5 / 9 / 13), DPD by count after
  dropping a trailing bare `%` (5 / 6).
- X-ray background is published in flare-class notation (`B7.9`); it is kept
  verbatim in `xray_bkgd` and decoded to W/m² in `xray_bkgd_wm2`
  (A = 1e-8 … X = 1e-4).
- `neutron_raw` is published **as-is on purpose**. The field changed meaning
  mid-archive — early files give a deviation from background (`0.1`, `-0.3`,
  with a trailing `%`), later ones percent *of* background (`99.9`, `100.2`) —
  and the changeover around 2003 is inconsistent in the source itself
  (1997-98 carry a few ratio-scale values among the deviations, 2003-04 the
  reverse). No rule guessing from value or date is right on a few hundred days,
  so no normalised column is provided; pick an era explicitly if you plot it.
- Missing values: `-1`, `-999`, `-1.0e+00`, `-999.99`, `*` → `NULL`. The
  neutron monitor is the only genuinely signed field, so only `*` and `≤ -999`
  count as missing there.
- The `:Issued:` header drifted too (`:Created:` in 1997, `Jan 02 2017` with no
  time in 2016), so it is parsed field-by-field rather than by a fixed pattern.

## Which copy of a day wins

The same day appears in several files: the current quarter is rewritten every
few hours with preliminary figures, and the annual roll-up is the corrected
archive. Every table is a `ReplacingMergeTree(version)` where

```
version = (annual_file ? 1 : 0) << 32 | toUnixTimestamp(issued)
```

so **a newer issue beats an older one, and an annual file beats a quarterly one
regardless of dates**. The rank is needed because several annual files carry a
stale `:Issued:` (2011_DGD.txt claims 05 Jan 2011 yet covers all of 2011).

Query through the `_latest` views, which apply `FINAL` for you. Without `FINAL`
superseded copies of a day are still visible until the next merge.

`<PROD>-raw/` holds the downloaded files; `K-A-SFI-Data-1994-2022/` is the older
hand-collected set, read as well because it still has the final annual files for
2019-2024 that NOAA has since dropped from the listing — without them
2023-03-30/31 would be missing from DGD entirely (the 2023 quarterlies skip
them). Known remaining source gaps: **2014-03-31 and 2015-06-30 are absent from
every DPD file NOAA publishes.** DGD and DSD have no gaps at all.

## Tables

| object | grain | rows | purpose |
|---|---|---|---|
| `default.geomag_daily` | (station, day) | ~36 k | daily A, the eight K as `k0…k7`, `k_max`, `k_avg`, `a_from_k`, `g_scale` |
| `default.geomag_k_3h` | (station, 3-hour slot) | ~289 k | long form, one row per 3-hour interval — the time-series table |
| `default.solar_daily` | day | ~12 k | `f107`, `sunspot_number`, `sunspot_area`, `new_regions`, `xray_bkgd(_wm2)`, flare counts, `flares_mx` |
| `default.particle_daily` | day | ~9.6 k | proton/electron fluence, `neutron_raw`, `p10_pfu_day_avg` (1994-2020 only) |
| `default.*_latest` | views | — | the four tables above with `FINAL` applied |
| `default.space_wx_daily` | day | ~12 k | **start here** — planetary Ap/Kp/G joined to F10.7, SSN and flare counts |
| `default.geomag_dgd_files` | file name | 173 | ingest tracking: listing mtime/size, sha256, issue date, row counts, covered range |

Derived columns, all computed at import:

- **`a_from_k`** — the A index rebuilt from the K values via the station `ak`
  scale (planetary uses the `ap` table indexed by thirds of Kp). The source
  leaves station A at `-1` until the UT day closes, so
  `coalesce(a_index, a_from_k)` gives a panel a value for today.
- **`k_max`, `k_avg`** — over the K values actually present, not assuming eight.
- **`g_scale`** — NOAA G storm level 0-5 from `k_max` (G1 at K 5 … G5 at K 9).
- **`amplitude`** (3-hourly table) — `ak`/`ap` for that one interval.
- **`flares_mx`** — M + X flare count, the short-wave-fadeout risk flag.
- **`xray_bkgd_wm2`** — the flare-class string decoded to W/m².
- **`p10_pfu_day_avg`** — daily >10 MeV fluence ÷ 86400, i.e. the day-averaged
  proton flux in pfu, comparable to the S-scale thresholds (S1 = 10 pfu). It is
  a day *average*, so it under-reads the peak the S scale is defined on; quiet
  days land at the expected 0.1-0.3 pfu.

On a day still in progress `a_index` and the K-derived columns disagree — NOAA
publishes a running planetary A estimate while most K slots are still `-1`
(2026-12-25: A = 42, only one K reported). Expected, not a parsing bug. DSD also
usually trails DGD by a day, which is why `space_wx_daily` uses a `LEFT JOIN`.

### Sanity checks against known events

| check | result |
|---|---|
| Solar cycle shape (avg F10.7/yr) | max 2001 (182) and 2024 (191), min 2008-09 (69) and 2018-19 (70) — correct for cycles 23/24/25 |
| 2024-05-10/11 Gannon storm | Ap 118/273, Kp 9, G5 |
| 2003-10-29/30 Halloween storms | Ap 189/162, G5 |
| Largest SEP events | 2000-07-15 (Bastille Day), 2003-10-29, 2000-11-09, 2001-11-06 — the real historical top 4 |
| 2024-05-08 (AR3664) | 4 X-flares, 11 M-flares |
| G5 days in 33 years | 17 |

## Example queries

Current conditions, one row:

```sql
SELECT day, ap, kp_max, g_scale, f107, sunspot_number, flares_c, flares_mx
FROM space_wx_daily ORDER BY day DESC LIMIT 1
```

The two drivers on one graph — flux against disturbance:

```sql
SELECT toDateTime(day) AS time, f107, ap
FROM space_wx_daily
WHERE $__timeFilter(toDateTime(day))
ORDER BY day
```

Kp time series at 3-hour resolution:

```sql
SELECT ts AS time, k
FROM geomag_k_3h_latest
WHERE station = 'planetary' AND $__timeFilter(ts)
ORDER BY ts
```

All three sources at once — middle vs high latitude tells you whether a
disturbance is auroral-zone only, which matters for polar paths:

```sql
SELECT ts AS time, station, k
FROM geomag_k_3h_latest
WHERE $__timeFilter(ts)
ORDER BY ts, station
```

Short-wave-fadeout days (M/X flares) with the flux at the time:

```sql
SELECT toDateTime(day) AS time, flares_mx, flares_x, f107
FROM space_wx_daily
WHERE flares_mx > 0 AND $__timeFilter(toDateTime(day))
ORDER BY day
```

Polar-cap absorption events — trans-polar paths closed:

```sql
SELECT toDateTime(day) AS time, round(p10_pfu_day_avg, 1) AS pfu_day_avg
FROM particle_daily_latest
WHERE p10_pfu_day_avg >= 10          -- S1 threshold, day-averaged
ORDER BY day
```

What this is really for — does 10 m actually open as the flux rises:

```sql
SELECT intDiv(toUInt32(w.f107), 20) * 20 AS flux_bucket,
       count()                          AS days,
       round(avg(s.spots))              AS avg_spots_10m
FROM (SELECT toDate(toDateTime(utc)) AS day, sum(cnt) AS spots
      FROM spots WHERE band = '10m' GROUP BY day) s
INNER JOIN space_wx_daily w ON w.day = s.day
WHERE w.f107 IS NOT NULL
GROUP BY flux_bucket ORDER BY flux_bucket
```

…and the same split by storm level instead, to separate "quiet and open" from
"active and degraded":

```sql
SELECT w.g_scale AS g, count() AS days, round(avg(s.spots)) AS avg_spots
FROM (SELECT toDate(toDateTime(utc)) AS day, sum(cnt) AS spots
      FROM spots GROUP BY day) s
INNER JOIN space_wx_daily w ON w.day = s.day
GROUP BY g ORDER BY g
```

## Notes

- Times are **UTC**, like the spot tables. `ts` is the *start* of the 3-hour
  interval (slot 0 = 0000-0300 UT).
- SWPC values are preliminary and get adjusted later; the annual roll-up is the
  corrected version, which is why it outranks the quarterlies. Re-running after
  an annual file appears pulls the corrections in automatically.
- `K-A-Data-20xx/` holds a different product (`YYYYMMAK.txt`, multi-station USGS
  tables) that this module does not read.
- No new dependencies — stdlib `urllib` plus the `clickhouse-driver` the project
  already uses.
- The module is still named `KAextractor.py` from when it only did K and A. Say
  the word and it gets renamed.
