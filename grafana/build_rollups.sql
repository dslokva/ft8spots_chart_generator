-- ===========================================================================
-- Rollup tables that power the FT8 Grafana dashboards.
--
-- Source: default.spots  (a VIEW unioning the monthly spots_sum_grid_ll_* tables
-- with a clean cut so the 07-29/07-30 overlap is not double counted).
--
-- Rebuild from scratch:
--   clickhouse-client --password ... --multiquery < grafana/build_rollups.sql
-- or run it through the Grafana ClickHouse datasource / build_dashboards.py.
--
-- Runtime: a few minutes (each INSERT scans ~1.25 B rows once).
-- All rollups keep real amateur bands only; junk bands are dropped here.
-- Times are UTC; dashboards shift to local time with a $tz (integer hours) var.
-- ===========================================================================

-- --- unioned source view ---------------------------------------------------
CREATE OR REPLACE VIEW default.spots AS
SELECT *, greatCircleDistance(lat1, lon1, lat2, lon2) AS dist_m
FROM default.spots_sum_grid_ll_2026_07
WHERE utc < 1785283200                       -- 2026-07-29 05:00:00 UTC (08 table start)
UNION ALL
SELECT *, greatCircleDistance(lat1, lon1, lat2, lon2) AS dist_m
FROM default.spots_sum_grid_ll_2026_08;


-- --- 1. hourly rollup by band and ITU-zone pair --------------------------- --
-- Grain: (d, hour, band, zone1, zone2)  ~4.7 M rows.
-- zone1 = TX zone, zone2 = RX zone (direction preserved).
DROP TABLE IF EXISTS default.spots_hourly;
CREATE TABLE default.spots_hourly
(
    d             Date,
    hour          UInt8,
    band          LowCardinality(String),
    zone1         Int16,
    zone2         Int16,
    spots         UInt64,
    src_rows      UInt64,
    snr_sum       Int64,
    dist_spot_sum Float64,                          -- sum(dist_m * cnt); /spots -> mean metres
    dist_max      Float64,
    dx1k          UInt64,                           -- spots with path > 1000 km
    dx3k          UInt64,
    dx6k          UInt64,
    dx10k         UInt64,
    dx15k         UInt64,
    dist_q        AggregateFunction(quantilesTDigestWeighted(0.5, 0.9), Float64, UInt32),
    snr_q         AggregateFunction(quantilesTDigestWeighted(0.5, 0.9), Float64, UInt32)
)
ENGINE = MergeTree
ORDER BY (band, zone1, zone2, d, hour);

INSERT INTO default.spots_hourly
SELECT
    toDate(toDateTime(utc))                                              AS d,
    toHour(toDateTime(utc))                                             AS hour,
    band,
    zone1,
    zone2,
    sum(cnt)                                                            AS spots,
    count()                                                            AS src_rows,
    sum(snr)                                                           AS snr_sum,
    sum(dist_m * cnt)                                                   AS dist_spot_sum,
    max(dist_m)                                                        AS dist_max,
    sumIf(cnt, dist_m > 1000000)                                        AS dx1k,
    sumIf(cnt, dist_m > 3000000)                                        AS dx3k,
    sumIf(cnt, dist_m > 6000000)                                        AS dx6k,
    sumIf(cnt, dist_m > 10000000)                                       AS dx10k,
    sumIf(cnt, dist_m > 15000000)                                       AS dx15k,
    quantilesTDigestWeightedState(0.5, 0.9)(toFloat64(dist_m), toUInt32(cnt))       AS dist_q,
    quantilesTDigestWeightedState(0.5, 0.9)(snr / cnt, toUInt32(cnt))               AS snr_q
FROM default.spots
WHERE band IN ('160m','80m','60m','40m','30m','20m','17m','15m','12m','10m','6m','4m','2m')
GROUP BY d, hour, band, zone1, zone2;


-- --- 2. transmitter-grid activity (for the bubble map) ------------------- --
-- Grain: (band, d, grid1, lat1, lon1)
DROP TABLE IF EXISTS default.spots_tx;
CREATE TABLE default.spots_tx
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
ORDER BY (band, grid1, d);

INSERT INTO default.spots_tx
SELECT band, toDate(toDateTime(utc)) AS d, grid1, lat1, lon1,
       sum(cnt)          AS spots,
       sum(dist_m * cnt) AS dist_spot_sum,
       max(dist_m)       AS dist_max
FROM default.spots
WHERE band IN ('160m','80m','60m','40m','30m','20m','17m','15m','12m','10m','6m','4m','2m')
GROUP BY band, d, grid1, lat1, lon1;


-- --- 3. notable long-haul paths (>12000 km) ----------------------------- --
-- Grain: (band, d, hour, grid pair)  -- small, path filter is very selective.
DROP TABLE IF EXISTS default.spots_dx;
CREATE TABLE default.spots_dx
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
ORDER BY (band, dist_km, d);

INSERT INTO default.spots_dx
SELECT band, toDate(toDateTime(utc)) AS d, toHour(toDateTime(utc)) AS hour,
       grid1, grid2, lat1, lon1, lat2, lon2, zone1, zone2,
       toUInt32(round(dist_m / 1000)) AS dist_km,
       sum(cnt)  AS spots,
       sum(snr)  AS snr_sum
FROM default.spots
WHERE band IN ('160m','80m','60m','40m','30m','20m','17m','15m','12m','10m','6m','4m','2m')
  AND dist_m > 12000000
GROUP BY band, d, hour, grid1, grid2, lat1, lon1, lat2, lon2, zone1, zone2, dist_km;


-- --- quick checks --------------------------------------------------------- --
SELECT 'spots_hourly' t, count() rows, sum(spots) spots FROM default.spots_hourly
UNION ALL SELECT 'spots_tx', count(), sum(spots) FROM default.spots_tx
UNION ALL SELECT 'spots_dx', count(), sum(spots) FROM default.spots_dx;
