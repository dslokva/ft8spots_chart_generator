"""
Build the FT8-propagation dashboards in the local Grafana.

They read the rollup tables created by grafana/build_rollups.sql
(default.spots_hourly / spots_tx / spots_dx) via the existing
grafana-clickhouse-datasource.

    py grafana/build_dashboards.py

Re-runnable: dashboards are matched by uid and overwritten. Rebuild the rollups
first whenever new monthly data has been imported.
"""
import base64
import json
import urllib.error
import urllib.request

GRAFANA = "http://localhost:3000"
GRAF_USER, GRAF_PWD = "admin", "1q2w3e$R"
DS_UID = "ffwo5a02v9j40a"
FOLDER = "FT8 Propagation"

CH_URL = "http://localhost:8123/"
CH_USER, CH_PWD = "default", "1q2w3e$R"

# Band order, low -> high. Tables/bars sort by this; anything else sorts last.
BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "4m", "2m"]
BAND_ARR = "[" + ",".join(f"'{b}'" for b in BANDS) + "]"
BAND_ORDER = f"if(indexOf({BAND_ARR}, band) = 0, 99, indexOf({BAND_ARR}, band))"

DS = {"type": "grafana-clickhouse-datasource", "uid": DS_UID}
FOLDER_UID = None          # set in __main__ once the folder is resolved

# utc offset for local time. hour columns are stored in UTC; this rotates them.
LH = "((hour + ${tz} + 24) % 24)"
# day filter (all rollups carry a Date column `d`)
TF = "$__timeFilter(toDateTime(d))"

# distance buckets, derived from the stored cumulative dx* counters
BUCKETS = [
    ("0-1k",   "toInt64(spots - dx1k)"),
    ("1-3k",   "toInt64(dx1k - dx3k)"),
    ("3-6k",   "toInt64(dx3k - dx6k)"),
    ("6-10k",  "toInt64(dx6k - dx10k)"),
    ("10-15k", "toInt64(dx10k - dx15k)"),
    ("15k+",   "toInt64(dx15k)"),
]
BUCKET_NAMES = [b[0] for b in BUCKETS]
BUCKET_ARR = "[" + ",".join(f"'{n}'" for n in BUCKET_NAMES) + "]"


