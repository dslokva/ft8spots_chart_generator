# Grafana dashboards for FT8 spot data

Ham-radio propagation dashboards over the ClickHouse `spots_sum_grid_ll_*`
tables **joined to the 1994→ NOAA space-weather archive**, served through the
local Grafana (`http://localhost:3000`, folder **FT8 Propagation**) via the
existing `grafana-clickhouse-datasource`.

Eight boards: four about *what the bands did*, four about *why*.

## Build / rebuild

One entry point, `update.py`, picks the right scripts in the right order:

```
py grafana/update.py            # after importing spot dumps - the usual case
py grafana/update.py wx         # after a KAextractor run - rollups only
py grafana/update.py panels     # after editing build_dashboards.py
py grafana/update.py check      # just verify, change nothing
py grafana/update.py --list     # show what each mode runs
py grafana/update.py --no-check # skip the verification step
```

It stops at the first failure — a broken rollup makes the dashboard build
meaningless, and a broken dashboard build makes the panel check misleading.
Paths resolve from the script's own location, so the working directory does not
matter.

Everything is re-runnable: rollups are dropped and rebuilt, dashboards are
matched by uid and overwritten.

The three scripts underneath, if you want one on its own:

```
py grafana/build_rollups.py                    # all stages, ~21 min
py grafana/build_rollups.py --only derived     # space weather only, ~1 min
py grafana/build_rollups.py --chunk-days 2     # smaller aggregation passes
py grafana/build_rollups.py --check            # row counts
py grafana/build_rollups.py --dump-sql x.sql   # print the SQL, run nothing

py grafana/build_dashboards.py                 # ~5 s

py grafana/check_panels.py                     # 114 queries, ~1 min
py grafana/check_panels.py ft8-conditions -v   # one board, with sample rows
```

**New spot data needs both builders.** The rollups are a snapshot, and the day
columns in the "band × day" grids, the month pickers and the default time range
are baked into the dashboard JSON when it is built — so a new month does not
appear until `build_dashboards.py` runs again. New *space weather* needs only
`wx`: `space_wx_ext` is a table and goes stale, but the three join views on top
of it are live and no dashboard JSON changes.

**The four scanning stages aggregate a window at a time, not the whole range.**
`hourly`, `sun`, `tx` and `dx` each run one `INSERT … SELECT` per `--chunk-days`
window (default 4) instead of one pass over everything. What costs memory in
those stages is the result a pass holds, not the 3.5 G rows it reads: the two
tDigest state columns run about 5 KB per group, and all four key on `d`, so the
group count — and with it the peak — grows with the days in the window. `hourly`
shows it most clearly: 111 k groups and 572 MiB for one day, 446 k and 2.2 GiB
for four, i.e. linear. One pass over a 95-day range therefore wants ~50 GiB and
dies with `MEMORY_LIMIT_EXCEEDED`, and the limit it dies against is not the
27 GiB of `max_server_memory_usage` but whatever `memory_worker_dynamic_hard_limit`
has shrunk that to under load — 12.67 GiB when this was first hit. Peak memory is
now a function of `--chunk-days` alone, so it does not grow as months are added.
Worst window per stage over 95 days at the default 4: `dx` 3.8 GiB (the heaviest
of the four — no digests, but 6 M rows written per window), `hourly` 2.5 GiB,
`sun` 1.0 GiB, `tx` 0.3 GiB. A window denser than that spills to disk rather than
dying, via `CHUNK_SETTINGS`.

Two details worth keeping if this is ever touched. Windows are cut on
`toDate(toDateTime(utc))` — the same expression the stages group `d` by, not raw
UTC midnight, because the server is on `Asia/Qyzylorda` and `d` is a *local*
date; a window cut anywhere else would hand two passes a share of the same key
and leave two partial rows behind. And the windows read the `default.spots` view
rather than the monthly tables directly, because the dumps are cut on UTC
midnight = 05:00 local, so a local day straddles the seam between two monthly
tables and the view's own claim cut is what resolves it. `utc` leads the source
`PRIMARY KEY` and its partition expression, so a date window prunes to whole day
partitions. Aggregating in order (`optimize_aggregation_in_order`) does *not*
help and measures worse — the memory is the result set, which no amount of
streaming avoids. The exact columns come out bit-identical to a single pass;
the two tDigest quantile columns shift a little, but no more than two identical
single-pass runs already shift against each other, parallel weighted tDigest
never having been reproducible.

**A new month needs no edit anywhere.** `build_rollups.py` discovers the
`spots_sum_grid_ll_YYYY_MM` tables from `system.tables`, works out which days
each one owns (consecutive dumps overlap by a few days, because a dump named
`report-YYYY-MM-01` carries the tail of the previous month), and writes the
`default.spots` view with the right cut. `build_dashboards.py` then picks up
the new month for the day columns, the month pickers and the default time
range.

## Data model

### Spot rollups

