#----------------------------first insert into main callsigns data table from 2022 year----------------------------#
insert into main.ft8_stationinfo_2026 (`id`, `callsign`, `dxcc_id`, `grid`, `lastseen`, `ituZone`)
SELECT Ta.id, Ta.callsign, Ta.dxcc_id, LEFT(Ta.locator, 6) as grid, Ta.lastseen, 0 from main.stationinfo2026 as Ta
where Ta.locator is not null and Ta.dxcc_id is not null #and Ta.callsign='JS2CTL' #and Ta.decoderSoftware is not null
#and Ta.id = (select max(Tc.id) from main.stationinfo2022 as Tc where Ta.callsign = Tc.callsign);


#----------------------------first insert into main callsigns data table from 2021 year----------------------------#
# insert into main.ft8_stationinfo (`id`, `callsign`, `dxcc_id`, `grid`, `lastseen`, `ituZone`)
# SELECT Ta.id, Ta.callsign, Ta.dxcc_id, LEFT(Ta.locator, 6) as grid, Ta.lastseen, 0, rate from main.stationinfo2021 as Ta
# where Ta.locator is not null and Ta.dxcc_id is not null #and Ta.callsign='UN7Z' #and Ta.decoderSoftware is not null
# and Ta.id = (select max(Tc.id) from main.stationinfo2021 as Tc where Ta.callsign = Tc.callsign);




#--------------------second insert into main callsigns data table, only new, non existing callsigns from 2020 year--------------------#
insert into main.ft8_stationinfo_2026 (`id`, `callsign`, `dxcc_id`, `grid`, `lastseen`, `ituZone`)
SELECT Ta.id, Ta.callsign, Ta.dxcc_id, LEFT(Ta.locator, 6) as grid, Ta.lastseen, 0 from main.stationinfo2026 as Ta
where Ta.locator is not null and Ta.dxcc_id is not null 
and NOT EXISTS(SELECT Tc.id FROM main.stationinfo2026 as Tc WHERE Ta.callsign = Tc.callsign);




#--------------------third insert into main callsigns data table, only new, non existing callsigns from 2019 year--------------------#
# insert into main.ft8_stationinfo (`id`, `callsign`, `dxcc_id`, `grid`, `lastseen`, `ituZone`)
# SELECT Ta.id, Ta.callsign, Ta.dxcc_id, LEFT(Ta.locator, 6) as grid, Ta.lastseen, 0 from main.stationinfo2019 as Ta
# where Ta.locator is not null and Ta.dxcc_id is not null
# and NOT EXISTS(SELECT Tc.id FROM main.ft8_stationinfo as Tc WHERE Ta.callsign = Tc.callsign);


delete from main.ft8_stationinfo_2026
where ituZone < 1




#----------------------------checked counts of callsigns that not exist in another table---------------------------#
# SELECT Ta.callsign, LEFT(Ta.locator, 6) as grid, Ta.lastseen, Ta.dxcc_id from main.stationinfo2021 as Ta
# where Ta.locator is not null and Ta.dxcc_id is not null and Ta.decoderSoftware is not null
# and NOT EXISTS(SELECT * FROM main.stationinfo2020 as Tb WHERE Ta.callsign = Tb.callsign);
#------result: 70672 records exist in 2020-2021, but not in 2019-2020----------------------------------------------#
#------------------------------------------------------------------------------------------------------------------#
# SELECT Ta.callsign, LEFT(Ta.locator, 6) as grid, Ta.lastseen, Ta.dxcc_id from main.stationinfo2020 as Ta
# where Ta.locator is not null and Ta.dxcc_id is not null and Ta.decoderSoftware is not null
# and NOT EXISTS(SELECT * FROM main.stationinfo2021 as Tb WHERE Ta.callsign = Tb.callsign);
#------result: 34852 records exist in 2019-2020, but not in 2020-2021----------------------------------------------#
#------------------------------------------------------------------------------------------------------------------#



--SELECT toYYYYMM(toDateTime(1672272010)) AS column, toTypeName(column) AS x

--SELECT * FROM system.parts_columns




