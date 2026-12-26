# Ionosphere state — NOAA/SWPC Daily Geomagnetic Data (K and A indices)

`PythonFiles/KAextractor.py` mirrors the DGD files from

<https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/annual_reports/daily_solar_indices_summaries/daily_geomagnetic_data/>

into `DGD-raw/` and loads them into ClickHouse for the Grafana dashboards.

```
py PythonFiles/KAextractor.py                 # sync: fetch changed files, import them
py PythonFiles/KAextractor.py --current       # only this year/quarter (cron mode)
py PythonFiles/KAextractor.py --force         # re-download and re-import everything
py PythonFiles/KAextractor.py --reimport      # re-parse the local raw files, no network
py PythonFiles/KAextractor.py --parse-only    # parse and report, touch no database
py PythonFiles/KAextractor.py --recreate      # drop and rebuild the tables first
```

A no-op run writes nothing: the listing's modification time and size decide what
gets downloaded, and a sha256 comparison decides what gets re-parsed. Safe to
re-run as often as you like — hourly from Task Scheduler is reasonable, since
NOAA rewrites the current quarter every three hours.

## Source data

Each line of a DGD file is one UT day and carries, for three sources, a 24-hour
A index plus eight 3-hourly K indices:

| station | meaning |
|---|---|
| `fredericksburg` | middle-latitude station, integer K |
| `college` | high-latitude station (Alaska), integer K |
| `planetary` | estimated planetary Kp/Ap — **in thirds** (`3.33`) since 2022Q4, integer before |

Missing values are `-1` (`*` before 1997) and are stored as `NULL`.

The directory mixes three generations of formatting, all handled by the parser:

```
01 Jan 94      21  3-3-4-4-4-4-3-3   ...   # 1994-1996: DD Mon YY, dash separated, "*" = missing
2017 10 01     10  3 1 3 2 2 2 2 3   ...   # 1997-2022Q3: YYYY MM DD, integer K
2025 04 01      5  1 1 1 1 2 2 2 2   ...  5   1.00  1.33  ...   # 2022Q4+: planetary K in thirds
2026 12 25     -1  2-1-1-1-1-1-1-1   ...   # a day still in progress; note "2-1-1" is 2, -1, -1
```

The `:Issued:` header also drifted (`:Created:` in 1997, `Jan 02 2017` with no
time in 2016), so it is parsed field-by-field rather than by a fixed pattern.

## Which copy of a day wins

The same day appears in several files: the current quarter is rewritten every
three hours with preliminary figures, and the annual roll-up is the corrected
archive. Both tables are `ReplacingMergeTree(version)` ordered by
`(station, day)`, where

```
version = (annual_file ? 1 : 0) << 32 | toUnixTimestamp(issued)
```

so **a newer issue beats an older one, and an annual file beats a quarterly one
regardless of dates**. The rank is needed because several annual files carry a
stale `:Issued:` (2011_DGD.txt claims 05 Jan 2011 yet covers all of 2011).

Query through the `_latest` views, which apply `FINAL` for you. Without `FINAL`
superseded copies of a day are still visible until the next merge.

`DGD-raw/` holds the downloaded files; `K-A-SFI-Data-1994-2022/` is the older
hand-collected set, read as well because it still has the final annual files for
2019-2024 that NOAA has since dropped from the web listing — without them
2023-03-30 and 2023-03-31 would be missing entirely (the 2023 quarterlies skip
them). Coverage is currently **1994-01-01 … today, with no gaps**.

## Tables

| object | grain | rows | purpose |
|---|---|---|---|
| `default.geomag_daily` | (station, day) | ~36 k | daily A index, the day's eight K values as `k0…k7`, plus `k_max`, `k_avg`, `a_from_k`, `g_scale` |
| `default.geomag_k_3h` | (station, 3-hour slot) | ~290 k | long form — one row per 3-hour interval. The time-series table for Grafana |
| `default.geomag_daily_latest` / `geomag_k_3h_latest` | views | — | the above with `FINAL` applied |
| `default.geomag_dgd_files` | (file name) | ~68 | ingest tracking: listing mtime/size, sha256, issue date, row counts, covered range |

Derived columns, all computed at import:

- **`a_from_k`** — the A index rebuilt from the K values via the station `ak`
  scale (planetary uses the `ap` table indexed by thirds of Kp). The source
  leaves station A at `-1` until the UT day closes, so
  `coalesce(a_index, a_from_k)` gives a panel a value for today.
- **`k_max`, `k_avg`** — over the K values actually present, not assuming eight.
- **`g_scale`** — NOAA G storm level 0-5 from `k_max` (G1 at K 5 … G5 at K 9).
- **`amplitude`** (3-hourly table) — `ak`/`ap` for that one interval.

On a day still in progress `a_index` and the K-derived columns disagree — NOAA
publishes a running planetary A estimate while most K slots are still `-1`
(2026-12-25: A = 42, only one K reported). Expected, not a parsing bug.

Sanity checks against known events: 2024-05-11 (Gannon storm) → Ap 273, Kp 9,
G5; 2003-10-29/30 (Halloween storms) → Ap 189/162, G5; 17 G5 days in 33 years.

## Example queries

Kp time series — the main propagation panel:

```sql
SELECT ts AS time, k
FROM geomag_k_3h_latest
WHERE station = 'planetary' AND $__timeFilter(ts)
ORDER BY ts
```

All three stations at once (middle vs high latitude tells you whether a
disturbance is auroral-zone only):

```sql
SELECT ts AS time, station, k
FROM geomag_k_3h_latest
WHERE $__timeFilter(ts)
ORDER BY ts, station
```

Daily Ap with the current day filled in, plus storm level:

```sql
SELECT toDateTime(day) AS time, coalesce(a_index, a_from_k) AS ap, g_scale
FROM geomag_daily_latest
WHERE station = 'planetary' AND $__timeFilter(toDateTime(day))
ORDER BY day
```

Storm days per year:

```sql
SELECT toYear(day) AS y,
       countIf(g_scale >= 1) AS storm_days,
       countIf(g_scale >= 3) AS strong_days
FROM geomag_daily_latest
WHERE station = 'planetary'
GROUP BY y ORDER BY y
```

What this is really for — FT8 activity against geomagnetic conditions:

```sql
SELECT g.g_scale AS g, count() AS days, round(avg(s.spots)) AS avg_spots
FROM (SELECT toDate(toDateTime(utc)) AS day, sum(cnt) AS spots
      FROM spots GROUP BY day) s
INNER JOIN (SELECT day, g_scale FROM geomag_daily_latest
            WHERE station = 'planetary') g
  ON s.day = g.day
GROUP BY g ORDER BY g
```

## Notes

- Times are **UTC**, like the spot tables. `ts` is the *start* of the 3-hour
  interval (slot 0 = 0000-0300 UT).
- SWPC values are preliminary and get adjusted later; the annual roll-up is the
  corrected version, which is why it outranks the quarterlies. Re-running after
  an annual file appears pulls the corrections in automatically.
- `K-A-Data-20xx/` holds a different product (`YYYYMMAK.txt`, multi-station
  USGS tables) that this module does not read.
- No new dependencies — stdlib `urllib` plus the `clickhouse-driver` the project
  already uses.