| object | grain | rows | purpose |
|---|---|---|---|
| `default.spots` (view) | — | — | de-overlapped union of the monthly tables, plus `dist_m` |
| `default.spots_hourly` | (d, hour, band, zone1, zone2) | 11.1 M | the original workhorse; powers the four band/path boards |
| `default.spots_sun` | (d, hour, band, tx_sun, rx_sun, path_lat, xeq) | 1.3 M | **new** — day/night/grey-line and path latitude |
| `default.spots_tx` | (band, d, TX grid) | 8.3 M | bubble map |
| `default.spots_dx` | (band, d, hour, grid pair) > 12000 km | 152 M | long-haul map and longest-path tables |
| `default.spots_day_hour` | (d, hour, band) | 28.5 k | **new** — the small workhorse behind everything below |
| `default.spots_days` | d | 95 | **new** — hours covered per day and the `complete` flag |
| `default.spots_daily` | (d, band) | 1 235 | **new** — one row per band per day, already in km and dB |
| `default.spots_monthly` | (month, band) | 52 | **new** — month comparison, normalised per whole day |
| `default.muf_hourly` | (d, hour) | 2 256 | **new** — where in the spectrum the DX sits |
| `default.muf_zone_hourly` | (d, hour, TX zone) | 113 k | **new** — the same, per ITU zone |

Distance and SNR quantiles are `quantilesTDigestWeighted` state columns (weight
= spot count); query them with `…Merge` / `…MergeIf`, or use the plain
`median_km` / `p90_km` / `median_snr` columns the smaller rollups carry. Times
are **UTC**; the `$tz` textbox variable (integer hours) rotates every hour axis
to local time.

### Space weather

| object | grain | rows | purpose |
|---|---|---|---|
| `default.space_wx_ext` | day, 1994→ | 12 k | **new** — `space_wx_daily` plus 81-day means, previous-day lags, `ap_27`, Bartels rotation, flux/storm classes |
| `default.space_wx_acf` | lag 1-60 d | 60 | **new** — autocorrelation of Ap and F10.7 against lag |
| `default.spots_wx` (view) | (d, band) | 1 235 | **new** — `spots_daily` ⨝ `space_wx_ext` |
| `default.spots_wx_hourly` (view) | (d, hour, band) | 28.5 k | **new** — + the planetary K of the matching 3-hour slot |
| `default.muf_wx` (view) | (d, hour) | 2 256 | **new** — the spectrum index against the conditions of the hour |

The base tables come from `../PythonFiles/Geo-Mag-Data/KAextractor.py`; see
[its README](../PythonFiles/Geo-Mag-Data/README.md) for the schema and the HF
rationale.

Everything that aggregates is a **table**, not a view: ClickHouse inlines
views, so `sum(spots)` over a view whose `spots` is itself `sum(spots)` fails
with `ILLEGAL_AGGREGATION`, and a panel must be free to aggregate what it
reads. Only the three join views stay views — they aggregate nothing, so an
hourly `KAextractor` run reaches them without a rebuild. `space_wx_ext` is a
table and *does* go stale: re-run `--only derived` after a space-weather
import. The "conditions right now" panels read `space_wx_daily` directly and
are always live.

### Two things the rollups now handle that they did not before

**Partial days.** A dump starts partway through its first day, so the first and
last day of an import are incomplete and would read as a dead band in any
day-over-day or month-over-month comparison. `spots_days.complete` marks them
and every per-day figure excludes them. Currently 2026-07-28 (1 h), 2026-07-29
(19 h) and 2026-08-31 (5 h) are partial; 32 days are whole.

**Solar geometry.** `spots_sun` stores the sun's elevation at *both* ends of
every path at the moment it was heard (NOAA's low-precision solar position,
good to ~0.1°, validated against known sunrise/noon/midnight elevations for
London, Sydney and Tokyo), plus the highest latitude the great-circle route
reaches — midpoint included, so a London–Tokyo path is correctly recorded as
crossing 69 °N rather than the 50 °N of its endpoints.

## Dashboards

### `ft8-openings` — Band Openings  *(start here for "what works when")*
Band × local-hour grids for spot volume, median path length and DX spots; band
× day volume; a band plan by hour. Variables: `tz`, `dxcol`.

### `ft8-band` — Band Detail
One band in depth: KPIs, hourly rate, path length over time, distance-band ×
hour, reach by RX ITU zone, longest paths. Variables: `band`, `tz`.

### `ft8-path` — Path / Zone
One ITU-zone pair, both directions (`zone1` = TX, so direction is real):
band × hour spots and SNR, reciprocity by hour, per-band opening windows.

### `ft8-map` — Map & DX
TX-grid bubble map, long-haul (>12000 km) map, distance distribution,
band × day max path length.