SELECT min(utc) AS minUTC, max(utc) AS maxUTC FROM spots_2023_01;



---# main insert/update script
insert into main.ft8_stationinfo (`id`, `callsign`, `dxcc_id`, `grid`, `lastseen`, `ituZone`)
SELECT Ta.id, Ta.callsign, Ta.dxcc_id, LEFT(Ta.locator, 6) as grid, Ta.lastseen, 0 from main.stationinfo2025 as Ta
where Ta.locator is not null and Ta.dxcc_id is not null #and Ta.callsign='JS2CTL' #and Ta.decoderSoftware is not null
#and Ta.id = (select max(Tc.id) from main.stationinfo2022 as Tc where Ta.callsign = Tc.callsign);






SELECT *
FROM spots_2023_01
WHERE band='invalid' AND utc >= 1672507800 AND utc <= 1672508700
GROUP BY band, zone1, zone2


SELECT count(*) FROM spots_01_2023 WHERE band='20m';



CREATE TABLE IF NOT EXISTS default.dxcc_list
    (`prefix` String,
     `entity` String,
     `cont` String,
     `itu` String,
     `cq` String,
     `entity_code` UInt16,
     `deleted` UInt8)
ENGINE = MergeTree
ORDER BY (entity_code)
PRIMARY KEY (entity_code);



SELECT
    toStartOfInterval(toDateTime(utc, 'UTC'), toIntervalMinute(15)) AS interval_start,
    sum(cnt) AS row_count
FROM  spots_sum_grid_ll_2024_07
WHERE  utc >= (SELECT min(utc) AS minUTC FROM spots_sum_grid_ll_2024_07) AND utc <= (SELECT max(utc) AS maxUTC FROM spots_sum_grid_ll_2024_07)
  -- AND band='15m'
   AND zone1='30'
   AND zone2='6'
GROUP BY interval_start
ORDER BY interval_start ASC;


SELECT
    toStartOfInterval(toDateTime(utc), toIntervalMinute(15)) AS interval_start,
    count(*) AS row_count
FROM  spots_sum_grid_ll_2024_07
WHERE  utc >= (SELECT min(utc) AS minUTC FROM spots_sum_grid_ll_2024_07) AND utc <= (SELECT max(utc) AS maxUTC FROM spots_sum_grid_ll_2024_07)
GROUP BY interval_start
ORDER BY interval_start ASC;



-- CREATE TABLE IF NOT EXISTS default.spots_sum_{tableSuffix}
--            (`utc` Int32,
--            `band` String,
--            `zone1` Int32,
--            `zone2` Int32,
--            `cnt` UInt8
--            )ENGINE = SummingMergeTree
--            ORDER BY (utc, band, zone1, zone2)
--            PARTITION BY toYYYYMM(toDateTime(utc))
--            PRIMARY KEY (utc, band, zone1, zone2);


	
	SELECT grid1, grid2, geoDistance(lon1, lat1, lon2, lat2)/1000 as kmDistance
	FROM default.spots_sum_grid_ll_2025_05
	WHERE band = '30m'
	GROUP BY grid1, grid2, lon1, lat1, lon2, lat2
	ORDER BY kmDistance DESC




SELECT lat1, lon1, sum(cnt) as cnt1 FROM default.spots_sum_grid_ll_2024_07 WHERE band = '30m' GROUP BY lat1, lon1 HAVING cnt1 > 750







SELECT
    toStartOfInterval(toDateTime(utc, 'UTC'), toIntervalMinute(15)) AS interval_start,
    sum(cnt) AS row_count
FROM spots_sum_2023_01
WHERE
     utc >= (SELECT min(utc) AS minUTC FROM spots_sum_2025_05) AND utc <= (SELECT max(utc) AS maxUTC FROM spots_sum_2025_05)
     AND band='40m'
GROUP BY interval_start
ORDER BY interval_start ASC


UNION ALL
SELECT
    toStartOfInterval(toDateTime(utc, 'UTC'), toIntervalMinute(15)) AS interval_start,
    sum(cnt) AS row_count