# --------------------------------------------------------------- plumbing -----
def graf(method, path, payload=None):
    req = urllib.request.Request(GRAFANA + path,
                                 data=json.dumps(payload).encode() if payload is not None else None,
                                 method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Basic " +
                   base64.b64encode(f"{GRAF_USER}:{GRAF_PWD}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        print(f"  ! {method} {path} -> {e.code}: {e.read().decode()[:400]}")
        raise


def ch(sql):
    req = urllib.request.Request(CH_URL, data=sql.encode(), method="POST")
    req.add_header("Authorization", "Basic " +
                   base64.b64encode(f"{CH_USER}:{CH_PWD}".encode()).decode())
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


_id = [0]
def nid():
    _id[0] += 1
    return _id[0]


def gp(x, y, w, h):
    return {"h": h, "w": w, "x": x, "y": y}


def q(sql, fmt="table"):
    return {"refId": "A", "datasource": DS, "rawSql": sql,
            "format": 1 if fmt == "timeseries" else 0,
            "queryType": "timeseries" if fmt == "timeseries" else "table",
            "meta": {"builderOptions": {"mode": "sql"}}}


# --------------------------------------------------------------- panels -------
def stat(title, sql, x, y, w, h, unit="short", decimals=None):
    d = {"unit": unit, "color": {"mode": "fixed", "fixedColor": "text"}}
    if decimals is not None:
        d["decimals"] = decimals
    return {"id": nid(), "type": "stat", "title": title, "datasource": DS,
            "gridPos": gp(x, y, w, h), "targets": [q(sql)],
            "fieldConfig": {"defaults": d, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "textMode": "auto", "colorMode": "none", "graphMode": "none",
                        "justifyMode": "auto", "orientation": "auto"}}


def tseries(title, sql, x, y, w, h, stack=False, unit="short", bars=False, long=False):
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 1,
              "fillOpacity": 25 if not bars else 70, "showPoints": "never",
              "stacking": {"mode": "normal" if stack else "none", "group": "A"}}
    p = {"id": nid(), "type": "timeseries", "title": title, "datasource": DS,
         "gridPos": gp(x, y, w, h), "targets": [q(sql, "timeseries")],
         "fieldConfig": {"defaults": {"custom": custom, "unit": unit}, "overrides": []},
         "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                     "tooltip": {"mode": "multi", "sort": "desc"}}}
    if long:
        # CH plugin returns (time, label, value) long frames; make the panel pivot
        p["transformations"] = [{"id": "prepareTimeSeries", "options": {"format": "multi"}}]
    return p


def bars(title, sql, x, y, w, h, xfield, unit="short", stack=False):
    return {"id": nid(), "type": "barchart", "title": title, "datasource": DS,
            "gridPos": gp(x, y, w, h), "targets": [q(sql)],
            "fieldConfig": {"defaults": {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 80}},
                            "overrides": []},
            "options": {"xField": xfield, "orientation": "auto", "showValue": "auto",
                        "stacking": "normal" if stack else "none",
                        "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def tbl(title, sql, x, y, w, h, sort=None):
    o = {"showHeader": True, "cellHeight": "sm"}
    if sort:
        o["sortBy"] = [{"displayName": sort, "desc": True}]
    return {"id": nid(), "type": "table", "title": title, "datasource": DS,
            "gridPos": gp(x, y, w, h), "targets": [q(sql)],
            "fieldConfig": {"defaults": {"custom": {"align": "auto", "filterable": True}},
                            "overrides": []},
            "options": o}


def heat_tbl(title, sql, x, y, w, h, first_col, scheme="continuous-GrYlRd",
             unit="short", desc=""):
    """A table rendered as a heat-grid: first_col is the row label, every other
    column gets a gradient colour-background."""
    return {"id": nid(), "type": "table", "title": title, "datasource": DS,
            "description": desc, "gridPos": gp(x, y, w, h), "targets": [q(sql)],
            "fieldConfig": {"defaults": {
                "custom": {"cellOptions": {"type": "color-background", "mode": "gradient"},
                           "align": "center", "minWidth": 44, "filterable": False},
                "color": {"mode": scheme}, "unit": unit},
                "overrides": [{"matcher": {"id": "byName", "options": first_col},
                               "properties": [
                                   {"id": "custom.cellOptions", "value": {"type": "auto"}},
                                   {"id": "custom.align", "value": "left"},
                                   {"id": "custom.minWidth", "value": 66},
                                   {"id": "color", "value": {"mode": "fixed", "fixedColor": "text"}}]}]},
            "options": {"showHeader": True, "cellHeight": "sm"}}


def geomap(title, sql, x, y, w, h, layer):
    return {"id": nid(), "type": "geomap", "title": title, "datasource": DS,
            "gridPos": gp(x, y, w, h), "targets": [q(sql)],
            "fieldConfig": {"defaults": {}, "overrides": []},
            "options": {"view": {"id": "zero", "lat": 25, "lon": 10, "zoom": 1.4},
                        "basemap": {"type": "default", "name": "Basemap"},
                        "controls": {"showZoom": True, "showAttribution": True, "mouseWheelZoom": True},
                        "layers": [layer]}}


# ------------------------------------------------------------- variables ------
def v_tz():
    return {"name": "tz", "type": "textbox", "label": "Local UTC offset (h)",
            "query": "0", "current": {"text": "0", "value": "0"}}


def v_band(multi):
    return {"name": "band", "type": "custom", "label": "Band",
            "query": ",".join(BANDS), "multi": multi, "includeAll": multi,
            "current": {"text": "All", "value": "$__all"} if multi
                       else {"text": "20m", "value": "20m"},
            "options": [], "refresh": 0}


def v_dxcol():
    return {"name": "dxcol", "type": "custom", "label": "DX threshold",
            "query": "over 1000 km : dx1k, over 3000 km : dx3k, over 6000 km : dx6k, "
                     "over 10000 km : dx10k, over 15000 km : dx15k",
            "multi": False, "includeAll": False,
            "current": {"text": "over 6000 km", "value": "dx6k"}, "options": []}


def v_zone(name, label, default):
    return {"name": name, "type": "custom", "label": label,
            "query": ",".join(str(i) for i in range(1, 76)), "multi": False, "includeAll": False,
            "current": {"text": str(default), "value": str(default)}, "options": []}


def v_text(name, label, default):
    return {"name": name, "type": "textbox", "label": label,
            "query": str(default), "current": {"text": str(default), "value": str(default)}}


def dash(uid, title, panels, variables, tags):
    return {"dashboard": {
        "uid": uid, "title": title, "tags": tags, "schemaVersion": 39,
        "editable": True, "graphTooltip": 1, "refresh": "",
        "time": {"from": "now-90d", "to": "now"},
        "templating": {"list": variables}, "panels": panels},
        "folderUid": FOLDER_UID, "overwrite": True, "message": "build_dashboards.py"}


# hour-column set 00..23 built from an aggregate expression
def hour_cols(expr_for_hour):
    return ",\n       ".join(f'{expr_for_hour(i)} AS "{i:02d}"' for i in range(24))


def date_cols(value_expr, dates):
    # value_expr is an aggregate opened up to its condition, e.g. "sumIf(spots, "
    return ",\n       ".join(
        f"{value_expr}d = '{d}') AS \"{d[5:]}\"" for d in dates)


# =====================================================================
# 1.  BAND OPENINGS  - the "what works when" board
# =====================================================================
def d_openings(dates):
    src = f"FROM default.spots_hourly WHERE {TF}"
    st = [
        stat("Spots in view", f"SELECT sum(spots) v {src}", 0, 0, 5, 4),
        stat("Days", f"SELECT uniqExact(d) v {src}", 5, 0, 3, 4),
        stat("Busiest band", f"SELECT band v {src} GROUP BY band ORDER BY sum(spots) DESC LIMIT 1",
             8, 0, 5, 4),
        stat("Best DX band (${dxcol})",
             f"SELECT band v {src} GROUP BY band ORDER BY sum(${{dxcol}}) DESC LIMIT 1", 13, 0, 5, 4),
        stat("Peak hour (local)",
             f"SELECT {LH} v {src} GROUP BY {LH} ORDER BY sum(spots) DESC LIMIT 1", 18, 0, 6, 4),
    ]
    spots_hh = (f"SELECT band,\n       "
                + hour_cols(lambda i: f"sumIf(spots, {LH} = {i})")
                + f"\nFROM default.spots_hourly WHERE {TF}\nGROUP BY band\nORDER BY {BAND_ORDER}")
    dist_hh = (f"SELECT band,\n       "
               + hour_cols(lambda i: f"round(quantilesTDigestWeightedMergeIf(0.5)(dist_q, {LH} = {i})[1] / 1000)")
               + f"\nFROM default.spots_hourly WHERE {TF}\nGROUP BY band\nORDER BY {BAND_ORDER}")
    dx_hh = (f"SELECT band,\n       "
             + hour_cols(lambda i: f"sumIf(${{dxcol}}, {LH} = {i})")
             + f"\nFROM default.spots_hourly WHERE {TF}\nGROUP BY band\nORDER BY {BAND_ORDER}")
    date_hh = (f"SELECT band,\n       " + date_cols("sumIf(spots, ", dates)
               + f"\nFROM default.spots_hourly WHERE {TF}\nGROUP BY band\nORDER BY {BAND_ORDER}")
    best = (
        f"SELECT hour_local,\n"
        f"  arrayStringConcat(arrayMap(t -> concat(t.1, '  ', formatReadableQuantity(t.2)),\n"
        f"    arraySlice(arraySort(t -> -t.2, groupArray((band, s))), 1, 4)), '    ') AS \"top bands by DX spots (${{dxcol}})\"\n"
        f"FROM (SELECT {LH} AS hour_local, band, sum(${{dxcol}}) AS s\n"
        f"      FROM default.spots_hourly WHERE {TF} GROUP BY hour_local, band)\n"
        f"GROUP BY hour_local ORDER BY hour_local")
    ts = (f"SELECT toStartOfHour(toDateTime(d) + hour * 3600) AS time, band, sum(spots) AS spots\n"
          f"FROM default.spots_hourly WHERE {TF} GROUP BY time, band ORDER BY time")
    panels = st + [
        heat_tbl("Band x hour - spot volume  (local time)", spots_hh, 0, 4, 24, 9, "band",
                 desc="Rows = band, columns = local hour of day. Colour = total spots. "
                      "Shows the daily activity window of each band."),
        heat_tbl("Band x hour - median path length (km)", dist_hh, 0, 13, 24, 9, "band",
                 scheme="continuous-BlPu", unit="lengthkm",
                 desc="Median great-circle distance of spots in each band/hour cell. "
                      "Bright = long-haul openings; dim = mostly local/NVIS."),
        heat_tbl("Band x hour - DX spots (${dxcol})", dx_hh, 0, 22, 24, 9, "band",
                 desc="Spots exceeding the selected distance threshold. The clearest "
                      "'is the band open to DX right now' view."),
        heat_tbl("Band x day - spot volume", date_hh, 0, 31, 24, 9, "band",
                 desc="One column per day. Sporadic-E and big HF openings stand out as "
                      "bright cells on the higher bands."),
        tbl("Band plan by local hour", best, 0, 40, 24, 10),
        tseries("Hourly spots by band", ts, 0, 50, 24, 8, stack=True, long=True),
    ]
    return dash("ft8-openings", "FT8 - Band Openings", panels,
                [v_tz(), v_dxcol()], ["ft8", "propagation"])


# =====================================================================
# 2.  BAND DETAIL  - one band, in depth
# =====================================================================
def d_band():
    W = f"WHERE band IN (${{band:singlequote}}) AND {TF}"
    src = f"FROM default.spots_hourly {W}"
    st = [
        stat("Spots", f"SELECT sum(spots) v {src}", 0, 0, 4, 4),
        stat("Median SNR (dB)",
             f"SELECT round(quantilesTDigestWeightedMerge(0.5)(snr_q)[1], 1) v {src}",
             4, 0, 4, 4, unit="dB", decimals=1),
        stat("Median path (km)",
             f"SELECT round(quantilesTDigestWeightedMerge(0.5)(dist_q)[1] / 1000) v {src}",
             8, 0, 4, 4, unit="lengthkm"),
        stat("P90 path (km)",
             f"SELECT round(quantilesTDigestWeightedMerge(0.9)(dist_q)[1] / 1000) v {src}",
             12, 0, 4, 4, unit="lengthkm"),
        stat("Max path (km)", f"SELECT round(max(dist_max) / 1000) v {src}", 16, 0, 4, 4,
             unit="lengthkm"),
        stat("Peak hour (local)",
             f"SELECT {LH} v {src} GROUP BY {LH} ORDER BY sum(spots) DESC LIMIT 1", 20, 0, 4, 4),
    ]
    rate = (f"SELECT toStartOfHour(toDateTime(d) + hour * 3600) AS time, sum(spots) AS spots\n"
            f"FROM default.spots_hourly {W} GROUP BY time ORDER BY time")
    reach = (f"SELECT toStartOfHour(toDateTime(d) + hour * 3600) AS time,\n"
             f"  round(quantilesTDigestWeightedMerge(0.5)(dist_q)[1] / 1000) AS \"median km\",\n"
             f"  round(quantilesTDigestWeightedMerge(0.9)(dist_q)[1] / 1000) AS \"P90 km\",\n"
             f"  round(max(dist_max) / 1000) AS \"max km\"\n"
             f"FROM default.spots_hourly {W} GROUP BY time ORDER BY time")
    dbucket_hh = (
        f"SELECT bucket,\n       " + hour_cols(lambda i: f"sumIf(v, {LH} = {i})") + "\n"
        f"FROM (\n"
        f"  SELECT hour, arrayJoin([" +
        ", ".join(f"('{n}', {e})" for n, e in BUCKETS) +
        f"]) AS bv, bv.1 AS bucket, bv.2 AS v\n"
        f"  FROM default.spots_hourly {W}\n)\n"
        f"GROUP BY bucket ORDER BY indexOf({BUCKET_ARR}, bucket)")
    by_hour = (f"SELECT {LH} AS hour, sum(spots) AS spots,\n"
               f"  round(quantilesTDigestWeightedMerge(0.5)(dist_q)[1] / 1000) AS median_km,\n"
               f"  round(quantilesTDigestWeightedMerge(0.5)(snr_q)[1], 1) AS median_snr\n"
               f"FROM default.spots_hourly {W} GROUP BY hour ORDER BY hour")
    zones = (f"SELECT zone2 AS rx_zone, sum(spots) AS spots,\n"
             f"  round(quantilesTDigestWeightedMerge(0.5)(dist_q)[1] / 1000) AS median_km,\n"
             f"  round(quantilesTDigestWeightedMerge(0.5)(snr_q)[1], 1) AS median_snr\n"
             f"FROM default.spots_hourly {W} GROUP BY rx_zone ORDER BY spots DESC LIMIT 25")
    dx = (f"SELECT concat(grid1, ' -> ', grid2) AS path, zone1, zone2,\n"
          f"  max(dist_km) AS km, sum(spots) AS n_spots,\n"
          f"  round(sum(snr_sum) / sum(spots), 1) AS avg_snr\n"
          f"FROM default.spots_dx WHERE band IN (${{band:singlequote}}) AND {TF}\n"
          f"GROUP BY grid1, grid2, zone1, zone2 ORDER BY km DESC LIMIT 30")
    panels = st + [
        tseries("Hourly spot rate", rate, 0, 4, 24, 7),
        tseries("Path length over time (km)", reach, 0, 11, 24, 7, unit="lengthkm"),
        heat_tbl("Distance band x hour - spots (local time)", dbucket_hh, 0, 18, 24, 9, "bucket",
                 desc="When do short vs long paths open on this band?"),
        bars("Spots by local hour", by_hour, 0, 27, 8, 8, "hour"),
        bars("Median km by local hour", by_hour, 8, 27, 8, 8, "hour", unit="lengthkm"),
        bars("Median SNR by local hour", by_hour, 16, 27, 8, 8, "hour", unit="dB"),
        tbl("Reach by RX ITU zone", zones, 0, 35, 10, 10, sort="spots"),
        tbl("Longest paths (>12000 km)", dx, 10, 35, 14, 10, sort="km"),
    ]
    return dash("ft8-band", "FT8 - Band Detail", panels,
                [v_band(multi=False), v_tz()], ["ft8", "propagation", "band"])


# =====================================================================
# 3.  PATH / ZONE  - one ITU-zone pair
# =====================================================================
def d_path():
    PAIR = ("((zone1 = ${zoneA} AND zone2 = ${zoneB}) OR "
            "(zone1 = ${zoneB} AND zone2 = ${zoneA}))")
    W  = f"WHERE {PAIR} AND {TF}"
    WB = f"WHERE {PAIR} AND {TF} AND band IN (${{band:singlequote}})"
    st = [
        stat("Spots (both ways)", f"SELECT sum(spots) v FROM default.spots_hourly {WB}", 0, 0, 4, 4),
        stat("Zone A -> B",
             f"SELECT sum(spots) v FROM default.spots_hourly {W} AND zone1 = ${{zoneA}} "
             f"AND band IN (${{band:singlequote}})", 4, 0, 4, 4),
        stat("Zone B -> A",
             f"SELECT sum(spots) v FROM default.spots_hourly {W} AND zone1 = ${{zoneB}} "
             f"AND band IN (${{band:singlequote}})", 8, 0, 4, 4),
        stat("Median SNR (dB)",
             f"SELECT round(quantilesTDigestWeightedMerge(0.5)(snr_q)[1], 1) v "
             f"FROM default.spots_hourly {WB}", 12, 0, 4, 4, unit="dB", decimals=1),
        stat("Best band",
             f"SELECT band v FROM default.spots_hourly {W} GROUP BY band ORDER BY sum(spots) DESC LIMIT 1",
             16, 0, 4, 4),
        stat("Peak hour (local)",
             f"SELECT {LH} v FROM default.spots_hourly {WB} GROUP BY {LH} ORDER BY sum(spots) DESC LIMIT 1",
             20, 0, 4, 4),
    ]
    spots_hh = (f"SELECT band,\n       " + hour_cols(lambda i: f"sumIf(spots, {LH} = {i})")
                + f"\nFROM default.spots_hourly {W}\nGROUP BY band ORDER BY {BAND_ORDER}")
    snr_hh = (f"SELECT band,\n       "
              + hour_cols(lambda i: f"round(quantilesTDigestWeightedMergeIf(0.5)(snr_q, {LH} = {i})[1], 1)")
              + f"\nFROM default.spots_hourly {W}\nGROUP BY band ORDER BY {BAND_ORDER}")
    ts = (f"SELECT toStartOfHour(toDateTime(d) + hour * 3600) AS time, band, sum(spots) AS spots\n"
          f"FROM default.spots_hourly {W} GROUP BY time, band ORDER BY time")
    recip = (f"SELECT {LH} AS hour,\n"
             f"  sumIf(spots, zone1 = ${{zoneA}}) AS \"A -> B\",\n"
             f"  sumIf(spots, zone1 = ${{zoneB}}) AS \"B -> A\"\n"
             f"FROM default.spots_hourly {W} GROUP BY hour ORDER BY hour")
    snr_band = (f"SELECT band, round(quantilesTDigestWeightedMerge(0.5)(snr_q)[1], 1) AS median_snr\n"
                f"FROM default.spots_hourly {W} GROUP BY band ORDER BY {BAND_ORDER}")
    km_band = (f"SELECT band, round(quantilesTDigestWeightedMerge(0.5)(dist_q)[1] / 1000) AS median_km\n"
               f"FROM default.spots_hourly {W} GROUP BY band ORDER BY {BAND_ORDER}")
    opens = (f"SELECT band, sum(spots) AS spots, min({LH}) AS first_h, max({LH}) AS last_h,\n"
             f"  round(quantilesTDigestWeightedMerge(0.5)(dist_q)[1] / 1000) AS median_km,\n"
             f"  round(quantilesTDigestWeightedMerge(0.5)(snr_q)[1], 1) AS median_snr\n"
             f"FROM default.spots_hourly {W} GROUP BY band ORDER BY {BAND_ORDER}")
    panels = st + [
        heat_tbl("Band x hour - spots for this path (local time)", spots_hh, 0, 4, 24, 9, "band",
                 desc="Which band carries this path, and at what local hour."),
        heat_tbl("Band x hour - median SNR (dB)", snr_hh, 0, 13, 24, 9, "band",
                 scheme="continuous-RdYlGr", unit="dB",
                 desc="Signal quality per band/hour. Green = strong, red = marginal."),
        tseries("Hourly spots by band", ts, 0, 22, 24, 7, stack=True, long=True),
        bars("Direction reciprocity by local hour", recip, 0, 29, 24, 7, "hour"),
        bars("Median SNR by band", snr_band, 0, 36, 8, 8, "band", unit="dB"),
        bars("Median km by band", km_band, 8, 36, 8, 8, "band", unit="lengthkm"),
        tbl("Per-band summary", opens, 16, 36, 8, 8, sort="spots"),
    ]
    return dash("ft8-path", "FT8 - Path / Zone", panels,
                [v_zone("zoneA", "Zone A (TX)", 27), v_zone("zoneB", "Zone B (RX)", 28),
                 v_band(multi=True), v_tz()], ["ft8", "propagation", "path"])


# =====================================================================
# 4.  MAP & DX
# =====================================================================
def d_map(dates):
    markers = {"type": "markers", "name": "TX grids", "location": {"mode": "auto"},
               "config": {"style": {"size": {"field": "spots", "min": 2, "max": 12},
                                    "color": {"field": "spots"}, "opacity": 0.35,
                                    "symbol": "circle"}}, "tooltip": True}
    dxmark = {"type": "markers", "name": "DX TX grids", "location": {"mode": "auto"},
              "config": {"style": {"size": {"field": "spots", "min": 3, "max": 14},
                                   "color": {"field": "dist_km"}, "opacity": 0.5,
                                   "symbol": "circle"}}, "tooltip": True}
    bub = (f"SELECT lat1 AS latitude, lon1 AS longitude, sum(spots) AS spots\n"
           f"FROM default.spots_tx WHERE band IN (${{band:singlequote}}) AND {TF}\n"
           f"GROUP BY lat1, lon1 HAVING spots >= ${{minspots}} ORDER BY spots DESC LIMIT 6000")
    dxm = (f"SELECT lat1 AS latitude, lon1 AS longitude, sum(spots) AS spots, max(dist_km) AS dist_km\n"
           f"FROM default.spots_dx WHERE band IN (${{band:singlequote}}) AND {TF}\n"
           f"GROUP BY lat1, lon1 ORDER BY spots DESC LIMIT 4000")
    dist_by_band = (
        f"SELECT bucket,\n       " +
        ",\n       ".join(f"sumIf(v, band = '{b}') AS \"{b}\"" for b in BANDS) + "\n"
        f"FROM (\n  SELECT band, arrayJoin([" +
        ", ".join(f"('{n}', {e})" for n, e in BUCKETS) +
        f"]) AS bv, bv.1 AS bucket, bv.2 AS v\n"
        f"  FROM default.spots_hourly WHERE {TF}\n)\n"
        f"GROUP BY bucket ORDER BY indexOf({BUCKET_ARR}, bucket)")
    maxkm_day = (f"SELECT band,\n       "
                 + ",\n       ".join(
                     f"round(maxIf(dist_max, d = '{d}') / 1000) AS \"{d[5:]}\"" for d in dates)
                 + f"\nFROM default.spots_hourly WHERE {TF}\nGROUP BY band ORDER BY {BAND_ORDER}")
    longest = (f"SELECT concat(grid1, ' -> ', grid2) AS path, band, zone1, zone2,\n"
               f"  max(dist_km) AS km, sum(spots) AS n_spots,\n"
               f"  round(sum(snr_sum) / sum(spots), 1) AS avg_snr\n"
               f"FROM default.spots_dx WHERE band IN (${{band:singlequote}}) AND {TF}\n"
               f"GROUP BY grid1, grid2, band, zone1, zone2 ORDER BY km DESC LIMIT 40")
    panels = [
        geomap("TX-grid activity (bubble = spots)", bub, 0, 0, 12, 12, markers),
        geomap("Long-haul openings (>12000 km), colour = km", dxm, 12, 0, 12, 12, dxmark),
        bars("Distance distribution by band", dist_by_band, 0, 12, 12, 9, "bucket", stack=True),
        tbl("Longest paths", longest, 12, 12, 12, 9, sort="km"),
        heat_tbl("Band x day - max path length (km)", maxkm_day, 0, 21, 24, 9, "band",
                 scheme="continuous-BlPu", unit="lengthkm",
                 desc="Biggest single-hop/long-path day per band - finds exceptional openings."),
    ]
    return dash("ft8-map", "FT8 - Map & DX", panels,
                [v_band(multi=True), v_text("minspots", "Min spots", 500), v_tz()],
                ["ft8", "propagation", "map"])


# ------------------------------------------------------------------ main ------
if __name__ == "__main__":
    folders = graf("GET", "/api/folders")
    m = [f for f in folders if f["title"] == FOLDER]
    FOLDER_UID = m[0]["uid"] if m else graf("POST", "/api/folders", {"title": FOLDER})["uid"]
    globals()["FOLDER_UID"] = FOLDER_UID
    print(f"folder: {FOLDER_UID}")

    dates = [r for r in ch(
        "SELECT toString(d) FROM default.spots_hourly GROUP BY d ORDER BY d FORMAT TSV"
    ).split("\n") if r]
    print(f"{len(dates)} day columns: {dates[0]} .. {dates[-1]}")

    # drop the previous-generation dashboards
    for old in ("ft8-overview", "ft8-zonepair", "ft8-geo", "ft8-bands"):
        try:
            graf("DELETE", f"/api/dashboards/uid/{old}")
            print(f"removed old {old}")
        except urllib.error.HTTPError:
            pass

    for build in (lambda: d_openings(dates), d_band, d_path, lambda: d_map(dates)):
        d = build()
        res = graf("POST", "/api/dashboards/db", d)
        print(f"  {res['status']:8}  {res['url']}")
    print("done")