### `ft8-spacewx` — Solar Cycle & Space Weather  *(new)*
Stands on the NOAA archive alone, so it is fully populated regardless of how
much spot data is loaded. Live conditions with threshold colouring and a band
outlook driven by the current flux; F10.7 / 81-day mean / sunspots since 1994
with cycles 23, 24 and 25 visible; year-by-year table; **Ap by month of year**
(the equinox peak — Russell-McPherron); storm days per year by G level;
**autocorrelation against lag**, which shows the 27-day solar rotation.

### `ft8-conditions` — Propagation vs Space Weather  *(new)*
The join. Spots per day against F10.7 and Ap; where the DX sits in the
spectrum hour by hour; **band × flux class** and **band × storm class** grids,
per whole day; **band × yesterday's Ap**; per-band correlations; polar-path
share by storm level; a band × hour **reliability** grid (share of days the
band carried real DX in that hour — the empirical equivalent of a VOACAP
reliability figure); flare days against quiet days. Variables: `band`, `tz`.

### `ft8-greyline` — Day / Night / Grey Line  *(new)*
The axis none of the others had. Band × path illumination (day-day, grey line,
day-night, night-night) for share, distance and SNR; grey-line share by band
and hour; band × highest path latitude; cross-equator share by hour.
Variables: `band`, `tz`.

### `ft8-months` — Month over Month  *(new)*
Everything per whole day. Band × month grids for spots, DX, median and P90
path length, SNR and zones heard; an A-vs-B month comparison with percentage
change; band × local-hour profiles for each month and their **difference**;
band × day-of-month inside one month; the space weather each month had.
Variables: `mA`, `mB`, `tz`.

## What the loaded month already shows

These came out of the data, not out of a textbook, and they are quoted on the
boards themselves. One month of spots against 33 years of space weather, so
treat the spot-side numbers as a demonstration that the machinery works rather
than as settled climatology.

- **Flux drives the upper bands and nothing else.** Going from fair (F10.7
  90-110) to high (130-150) flux, DX beyond 6000 km per day rises **22× on
  12 m**, 3.8× on 10 m and 2.3× on 15 m, while 40 m, 30 m and 20 m barely move.
- **Storms hit a day late.** The 90th-percentile frequency of DX traffic tracks
  the *previous* day's Ap at **r = −0.52**, against +0.01 for the same day's —
  the negative storm phase, the F2 layer still depleted the day after.
- **Flux moves the whole spectrum.** DX-weighted mean frequency tracks F10.7 at
  **r = +0.51**.
- **Low bands are night bands, measured.** TX-in-darkness share falls
  monotonically from **65 % on 160 m to 40 % on 6 m**; day-day rises from 19 %
  to 48 %.
- **The grey line is about reach, not volume.** Its share of spots is roughly
  what the geometry gives for free, but its median path length beats *both*
  daylight and darkness on every band, usually about two to one — 40 m runs
  2752 km at the grey line against 1336 day-day and 1372 night-night. Part of
  that gap is geometry rather than physics; the board says so.
- **Polar paths go first.** Polar (>60°) share of DX falls 17.3 % quiet →
  14.9 % unsettled → 13.3 % active.
- **The 27-day rotation is real.** Ap autocorrelation peaks at **r = 0.24 on
  lag 27** against 0.10 at lag 13 — a coronal hole coming back round.

## Notes

- A **global** "highest band open" is meaningless: some sunlit part of the
  planet keeps 10 m open every hour of every day, so any such measure pins at
  28 MHz. `muf_hourly` therefore stores the *distribution* of DX spots over
  frequency (mean / median / P90), which does move. `muf_zone_hourly` has the
  per-zone version, which is what an operator can actually read conditions off
  — zone 15 runs several MHz above zone 8 at the same hour.
- Dashboard time ranges default to **the range the spot data actually covers**,
  computed at build time. The dumps are months old by the time they are
  imported, so the old `now-90d` default rendered every board empty.
- Grafana's built-in `lengthkm` auto-scales past 1000 into megametres, so a
  2752 km median read as "2.75 Mm". The boards use a plain `suffix:km` instead.
- `space_wx_daily`'s newest row is geomagnetic-only — DSD (flux, sunspots,
  flares) trails DGD by a day — so every "today" panel reads the latest
  *non-null* row per group rather than simply the last one.
- `$tz` only handles whole-hour offsets (sorry, Newfoundland / India).
- The real-band list lives in `BANDS` in both builders — keep them in sync.
- No `grafana-image-renderer` is installed. `check_panels.py` substitutes the
  macros and template variables the datasource would and runs all 114 panel
  queries, eight at a time, the way Grafana loads a board; the layouts were
  additionally eyeballed through Playwright. It also prints the panels slower
  than 3 s, which are the ones that make a board feel stuck when it opens.
  Currently six panels on `ft8-band` take 5-10 s because they merge TDigest
  states straight off `spots_hourly`; most of them could read the 10 k-row
  `spots_day_hour`, which already carries `median_km` and `median_snr` as plain
  columns.