FROM spots_sum_2023_02
WHERE
     utc >= (SELECT min(utc) AS minUTC FROM spots_sum_2023_02) AND utc <= (SELECT max(utc) AS maxUTC FROM spots_sum_2023_02)
     AND band='40m'
GROUP BY interval_start
ORDER BY interval_start ASC
UNION ALL
SELECT
    toStartOfInterval(toDateTime(utc, 'UTC'), toIntervalMinute(15)) AS interval_start,
    sum(cnt) AS row_count
FROM spots_sum_2023_03
WHERE
     utc >= (SELECT min(utc) AS minUTC FROM spots_sum_2023_03) AND utc <= (SELECT max(utc) AS maxUTC FROM spots_sum_2023_03)
     AND band='40m'
GROUP BY interval_start
ORDER BY interval_start ASC;






select distinct band from spots_sum_grid_ll_2025_05 ssgl 

	
	SELECT 
	    band,
	    CASE 
	        WHEN kmDistance >= 20000 THEN '20000+ км'
	        WHEN kmDistance >= 15000 THEN '15000-20000 км'
	        WHEN kmDistance >= 10000 THEN '10000-15000 км'
	        WHEN kmDistance >= 5000 THEN '5000-10000 км'
	        WHEN kmDistance >= 1000 THEN '1000-5000 км'
	        WHEN kmDistance >= 500 THEN '500-1000 км'
	        WHEN kmDistance >= 100 THEN '100-500 км'
	        WHEN kmDistance >= 50 THEN '50-100 км'
	        ELSE '< 50 км' 
	    END AS distance_range,
	    COUNT(*) AS count,
	    MIN(kmDistance) AS min_distance,
	    MAX(kmDistance) AS max_distance
	FROM (
	    SELECT 
	        band,
	        grid1, 
	        grid2, 
	        geoDistance(lon1, lat1, lon2, lat2)/1000 as kmDistance
	    FROM default.spots_sum_grid_ll_2026_05
	    WHERE band IN ('160m', '80m', '60m', '40m', '30m', '20m', '17m', '15m', '12m', '10m')
	    GROUP BY band, grid1, grid2, lon1, lat1, lon2, lat2
	    LIMIT 10000
	)
	GROUP BY band, distance_range
	ORDER BY 
	    band,
	    CASE distance_range
	        WHEN '20000+ км' THEN 1
	        WHEN '15000-20000 км' THEN 2
	        WHEN '10000-15000 км' THEN 3
	        WHEN '5000-10000 км' THEN 4
	        WHEN '1000-5000 км' THEN 5
	        WHEN '500-1000 км' THEN 6
	        WHEN '100-500 км' THEN 7
	        WHEN '50-100 км' THEN 8
	        ELSE 9
	    END
	    
    
    
    
    
SELECT
    band,
    grid1,
    grid2,
    lat1,
    lon1,
    lat2,
    lon2,
    sum(cnt) as connections
FROM default.spots_sum_grid_ll_2026_05
WHERE
   utc >= (SELECT min(utc) AS minUTC FROM spots_sum_grid_ll_2026_05) AND utc <= (SELECT max(utc) AS maxUTC FROM spots_sum_grid_ll_2026_05) AND
   band = '40m'
GROUP BY
    utc, band, grid1, grid2, lat1, lon1, lat2, lon2
ORDER BY connections DESC
    


WHERE utc >= toUInt32(${__from} / 1000) AND utc <= toUInt32(${__to} / 1000) AND band not in ('5m', '33cm', '4000m', 'vlf', 'uhf', '23cm', '2.4Ghz', 'invalid', '70cm', '3.4Ghz', '10Ghz', '24Ghz', '1.25m', '5.8Ghz', '600m', '2200m', '8m', '11m')

WHERE utc >= toUInt32(${__from} / 1000) AND utc <= toUInt32(${__to} / 1000)



SELECT 
    lat1, lon1, lat2, lon2,
    greatCircleDistance(lat1, lon1, lat2, lon2) as dist
FROM spots_sum_grid_ll_2026_05
WHERE isNaN(dist) OR dist = 0
LIMIT 10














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
WHERE utc < 1782846000                       -- 2026-07-01 00:00:00 UTC (08 table start)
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
