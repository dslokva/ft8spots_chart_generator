# Grafana dashboards for FT8 spot data

Ham-radio propagation dashboards on top of the ClickHouse `spots_sum_grid_ll_*`
tables, served through the local Grafana (`http://localhost:3000`, folder
**FT8 Propagation**) via the existing `grafana-clickhouse-datasource`.

## Build / rebuild

```
# 1. (re)build the rollup tables — run after importing new monthly data
#    send build_rollups.sql to ClickHouse statement-by-statement, e.g. via the
#    Grafana Explore view, clickhouse-client, or curl:
#      while IFS= read -r -d ';' stmt; do curl -s "$CH" --data-binary "$stmt;"; done < build_rollups.sql
#    (takes a few minutes; each INSERT scans the full source once)

# 2. (re)build the dashboards
py grafana/build_dashboards.py
```

`build_dashboards.py` talks to both Grafana and ClickHouse (the latter only to
read the list of days for the "band × day" grids). Dashboards are matched by uid
and overwritten, so it is safe to re-run.

## Data model

`build_rollups.sql` creates:

| object | grain | rows | purpose |
|---|---|---|---|
| `default.spots` (view) | — | — | `spots_sum_grid_ll_2026_07` (cut at 2026-07-29 05:00 UTC) `UNION ALL` `…_2026_08`, plus a computed `dist_m`. Add future months here. |
| `default.spots_hourly` | (day, UTC hour, band, zone1, zone2) | ~5 M | volume, SNR & distance quantile states, DX counters. Powers 3 of 4 dashboards. |
| `default.spots_tx` | (band, day, TX grid) | ~3.5 M | bubble map. |
| `default.spots_dx` | (band, day, hour, grid pair) where path > 12000 km | ~65 M | long-haul map + longest-path tables. |

Distance quantiles use `quantilesTDigestWeighted` state columns (weight = spot
count); query them with `…Merge` / `…MergeIf`. Times are stored in **UTC**; the
`$tz` textbox variable (integer hours) rotates every hour axis to local time.

Space-weather conditions live alongside, loaded by
`../PythonFiles/Geo-Mag-Data/KAextractor.py` from NOAA/SWPC: `space_wx_daily` (start here —
planetary Ap/Kp/G joined to F10.7, sunspots and flare counts, 1994 → today),
plus `geomag_k_3h_latest` (3-hourly K), `geomag_daily_latest`, `solar_daily_latest`
and `particle_daily_latest` (1994-2020 only). See
[`PythonFiles/Geo-Mag-Data/README.md`](../PythonFiles/Geo-Mag-Data/README.md)
for the schema, the HF rationale and example queries. No dashboard uses them yet.

## Dashboards

### `ft8-openings` — Band Openings  *(start here)*
The "what works when" board. Variables: `tz`, `dxcol` (DX distance threshold).
- **Band × local-hour — spot volume** — daily activity window of every band.
- **Band × local-hour — median path length (km)** — when each band goes long-haul
  vs. stays local/NVIS.
- **Band × local-hour — DX spots (`$dxcol`)** — "is the band open to DX now".
- **Band × day — spot volume** — Sporadic-E / big-opening days jump out on the
  high bands.
- **Band plan by local hour** — top 4 bands by DX spots for each hour.
- Hourly spots by band (stacked).

### `ft8-band` — Band Detail
One band in depth. Variables: `band`, `tz`.
KPIs (spots, median/P90/max path, median SNR, peak hour) · hourly spot rate ·
median/P90/max **path length over time** (day–night reach cycle) ·
**distance-band × hour** grid · spots / median-km / median-SNR by local hour ·
**reach by RX ITU zone** · **longest paths (>12000 km)**.

### `ft8-path` — Path / Zone
One ITU-zone pair, both directions. Variables: `zoneA`, `zoneB`, `band`, `tz`.
`zone1` = TX, `zone2` = RX, so direction is real.
- **Band × local-hour — spots** and **— median SNR** for the path.
- Hourly spots by band · **direction reciprocity by hour** (A→B vs B→A) ·
  median SNR / median km by band · per-band opening-window summary.

### `ft8-map` — Map & DX
Variables: `band`, `minspots`, `tz`.
TX-grid bubble map · long-haul (>12000 km) map coloured by distance ·
distance distribution by band (stacked) · longest paths · **band × day — max
path length** (exceptional-opening finder).

## Notes

- The rollups are a **snapshot**. Re-run `build_rollups.sql` after new imports.
  They could later be replaced with incremental `MATERIALIZED VIEW`s that populate
  as `spots_sum_grid_ll_*` is loaded.
- `$tz` only handles whole-hour offsets (sorry, Newfoundland / India).
- Junk bands (`2.4Ghz`, `invalid`, `vlf`, …) are dropped in `build_rollups.sql`;
  the real-band list lives there and in `BANDS` in `build_dashboards.py` — keep
  them in sync.
- No `grafana-image-renderer` is installed, so panels were validated by running
  every query against ClickHouse, not by screenshot. Eyeball the geomap and
  colour-grid tables after first load.
