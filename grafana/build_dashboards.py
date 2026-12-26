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

# Grafana's built-in lengthkm auto-scales past 1000 into megametres, so a
# 2752 km median renders as "2.75 Mm". Amateurs think in km and nothing here
# is ever far enough to want Mm, so use a plain custom suffix.
KM = "suffix:km"
MHZ = "suffix:MHz"
SFU = "suffix:sfu"

# Condition classes, spelled exactly as space_wx_ext stores them (the leading
# digit is there to sort them in a column header).
FLUX_CLASSES = ["1 low (<90)", "2 fair (90-110)", "3 good (110-130)",
                "4 high (130-150)", "5 very high (150+)"]
GEO_CLASSES = ["1 quiet (Kp<3)", "2 unsettled (Kp 3-4)", "3 active (Kp 4-5)",
               "4 minor storm (Kp 5-6)", "5 storm (Kp 6+)"]

# Filled in from ClickHouse by main(): the months that have data, the default
# dashboard time range, and a sentence about partial days for the notes.
MONTHS = []
PARTIAL_NOTE = ""
TIME_FROM, TIME_TO = "now-90d", "now"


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
def stat(title, sql, x, y, w, h, unit="short", decimals=None, desc=""):
    d = {"unit": unit, "color": {"mode": "fixed", "fixedColor": "text"}}
    if decimals is not None:
        d["decimals"] = decimals
    return {"id": nid(), "type": "stat", "title": title, "datasource": DS,
            "description": desc,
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
                # Without this a condition that never occurred comes back NULL and
                # the gradient paints the cell at the bottom of the scale - solid
                # red, which reads as "terrible" rather than "never happened".
                "noValue": "-",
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


def reflow(panels):
    """Re-pack the authored y positions into a gapless vertical stack.

    Panels written with the same y form a band and stay side by side; each band
    then starts directly below the tallest panel of the band before it. A
    panel's height can therefore be changed without renumbering everything
    underneath - which is how the band grids became 13 rows tall (13 amateur
    bands plus a header) without the rest of the layout drifting.

    The one rule it imposes: no panel may be authored *underneath* a shorter
    neighbour within the same band. Every board here is built as full bands.
    """
    bands = {}
    for p in panels:
        bands.setdefault(p["gridPos"]["y"], []).append(p)
    cursor = 0
    for y in sorted(bands):
        band = bands[y]
        for p in band:
            p["gridPos"]["y"] = cursor
        cursor += max(p["gridPos"]["h"] for p in band)
    return panels


def dash(uid, title, panels, variables, tags, time_from=None, time_to=None):
    # Default to the range the spot data actually covers. The dumps are months
    # old by the time they are imported, so a "now-90d" default renders every
    # board empty and looks like a broken datasource.
    return {"dashboard": {
        "uid": uid, "title": title, "tags": tags, "schemaVersion": 39,
        "editable": True, "graphTooltip": 1, "refresh": "",
        "time": {"from": time_from or TIME_FROM, "to": time_to or TIME_TO},
        "templating": {"list": variables}, "panels": reflow(panels)},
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
                 scheme="continuous-BlPu", unit=KM,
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
             8, 0, 4, 4, unit=KM),
        stat("P90 path (km)",
             f"SELECT round(quantilesTDigestWeightedMerge(0.9)(dist_q)[1] / 1000) v {src}",
             12, 0, 4, 4, unit=KM),
        stat("Max path (km)", f"SELECT round(max(dist_max) / 1000) v {src}", 16, 0, 4, 4,
             unit=KM),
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
        tseries("Path length over time (km)", reach, 0, 11, 24, 7, unit=KM),
        heat_tbl("Distance band x hour - spots (local time)", dbucket_hh, 0, 18, 24, 9, "bucket",
                 desc="When do short vs long paths open on this band?"),
        bars("Spots by local hour", by_hour, 0, 27, 8, 8, "hour"),
        bars("Median km by local hour", by_hour, 8, 27, 8, 8, "hour", unit=KM),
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
        bars("Median km by band", km_band, 8, 36, 8, 8, "band", unit=KM),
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
                 scheme="continuous-BlPu", unit=KM,
                 desc="Biggest single-hop/long-path day per band - finds exceptional openings."),
    ]
    return dash("ft8-map", "FT8 - Map & DX", panels,
                [v_band(multi=True), v_text("minspots", "Min spots", 500), v_tz()],
                ["ft8", "propagation", "map"])


# ===================================================================== new ====
# Helpers the space-weather / comparison boards need on top of the four above.
# =============================================================================
def row(title, y, collapsed=False):
    """A section header. The new boards are long; without these they read as one
    undifferentiated wall of panels."""
    return {"id": nid(), "type": "row", "title": title, "gridPos": gp(0, y, 24, 1),
            "collapsed": collapsed, "panels": []}


def note(md, x, y, w, h, title=""):
    """A markdown panel. On a board whose whole point is "here is the rule", the
    rule belongs next to the evidence for it."""
    return {"id": nid(), "type": "text", "title": title, "gridPos": gp(x, y, w, h),
            "options": {"mode": "markdown", "content": md.strip()},
            "transparent": True}


def axis2(fields, unit=None, color=None):
    """Field overrides moving `fields` onto a right-hand axis.

    Spot counts and space-weather indices differ by five orders of magnitude, so
    every "did the storm do anything" panel needs two axes or one of the series
    is a flat line along the floor.
    """
    out = []
    for f in fields:
        props = [{"id": "custom.axisPlacement", "value": "right"},
                 {"id": "custom.lineWidth", "value": 2},
                 {"id": "custom.fillOpacity", "value": 0},
                 {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 4]}}]
        if unit:
            props.append({"id": "unit", "value": unit})
        if color:
            props.append({"id": "color", "value": {"mode": "fixed", "fixedColor": color}})
        out.append({"matcher": {"id": "byName", "options": f}, "properties": props})
    return out


def tseries2(title, sql, x, y, w, h, right, unit="short", right_unit=None,
             right_color=None, desc="", long=False):
    """Timeseries with some series pushed to a dashed right-hand axis."""
    p = tseries(title, sql, x, y, w, h, unit=unit, long=long)
    p["description"] = desc
    p["fieldConfig"]["overrides"] = axis2(right, right_unit, right_color)
    return p


def trend(title, sql, x, y, w, h, xfield, unit="short", desc=""):
    """Line chart against a numeric (non-time) x axis - Grafana's `trend` panel.
    Used for the autocorrelation-against-lag plot."""
    return {"id": nid(), "type": "trend", "title": title, "datasource": DS,
            "description": desc, "gridPos": gp(x, y, w, h), "targets": [q(sql)],
            "fieldConfig": {"defaults": {
                "unit": unit,
                "custom": {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 8,
                           "showPoints": "auto", "pointSize": 4,
                           "axisPlacement": "auto"}}, "overrides": []},
            "options": {"xField": xfield,
                        "legend": {"showLegend": True, "displayMode": "list",
                                   "placement": "bottom"},
                        "tooltip": {"mode": "multi", "sort": "none"}}}


def THRESH(*pairs):
    """(None, 'green'), (5, 'orange') -> Grafana threshold steps."""
    return [{"value": v, "color": c} for v, c in pairs]


def stat_thresh(title, sql, x, y, w, h, steps, unit="short", decimals=None, desc=""):
    """A stat panel coloured by threshold - for Kp / Ap / G / flare counts, where
    the bare number means nothing without its severity."""
    p = stat(title, sql, x, y, w, h, unit=unit, decimals=decimals)
    p["description"] = desc
    p["fieldConfig"]["defaults"]["color"] = {"mode": "thresholds"}
    p["fieldConfig"]["defaults"]["thresholds"] = {"mode": "absolute", "steps": steps}
    p["options"]["colorMode"] = "value"
    return p


def v_month(name, label, offset=-1):
    """Month picker, options discovered from the data at build time.

    `offset` indexes MONTHS from the end, so the A and B pickers land on
    different months and the comparison board opens showing an actual
    comparison rather than a month against itself.
    """
    opts = [m[:7] for m in MONTHS]
    default = opts[offset] if len(opts) >= abs(offset) else (opts[0] if opts else "")
    return {"name": name, "type": "custom", "label": label,
            "query": ",".join(opts), "multi": False, "includeAll": False,
            "current": {"text": default, "value": default}, "options": []}


# Time filters for the tables that do not carry the spot rollups' `d` column.
TFD = "$__timeFilter(toDateTime(day))"       # space_wx_ext


# =====================================================================
# 5.  SOLAR CYCLE & SPACE WEATHER
#     Stands on the 1994-> NOAA archive alone, so it is fully populated today
#     even though the spot tables hold one month.
# =====================================================================
def d_spacewx():
    geo = ("FROM default.space_wx_daily WHERE ap IS NOT NULL "
           "ORDER BY day DESC LIMIT 1")
    sol = ("FROM default.space_wx_daily WHERE f107 IS NOT NULL "
           "ORDER BY day DESC LIMIT 1")
    ext = f"FROM default.space_wx_ext WHERE {TFD}"

    st = [
        stat("F10.7 today (sfu)", f"SELECT round(f107) v {sol}", 0, 1, 3, 4),
        stat("F10.7 81-day mean",
             "SELECT round(f107_81) v FROM default.space_wx_ext ORDER BY day DESC LIMIT 1",
             3, 1, 3, 4),
        stat("Sunspot number", f"SELECT sunspot_number v {sol}", 6, 1, 3, 4),
        stat_thresh("Ap today", f"SELECT ap v {geo}", 9, 1, 3, 4,
                    THRESH((None, "green"), (15, "yellow"), (30, "orange"), (50, "red")),
                    desc="Daily planetary A index. Above ~15 the upper bands begin to "
                         "lose their polar and high-latitude paths."),
        stat_thresh("Kp max today", f"SELECT kp_max v {geo}", 12, 1, 3, 4,
                    THRESH((None, "green"), (4, "yellow"), (5, "orange"), (6, "red")),
                    decimals=2),
        stat_thresh("G storm level", f"SELECT g_scale v {geo}", 15, 1, 3, 4,
                    THRESH((None, "green"), (1, "yellow"), (2, "orange"), (3, "red")),
                    desc="NOAA G scale 0-5, from the day's highest K."),
        stat_thresh("M/X flares today", f"SELECT flares_mx v {sol}", 18, 1, 3, 4,
                    THRESH((None, "green"), (1, "yellow"), (3, "orange"), (6, "red")),
                    desc="M and X class flares: short-wave fadeout risk on the daylit "
                         "side for minutes to hours, lower bands first."),
        stat_thresh("C flares today", f"SELECT flares_c v {sol}", 21, 1, 3, 4,
                    THRESH((None, "green"), (10, "yellow"))),
    ]

    # Reads the live flux and says what it implies per band. Conventional
    # thresholds; the point is that the operator need not remember them.
    outlook = (
        "SELECT t.1 AS band, t.2 AS outlook FROM (\n"
        "  SELECT arrayJoin([\n"
        "    ('10m / 12m',  multiIf(f > 150, 'wide open daily, worldwide F2',\n"
        "                           f > 120, 'opens most days, best midday to sunset',\n"
        "                           f >  95, 'marginal - TEP and sporadic-E carry it',\n"
        "                                    'closed to F2 on most days')),\n"
        "    ('15m / 17m',  multiIf(f > 130, 'strong, long daylight window',\n"
        "                           f > 100, 'reliable daytime DX',\n"
        "                           f >  80, 'opens around midday only',\n"
        "                                    'short openings, local to mid-distance')),\n"
        "    ('20m',        multiIf(f > 110, 'open nearly round the clock',\n"
        "                           f >  80, 'the workhorse - all day and some of the night',\n"
        "                                    'daytime only, closes after dark')),\n"
        "    ('30m / 40m',  'reliable in darkness and at the grey line, flux barely matters'),\n"
        "    ('80m / 160m', 'night only; watch Ap and summer static, not the flux')\n"
        "  ]) AS t\n"
        "  FROM (SELECT f107 AS f FROM default.space_wx_daily\n"
        "        WHERE f107 IS NOT NULL ORDER BY day DESC LIMIT 1)\n"
        ")")

    cycle = ("SELECT toStartOfMonth(day) AS time,\n"
             "       round(avg(f107), 1)    AS \"F10.7 monthly mean\",\n"
             "       round(avg(f107_81), 1) AS \"F10.7 81-day mean\",\n"
             "       round(avg(ssn), 1)     AS \"sunspot number\"\n"
             f"{ext} GROUP BY time ORDER BY time")
    yearly = ("SELECT toString(toYear(day)) AS year,\n"
              "       round(avg(f107))      AS f107_mean,\n"
              "       round(avg(ssn))       AS ssn_mean,\n"
              "       countIf(f107 > 150)   AS days_over_150,\n"
              "       countIf(g_scale >= 1) AS g1plus_days,\n"
              "       countIf(g_scale >= 3) AS g3plus_days,\n"
              "       sum(flares_mx)        AS mx_flares\n"
              f"{ext} GROUP BY year ORDER BY year DESC")
    percentile = ("SELECT round(100 * countIf(f107 <= (SELECT f107 FROM default.space_wx_daily\n"
                  "                                    WHERE f107 IS NOT NULL\n"
                  "                                    ORDER BY day DESC LIMIT 1)) / count()) AS v\n"
                  "FROM default.space_wx_ext WHERE f107 IS NOT NULL")
    # 20 sfu wide: 10 gave 28 buckets and an x axis of overlapping labels.
    flux_hist = ("SELECT concat(toString(intDiv(toUInt32(f107), 20) * 20), '-',\n"
                 "              toString(intDiv(toUInt32(f107), 20) * 20 + 19)) AS flux,\n"
                 "       count() AS days\n"
                 f"{ext} AND f107 IS NOT NULL\n"
                 "GROUP BY flux ORDER BY min(f107)")
    by_month = ("SELECT toMonth(day) AS month_of_year, round(avg(ap), 1) AS avg_ap,\n"
                "       round(avg(kp_max), 2) AS avg_kp_max,\n"
                "       round(100 * countIf(g_scale >= 1) / count(), 1) AS pct_days_g1plus\n"
                f"{ext} GROUP BY month_of_year ORDER BY month_of_year")
    # year as a string, or the bar chart treats it as a measurement and labels
    # the axis "1.99 K".
    g_year = ("SELECT toString(toYear(day)) AS year,\n"
              "       countIf(g_scale = 1) AS G1, countIf(g_scale = 2) AS G2,\n"
              "       countIf(g_scale = 3) AS G3, countIf(g_scale = 4) AS G4,\n"
              "       countIf(g_scale = 5) AS G5\n"
              f"{ext} GROUP BY year ORDER BY year")
    acf = ("SELECT lag_days, r_ap AS \"Ap autocorrelation\",\n"
           "       r_f107 AS \"F10.7 autocorrelation\"\n"
           "FROM default.space_wx_acf ORDER BY lag_days")
    recur = ("SELECT intDiv(ap_27, 10) * 10 AS ap_27_days_ago,\n"
             "       round(avg(ap), 1) AS avg_ap_today,\n"
             "       round(avg(kp_max), 2) AS avg_kp_today, count() AS days\n"
             f"{ext} AND ap IS NOT NULL AND ap_27 IS NOT NULL\n"
             "GROUP BY ap_27_days_ago HAVING days >= 20 ORDER BY ap_27_days_ago")
    worst = ("SELECT day, ap, kp_max, g_scale, round(f107) AS f107, ssn, flares_mx\n"
             f"{ext} AND ap IS NOT NULL ORDER BY ap DESC LIMIT 25")

    panels = [
        row("Conditions right now  -  reads space_wx_daily directly, always live", 0),
        *st,
        note("### What the flux means, band by band\n\n"
             "Read off today's F10.7 on the left. These are the conventional "
             "thresholds, **not a forecast** - geomagnetic activity can close a band "
             "the flux says is wide open, which is what the *Propagation vs Space "
             "Weather* board is for.\n\n"
             "F10.7 is a proxy for the EUV that ionises the F2 layer, so it sets foF2 "
             "and therefore the MUF. It says nothing at all about 40 m and below.",
             0, 5, 8, 7),
        tbl("Band outlook at today's flux", outlook, 8, 5, 16, 7),

        row("The solar cycle, 1994 to now", 12),
        tseries2("F10.7, its 81-day mean, and sunspot number", cycle, 0, 13, 18, 9,
                 ["sunspot number"], unit=SFU, right_color="super-light-yellow",
                 desc="Monthly means. The 81-day mean is the index VOACAP and the ITU "
                      "models take as input. Maxima 2000-02 (cycle 23), 2014 (24) and "
                      "2024 (25); minima 2008-09 and 2018-19."),
        stat("Today's F10.7 against the whole 1994- record", percentile,
             18, 13, 6, 9, unit="percent",
             desc="Percentile of the latest flux reading over every day on "
                  "record. Low numbers near a cycle minimum are normal."),
        tbl("Year by year", yearly, 0, 22, 13, 11, sort="year"),
        bars("How often each flux level occurs (days in range)", flux_hist,
             13, 22, 11, 11, "flux"),

        row("Disturbance climatology", 32),
        note("### Two rules worth knowing\n\n"
             "**Equinox.** Geomagnetic activity peaks near March and September - the "
             "Russell-McPherron effect, the Earth's field lining up with the solar "
             "wind's. Spring and autumn bring both the best upper-band DX and the most "
             "storms.\n\n"
             "**27-day recurrence.** A coronal hole rotates back into view one solar "
             "rotation later. Ap autocorrelation peaks at lag 27 (r = 0.24) against "
             "0.10 at lag 13 - modest, but it is the only genuinely predictive signal "
             "in the geomagnetic record, and the reason \"there was a disturbance 27 "
             "days ago\" is worth checking.",
             0, 33, 7, 9),
        bars("Average Ap by month of year", by_month, 7, 33, 9, 9, "month_of_year"),
        bars("Storm days per year by G level", g_year, 16, 33, 8, 9, "year", stack=True),
        trend("Autocorrelation against lag  -  the 27-day solar rotation", acf,
              0, 42, 12, 8, "lag_days",
              desc="Ap rises again at lag 27: the same coronal hole facing us one "
                   "rotation later. F10.7 carries the same bump on top of its slow "
                   "decay. Computed over the whole archive, not the selected range."),
        bars("Ap today against Ap one rotation (27 days) ago", recur, 12, 42, 12, 8,
             "ap_27_days_ago"),
        tbl("Most disturbed days in range", worst, 0, 50, 24, 10, sort="ap"),
    ]
    return dash("ft8-spacewx", "FT8 - Solar Cycle & Space Weather", panels, [],
                ["ft8", "propagation", "space-weather"],
                time_from="now-5y", time_to="now")


# =====================================================================
# 6.  PROPAGATION vs SPACE WEATHER
#     The join. Thin while one month of spots is loaded; every panel gains
#     resolution as months accumulate.
# =====================================================================
def d_conditions():
    W = f"FROM default.spots_wx WHERE {TF} AND complete"

    st = [
        stat("Whole days in view", f"SELECT uniqExact(d) v {W}", 0, 1, 3, 4),
        stat("F10.7 range",
             "SELECT ifNull(concat(toString(round(min(f107))), ' - ', "
             "toString(round(max(f107)))), 'n/a') v " + W,
             3, 1, 4, 4, unit="string"),
        stat_thresh("Storm days (Kp>=5)", f"SELECT uniqExactIf(d, kp_max >= 5) v {W}",
                    7, 1, 4, 4, THRESH((None, "green"), (1, "orange"))),
        stat_thresh("Flare days (M/X)", f"SELECT uniqExactIf(d, flares_mx > 0) v {W}",
                    11, 1, 4, 4, THRESH((None, "green"), (1, "orange"))),
        stat("Spots / day", f"SELECT round(sum(spots) / uniqExact(d)) v {W}", 15, 1, 4, 4),
        stat("DX >6000 km / day", f"SELECT round(sum(dx6k) / uniqExact(d)) v {W}",
             19, 1, 5, 4),
    ]

    daily = ("SELECT toDateTime(d) AS time, sum(spots) AS spots,\n"
             "       any(f107) AS \"F10.7\", any(ap) AS \"Ap\"\n"
             f"{W} GROUP BY time ORDER BY time")
    muf_ts = ("SELECT toDateTime(d) + hour * 3600 AS time,\n"
              "       mean_mhz AS \"DX mean MHz\", p90_mhz AS \"DX P90 MHz\",\n"
              "       f107 AS \"F10.7\"\n"
              f"FROM default.muf_wx WHERE {TF} AND complete ORDER BY time")

    def cls_grid(col, classes, field):
        """band x condition-class grid, normalised per whole day so a class with
        only a few days behind it still compares with the rest."""
        return ("SELECT band,\n       "
                + ",\n       ".join(
                    f"round(sumIf({col}, {field} = '{c}')"
                    f" / nullIf(uniqExactIf(d, {field} = '{c}'), 0)) AS \"{c}\""
                    for c in classes)
                + f"\n{W}\nGROUP BY band ORDER BY {BAND_ORDER}")

    lag_grid = ("SELECT band,\n       "
                + ",\n       ".join(
                    f"round(sumIf(dx6k, apb = {b}) / nullIf(uniqExactIf(d, apb = {b}), 0))"
                    f" AS \"Ap {b}-{b + 9}\"" for b in (0, 10, 20, 30))
                + ",\n       round(sumIf(dx6k, apb = 40) / nullIf(uniqExactIf(d, apb = 40), 0))"
                  " AS \"Ap 40+\"\n"
                  "FROM (SELECT *, least(intDiv(ap_prev, 10) * 10, 40) AS apb\n"
                  f"      FROM default.spots_wx WHERE {TF} AND complete AND ap_prev IS NOT NULL)\n"
                  f"GROUP BY band ORDER BY {BAND_ORDER}")

    corr_tbl = ("SELECT band, count() AS days,\n"
                "       round(corr(spots, f107), 2)     AS \"spots vs F10.7\",\n"
                "       round(corr(dx6k, f107), 2)      AS \"DX vs F10.7\",\n"
                "       round(corr(median_km, f107), 2) AS \"median km vs F10.7\",\n"
                "       round(corr(rx_zones, f107), 2)  AS \"zones heard vs F10.7\",\n"
                "       round(corr(dx6k, ap), 2)        AS \"DX vs Ap same day\",\n"
                "       round(corr(dx6k, ap_prev), 2)   AS \"DX vs Ap yesterday\"\n"
                f"FROM default.spots_wx WHERE {TF} AND complete\n"
                "  AND f107 IS NOT NULL AND ap IS NOT NULL AND ap_prev IS NOT NULL\n"
                f"GROUP BY band ORDER BY {BAND_ORDER}")

    polar = ("SELECT w.geo_class AS storm_level,\n"
             "       round(100 * sumIf(s.dx3k, s.path_lat >= 60) / nullIf(sum(s.dx3k), 0), 2)\n"
             "         AS \"polar >60 deg, %\",\n"
             "       round(100 * sumIf(s.dx3k, s.path_lat < 30) / nullIf(sum(s.dx3k), 0), 2)\n"
             "         AS \"low <30 deg, %\",\n"
             "       uniqExact(s.d) AS days\n"
             "FROM default.spots_sun AS s\n"
             "INNER JOIN (SELECT day, geo_class FROM default.space_wx_ext) AS w ON w.day = s.d\n"
             f"WHERE $__timeFilter(toDateTime(s.d)) AND s.band IN (${{band:singlequote}})\n"
             "GROUP BY storm_level ORDER BY storm_level")
    polar_band = ("SELECT s.band AS band,\n       "
                  + ",\n       ".join(
                      f"round(100 * sumIf(s.dx3k, w.geo_class = '{c}' AND s.path_lat >= 60)\n"
                      f"             / nullIf(sumIf(s.dx3k, w.geo_class = '{c}'), 0), 2) AS \"{c}\""
                      for c in GEO_CLASSES)
                  + "\nFROM default.spots_sun AS s\n"
                    "INNER JOIN (SELECT day, geo_class FROM default.space_wx_ext) AS w "
                    "ON w.day = s.d\n"
                    f"WHERE $__timeFilter(toDateTime(s.d))\n"
                    f"GROUP BY band ORDER BY {BAND_ORDER}")

    reliability = ("SELECT band,\n       "
                   + hour_cols(lambda i: f"round(100 * uniqExactIf(d, dx6k >= 1000 AND {LH} = {i})"
                                         f" / nullIf(uniqExact(d), 0))")
                   + f"\nFROM default.spots_wx_hourly WHERE {TF} AND complete\n"
                     f"GROUP BY band ORDER BY {BAND_ORDER}")

    # The grids above are per-day averages, which hides how thin a class is. With
    # one month loaded the extreme flux and storm columns can rest on a single day.
    # The union needs wrapping: a bare trailing ORDER BY binds to the last
    # SELECT of a UNION ALL, not to the result.
    class_days = ("SELECT * FROM (\n"
                  "  SELECT concat('flux: ', flux_class) AS condition,\n"
                  "         uniqExact(d) AS whole_days\n"
                  f"  {W} GROUP BY flux_class\n"
                  "  UNION ALL\n"
                  "  SELECT concat('geomagnetic: ', geo_class), uniqExact(d)\n"
                  f"  {W} GROUP BY geo_class\n"
                  ") ORDER BY condition")

    flare = ("SELECT band,\n"
             "       round(avgIf(spots, flares_mx = 0))             AS \"no flares\",\n"
             "       round(avgIf(spots, flares_mx BETWEEN 1 AND 2)) AS \"1-2 M/X\",\n"
             "       round(avgIf(spots, flares_mx >= 3))            AS \"3+ M/X\",\n"
             "       uniqExactIf(d, flares_mx > 0)                  AS flare_days\n"
             f"{W} GROUP BY band ORDER BY {BAND_ORDER}")

    panels = [
        row("Overview", 0),
        *st,
        tseries2("Spots per day, with F10.7 and Ap", daily, 0, 5, 24, 9,
                 ["F10.7", "Ap"],
                 desc="Spot volume is driven as much by how many operators are on air "
                      "as by the ionosphere, so read the shape rather than the level. "
                      "Median path length and DX counts are the cleaner propagation "
                      "measures."),
        tseries2("Where the DX sits in the spectrum, hour by hour", muf_ts, 0, 14, 24, 9,
                 ["F10.7"], unit=MHZ, right_unit=SFU,
                 desc="DX-spot-weighted mean and 90th-percentile frequency of HF "
                      "traffic. A global \"highest band open\" is useless - some sunlit "
                      "part of the planet always has 10 m - but the distribution does "
                      "move, and it follows F10.7 (r = +0.51 over the loaded month)."),

        row("The rules: band against conditions", 23),
        note("### How to read these grids\n\n"
             "Every cell is **per whole day**, so a column with few days behind it is "
             "still on the same scale as the rest. Blank means that condition never "
             "occurred in the selected range. **Read the day-count panel below "
             "first** - with one month loaded the outer columns can rest on a single "
             "day, and a single day is weather, not a rule.\n\n"
             "DX should climb left to right on the flux grids for **15 / 12 / 10 m** "
             "and stay flat for **40 / 80 / 20 m**: flux ionises F2, which is what the "
             "upper bands live on and the lower ones do not. One month already shows "
             "it cleanly - going from fair (90-110) to high (130-150) flux, DX beyond "
             "6000 km per day rises **22x on 12 m**, 3.8x on 10 m and 2.3x on 15 m, "
             "while 40 m, 30 m and 20 m barely move.\n\n"
             "On the geomagnetic grid expect the opposite slope, strongest on the upper "
             "bands and on polar paths.\n\n"
             "One month cannot carry a solar-cycle signal. These grids are built to "
             "sharpen as months accumulate, not to be conclusive today.",
             0, 24, 6, 15),
        heat_tbl("Band x solar flux  -  spots per whole day",
                 cls_grid("spots", FLUX_CLASSES, "flux_class"), 6, 24, 18, 15, "band",
                 desc="Daily spot volume at each flux level."),
        heat_tbl("Band x solar flux  -  DX >6000 km per whole day",
                 cls_grid("dx6k", FLUX_CLASSES, "flux_class"), 0, 34, 12, 15, "band",
                 desc="The same split for long paths only - much less sensitive to how "
                      "busy the band happens to be."),
        heat_tbl("Band x geomagnetic activity  -  DX >6000 km per whole day",
                 cls_grid("dx6k", GEO_CLASSES, "geo_class"), 12, 34, 12, 15, "band",
                 scheme="continuous-RdYlGr",
                 desc="Green = the band keeps working while disturbed, red = it does "
                      "not. Compare along a row, not down a column."),
        heat_tbl("Band x YESTERDAY's Ap  -  DX >6000 km per whole day", lag_grid,
                 0, 44, 12, 15, "band", scheme="continuous-RdYlGr",
                 desc="The negative storm phase runs a day late - the F2 layer is still "
                      "depleted the day after the disturbance. Over the loaded month the "
                      "spectrum's P90 frequency tracks yesterday's Ap at r = -0.52, "
                      "against +0.01 for the same day's."),
        tbl("Per-band correlations over the selected range", corr_tbl, 12, 44, 12, 15),
        tbl("How many whole days sit behind each column above", class_days,
            0, 54, 24, 7, sort="whole_days"),

        row("Polar paths, reliability and flares", 60),
        note("### Polar paths go first\n\n"
             "A path reaching past 60 degrees crosses the auroral oval. As the oval "
             "expands with rising Kp those paths are the first to fail, while "
             "equatorial ones carry on - so the polar share of DX should fall as the "
             "storm level rises.\n\n"
             "Over the loaded month it does: **17.3 % quiet, 14.9 % unsettled, "
             "13.3 % active**, with the low-latitude share rising the other way. The "
             "minor-storm bin breaks the run, but it rests on four days - read the "
             "`days` column before reading anything into the right-hand end.\n\n"
             "`path_lat` is the highest latitude the great-circle route reaches, "
             "midpoint included, so a Europe-Japan path counts as polar even though "
             "both of its ends sit near 50 N.",
             0, 61, 6, 15),
        tbl("DX path latitude mix by storm level  ($band)", polar, 6, 61, 8, 15),
        heat_tbl("Band x storm level  -  polar share of DX, %", polar_band,
                 14, 61, 10, 15, "band", scheme="continuous-RdYlGr", unit="percent",
                 desc="Share of each band's >3000 km spots running past 60 degrees "
                      "latitude, by storm level."),
        heat_tbl("Band x local hour  -  share of days with real DX, %", reliability,
                 0, 70, 24, 15, "band", unit="percent",
                 desc="On what fraction of whole days did this band carry at least 1000 "
                      "spots beyond 6000 km in this hour? The empirical equivalent of a "
                      "VOACAP reliability figure, and the honest answer to \"is it worth "
                      "calling CQ now\". Needs several months before it settles."),
        tbl("Average spots per day: flare days against quiet days", flare,
            0, 79, 24, 8),
    ]
    return dash("ft8-conditions", "FT8 - Propagation vs Space Weather", panels,
                [v_band(multi=True), v_tz()],
                ["ft8", "propagation", "space-weather"])


# =====================================================================
# 7.  DAY / NIGHT / GREY LINE
#     Built on spots_sun - the solar elevation at both ends of every path.
# =====================================================================
def d_greyline():
    SRC = f"FROM default.spots_sun WHERE {TF}"
    SRCB = f"{SRC} AND band IN (${{band:singlequote}})"
    # (tx_sun, rx_sun) -> the words an operator actually uses.
    CLS = ("multiIf(tx_sun = 0 OR rx_sun = 0, 'grey line',"
           " tx_sun = 1 AND rx_sun = 1, 'day-day',"
           " tx_sun = -1 AND rx_sun = -1, 'night-night',"
           " 'day-night')")
    NAMES = ["day-day", "grey line", "day-night", "night-night"]
    LATS = [(0, "0-14"), (15, "15-29"), (30, "30-44"), (45, "45-59"),
            (60, "60-74"), (75, "75-90")]

    st = [
        stat("Spots in view", f"SELECT sum(spots) v {SRCB}", 0, 1, 4, 4),
        stat("Day-day share",
             f"SELECT round(100 * sumIf(spots, tx_sun = 1 AND rx_sun = 1) / sum(spots)) v {SRCB}",
             4, 1, 4, 4, unit="percent"),
        stat("Night-night share",
             f"SELECT round(100 * sumIf(spots, tx_sun = -1 AND rx_sun = -1) / sum(spots)) v {SRCB}",
             8, 1, 4, 4, unit="percent"),
        stat("Grey-line share",
             f"SELECT round(100 * sumIf(spots, tx_sun = 0 OR rx_sun = 0) / sum(spots)) v {SRCB}",
             12, 1, 4, 4, unit="percent"),
        stat("Polar (>60 deg) share of DX",
             f"SELECT round(100 * sumIf(dx3k, path_lat >= 60) / nullIf(sum(dx3k), 0), 1) v {SRCB}",
             16, 1, 4, 4, unit="percent", decimals=1),
        stat("Cross-equator share of DX",
             f"SELECT round(100 * sumIf(dx3k, xeq = 1) / nullIf(sum(dx3k), 0), 1) v {SRCB}",
             20, 1, 4, 4, unit="percent", decimals=1),
    ]

    def share_grid(col):
        return ("SELECT band,\n       "
                + ",\n       ".join(
                    f"round(100 * sumIf({col}, {CLS} = '{c}') / nullIf(sum({col}), 0), 1)"
                    f" AS \"{c}\"" for c in NAMES)
                + f"\n{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")

    def q_grid(state_col, agg):
        return ("SELECT band,\n       "
                + ",\n       ".join(
                    f"round(quantilesTDigestWeightedMergeIf(0.5)({state_col}, {CLS} = '{c}')[1]{agg})"
                    f" AS \"{c}\"" for c in NAMES)
                + f"\n{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")

    lat_grid = ("SELECT band,\n       "
                + ",\n       ".join(
                    f"sumIf(spots, path_lat = {v}) AS \"{lbl} deg\"" for v, lbl in LATS)
                + f"\n{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")
    lat_km = ("SELECT band,\n       "
              + ",\n       ".join(
                  f"round(quantilesTDigestWeightedMergeIf(0.5)(dist_q, path_lat = {v})[1] / 1000)"
                  f" AS \"{lbl} deg\"" for v, lbl in LATS)
              + f"\n{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")

    hourly = (f"SELECT {LH} AS hour,\n"
              "       sumIf(spots, tx_sun = 1)  AS \"TX in daylight\",\n"
              "       sumIf(spots, tx_sun = 0)  AS \"TX at grey line\",\n"
              "       sumIf(spots, tx_sun = -1) AS \"TX in darkness\"\n"
              f"{SRCB} GROUP BY hour ORDER BY hour")
    grey_hour = ("SELECT band,\n       "
                 + hour_cols(lambda i: "round(100 * sumIf(spots, "
                                       f"{LH} = {i} AND (tx_sun = 0 OR rx_sun = 0))"
                                       f" / nullIf(sumIf(spots, {LH} = {i}), 0), 1)")
                 + f"\n{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")
    grey_km = ("SELECT band,\n"
               "       round(quantilesTDigestWeightedMergeIf(0.5)(dist_q,\n"
               "             tx_sun = 0 OR rx_sun = 0)[1] / 1000) AS \"grey line\",\n"
               "       round(quantilesTDigestWeightedMergeIf(0.5)(dist_q,\n"
               "             tx_sun = -1 AND rx_sun = -1)[1] / 1000) AS \"night-night\",\n"
               "       round(quantilesTDigestWeightedMergeIf(0.5)(dist_q,\n"
               "             tx_sun = 1 AND rx_sun = 1)[1] / 1000) AS \"day-day\",\n"
               "       round(100 * sumIf(spots, tx_sun = 0 OR rx_sun = 0)\n"
               "             / nullIf(sum(spots), 0), 1) AS \"grey share, %\"\n"
               f"{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")
    xeq_hour = ("SELECT band,\n       "
                + hour_cols(lambda i: f"round(100 * sumIf(dx3k, {LH} = {i} AND xeq = 1)"
                                      f" / nullIf(sumIf(dx3k, {LH} = {i}), 0), 1)")
                + f"\n{SRC}\nGROUP BY band ORDER BY {BAND_ORDER}")

    panels = [
        row("How lit is the path  ($band)", 0),
        *st,
        note("### The axis the other boards do not have\n\n"
             "Every spot is classified by the sun's elevation at **both ends** at the "
             "moment it was heard: above +6 deg is day, below -6 deg is night, and the "
             "band between is the grey line - roughly 40 minutes either side of sunrise "
             "and sunset. The geometry is computed per spot from its own timestamp and "
             "both grid squares, not from the hour.\n\n"
             "This is what separates *when a band is busy* from *what a band is*. "
             "Across the loaded month the TX-in-darkness share falls monotonically from "
             "**65 % on 160 m to 40 % on 6 m**, and day-day rises from **19 % to 48 %**: "
             "low bands are night bands and high bands are day bands, measured rather "
             "than assumed.\n\n"
             "Shares are of each band's own traffic, so compare **along a row**. "
             "Operator habit is baked in too - most people are on air in their own "
             "evening - so a night bias of a few points is the floor, not a finding.",
             0, 5, 8, 15),
        heat_tbl("Band x path illumination  -  share of the band's spots, %",
                 share_grid("spots"), 8, 5, 16, 15, "band", unit="percent",
                 desc="Rows add up to about 100 %."),
        heat_tbl("Band x path illumination  -  DX >3000 km share, %",
                 share_grid("dx3k"), 0, 16, 8, 15, "band", unit="percent",
                 desc="Conditioning on distance pulls every band towards darkness, so "
                      "the contrast here is weaker than on the all-spots grid above. "
                      "That is the physics, not a flaw - long paths need low "
                      "absorption, whatever the band."),
        heat_tbl("Band x path illumination  -  median path length (km)",
                 q_grid("dist_q", " / 1000"), 8, 16, 8, 15, "band",
                 scheme="continuous-BlPu", unit=KM),
        heat_tbl("Band x path illumination  -  median SNR (dB)",
                 q_grid("snr_q", ", 1"), 16, 16, 8, 15, "band",
                 scheme="continuous-RdYlGr", unit="dB"),

        row("Grey line and the terminator", 25),
        note("### Grey line: the gain is reach, not volume\n\n"
             "Along the terminator the D layer has decayed but the F layer has not, so "
             "a path through it meets far less absorption, for a short window either "
             "side of local sunrise and sunset.\n\n"
             "The **share of spots** at the grey line - 10 to 19 % by band - is about "
             "what the geometry hands you for nothing: a +/-6 deg window at either end "
             "of a path covers roughly that much of the day. No volume excess here.\n\n"
             "The **median path length** is where it shows. Over the loaded month the "
             "grey line beats *both* daylight and darkness on every band, usually by "
             "about two to one: 40 m runs **2752 km** at the grey line against 1336 "
             "day-day and 1372 night-night, 30 m **4193** against 1790 and 1863.\n\n"
             "**One caveat.** Part of that gap is geometry rather than physics: for "
             "one end to sit at its terminator while the other is anywhere, the two "
             "have to be further apart in longitude than a typical day-day or "
             "night-night pair. `day-night` is the extreme case - it *forces* nearly "
             "opposite longitudes, which is why its medians run past 8000 km and its "
             "SNR is the worst on the board. The grey-line class is far less "
             "constrained, but it is still not a controlled comparison.",
             0, 26, 6, 15),
        bars("TX sun state by local hour  ($band)", hourly, 6, 26, 18, 15, "hour",
             stack=True),
        heat_tbl("Band x local hour  -  grey-line share of spots, %", grey_hour,
                 0, 35, 24, 15, "band", unit="percent",
                 desc="Two bright columns per row, at local dawn and dusk, are the "
                      "grey-line signature."),
        tbl("Grey line against darkness and daylight, by band", grey_km, 0, 44, 12, 15),
        note("### Reading the table\n\n"
             "`grey line` beating `day-day` on median km is expected on every band. "
             "`grey line` beating **`night-night`** is the stronger claim, and the one "
             "that would justify the folklore - on the low bands the terminator is "
             "supposed to beat deep darkness, not merely daylight.\n\n"
             "Treat a difference of a few hundred km as noise: the grey-line class is "
             "a much smaller sample than the other two, and path mix differs between "
             "them.",
             12, 44, 12, 15),

        row("Path geography", 53),
        heat_tbl("Band x highest path latitude  -  spots", lat_grid, 0, 54, 12, 15, "band",
                 desc="The highest latitude the great-circle route reaches, midpoint "
                      "included. The 60-74 and 75-90 columns are the trans-polar paths."),
        heat_tbl("Band x highest path latitude  -  median km", lat_km, 12, 54, 12, 15,
                 "band", scheme="continuous-BlPu", unit=KM),
        heat_tbl("Band x local hour  -  cross-equator share of DX, %", xeq_hour,
                 0, 63, 24, 15, "band", unit="percent",
                 desc="Inter-hemisphere paths. On 10 m and 6 m a late-afternoon "
                      "concentration is trans-equatorial propagation, which runs well "
                      "above the F2 MUF any model would predict."),
    ]
    return dash("ft8-greyline", "FT8 - Day / Night / Grey Line", panels,
                [v_band(multi=True), v_tz()], ["ft8", "propagation", "terminator"])


# =====================================================================
# 8.  MONTH OVER MONTH
#     Normalised per whole day throughout - months differ in length and the
#     first and last day of an import are partial.
# =====================================================================
def d_months():
    M = "FROM default.spots_monthly"

    st = [
        stat("Months loaded", f"SELECT uniqExact(month) v {M}", 0, 1, 4, 4),
        stat("Whole days", "SELECT countIf(complete) v FROM default.spots_days",
             4, 1, 4, 4),
        stat("Partial days (left out of per-day figures)",
             "SELECT countIf(NOT complete) v FROM default.spots_days", 8, 1, 6, 4),
        stat("Spots total", f"SELECT sum(spots) v {M}", 14, 1, 5, 4),
        stat("Bands", f"SELECT uniqExact(band) v {M}", 19, 1, 5, 4),
    ]

    def month_grid(col):
        """One column per loaded month, one row per band."""
        return ("SELECT band,\n       "
                + ",\n       ".join(
                    f"anyIf({col}, month = '{m}') AS \"{m[:7]}\"" for m in MONTHS)
                + f"\n{M}\nGROUP BY band ORDER BY {BAND_ORDER}")

    per_month = ("SELECT formatDateTime(month, '%Y-%m') AS month, band,\n"
                 "       spots_per_day, dx6k_per_day, median_km, p90_km, max_km,\n"
                 "       median_snr, rx_zones_day, whole_days, days\n"
                 f"{M} ORDER BY month DESC, {BAND_ORDER}")

    ab = ("SELECT band,\n"
          "       round(anyIf(spots_per_day, mm = '${mA}')) AS \"${mA}\",\n"
          "       round(anyIf(spots_per_day, mm = '${mB}')) AS \"${mB}\"\n"
          "FROM (SELECT *, formatDateTime(month, '%Y-%m') AS mm FROM default.spots_monthly)\n"
          f"GROUP BY band ORDER BY {BAND_ORDER}")
    ab_delta = ("SELECT band,\n"
                "       round(anyIf(spots_per_day, mm = '${mA}')) AS \"${mA} spots/day\",\n"
                "       round(anyIf(spots_per_day, mm = '${mB}')) AS \"${mB} spots/day\",\n"
                "       round(100 * (anyIf(spots_per_day, mm = '${mB}')\n"
                "                    - anyIf(spots_per_day, mm = '${mA}'))\n"
                "             / nullIf(anyIf(spots_per_day, mm = '${mA}'), 0), 1)\n"
                "         AS \"spots change, %\",\n"
                "       round(anyIf(median_km, mm = '${mA}')) AS \"${mA} median km\",\n"
                "       round(anyIf(median_km, mm = '${mB}')) AS \"${mB} median km\",\n"
                "       round(anyIf(median_km, mm = '${mB}')\n"
                "             - anyIf(median_km, mm = '${mA}')) AS \"km change\",\n"
                "       round(anyIf(dx6k_per_day, mm = '${mA}')) AS \"${mA} DX/day\",\n"
                "       round(anyIf(dx6k_per_day, mm = '${mB}')) AS \"${mB} DX/day\",\n"
                "       round(anyIf(rx_zones_day, mm = '${mA}'), 1) AS \"${mA} zones/day\",\n"
                "       round(anyIf(rx_zones_day, mm = '${mB}'), 1) AS \"${mB} zones/day\"\n"
                "FROM (SELECT *, formatDateTime(month, '%Y-%m') AS mm FROM default.spots_monthly)\n"
                f"GROUP BY band ORDER BY {BAND_ORDER}")

    def hour_grid(var):
        return ("SELECT band,\n       "
                + hour_cols(lambda i: f"round(sumIf(spots, {LH} = {i})"
                                      " / nullIf(uniqExact(d), 0))")
                + "\nFROM default.spots_wx_hourly\n"
                  "WHERE complete\n"
                  f"  AND formatDateTime(toStartOfMonth(d), '%Y-%m') = '${{{var}}}'\n"
                  f"GROUP BY band ORDER BY {BAND_ORDER}")

    hour_diff = ("SELECT band,\n       "
                 + ",\n       ".join(
                     f"round(sumIf(spots, {LH} = {i} AND mm = '${{mB}}')"
                     f" / nullIf(uniqExactIf(d, mm = '${{mB}}'), 0)\n"
                     f"             - sumIf(spots, {LH} = {i} AND mm = '${{mA}}')"
                     f" / nullIf(uniqExactIf(d, mm = '${{mA}}'), 0)) AS \"{i:02d}\""
                     for i in range(24))
                 + "\nFROM (SELECT *, formatDateTime(toStartOfMonth(d), '%Y-%m') AS mm\n"
                   "      FROM default.spots_wx_hourly WHERE complete)\n"
                   f"GROUP BY band ORDER BY {BAND_ORDER}")

    dom = ("SELECT band,\n       "
           + ",\n       ".join(
               f"round(sumIf(spots, toDayOfMonth(d) = {n})) AS \"{n:02d}\""
               for n in range(1, 32))
           + "\nFROM default.spots_wx\n"
             "WHERE complete\n"
             "  AND formatDateTime(toStartOfMonth(d), '%Y-%m') = '${mB}'\n"
             f"GROUP BY band ORDER BY {BAND_ORDER}")

    wx_month = ("SELECT formatDateTime(toStartOfMonth(day), '%Y-%m') AS month,\n"
                "       round(avg(f107)) AS f107_mean, round(avg(ssn)) AS ssn_mean,\n"
                "       round(avg(ap), 1) AS ap_mean, max(kp_max) AS kp_peak,\n"
                "       countIf(g_scale >= 1) AS g1plus_days,\n"
                "       sum(flares_mx) AS mx_flares\n"
                "FROM default.space_wx_ext\n"
                "WHERE toStartOfMonth(day) IN (SELECT DISTINCT month FROM default.spots_monthly)\n"
                "GROUP BY month ORDER BY month DESC")

    panels = [
        row("What is loaded", 0),
        *st,
        note("### Comparing months honestly\n\n"
             "Every figure here is **per whole day**. Months differ in length, and the "
             "first and last day of an import cover only part of a day - comparing raw "
             "totals would read those as dead days.\n\n"
             f"{PARTIAL_NOTE}\n\n"
             "Spot *volume* also tracks how many operators were on air, which is both "
             "seasonal and growing. For propagation itself prefer **median km**, **DX "
             "per day** and **zones heard per day**, none of which scale with "
             "participation.",
             0, 5, 8, 10),
        tbl("Month x band summary", per_month, 8, 5, 16, 10, sort="month"),

        row("Band against month", 15),
        heat_tbl("Band x month  -  spots per whole day", month_grid("spots_per_day"),
                 0, 16, 8, 15, "band"),
        heat_tbl("Band x month  -  DX >6000 km per whole day",
                 month_grid("dx6k_per_day"), 8, 16, 8, 15, "band"),
        heat_tbl("Band x month  -  median path length (km)", month_grid("median_km"),
                 16, 16, 8, 15, "band", scheme="continuous-BlPu", unit=KM),
        heat_tbl("Band x month  -  P90 path length (km)", month_grid("p90_km"),
                 0, 25, 8, 15, "band", scheme="continuous-BlPu", unit=KM),
        heat_tbl("Band x month  -  median SNR (dB)", month_grid("median_snr"),
                 8, 25, 8, 15, "band", scheme="continuous-RdYlGr", unit="dB"),
        heat_tbl("Band x month  -  RX zones heard on an average day",
                 month_grid("rx_zones_day"), 16, 25, 8, 15, "band",
                 desc="Distinct ITU zones heard per whole day - the reach measure that "
                      "does not scale with how busy the band is."),

        row("Month A against month B", 34),
        bars("Spots per whole day  -  $mA against $mB", ab, 0, 35, 12, 15, "band"),
        tbl("$mA against $mB, band by band", ab_delta, 12, 35, 12, 15),
        heat_tbl("$mA  -  band x local hour, spots per whole day", hour_grid("mA"),
                 0, 44, 24, 15, "band"),
        heat_tbl("$mB  -  band x local hour, spots per whole day", hour_grid("mB"),
                 0, 53, 24, 15, "band"),
        heat_tbl("$mB minus $mA  -  change in spots per whole day, by local hour",
                 hour_diff, 0, 62, 24, 15, "band", scheme="continuous-RdYlGr",
                 desc="Green = the later month is busier in that hour. A band shifting "
                      "its opening window earlier or later with the season shows up as "
                      "a red/green pair sliding along the row."),

        row("Inside one month, and the weather it had", 71),
        heat_tbl("$mB  -  band x day of month, spots", dom, 0, 72, 24, 15, "band",
                 desc="Whole days only, so a blank column is a partial day rather than "
                      "a dead one. Bright cells on the upper bands are the big "
                      "openings - cross-check them against the storm and flare columns "
                      "below."),
        tbl("Space weather for the loaded months", wx_month, 0, 81, 24, 8, sort="month"),
    ]
    return dash("ft8-months", "FT8 - Month over Month", panels,
                [v_month("mA", "Month A", -2), v_month("mB", "Month B", -1), v_tz()],
                ["ft8", "propagation", "compare"])


# ------------------------------------------------------------------ main ------
if __name__ == "__main__":
    folders = graf("GET", "/api/folders")
    m = [f for f in folders if f["title"] == FOLDER]
    FOLDER_UID = m[0]["uid"] if m else graf("POST", "/api/folders", {"title": FOLDER})["uid"]
    globals()["FOLDER_UID"] = FOLDER_UID
    print(f"folder: {FOLDER_UID}")

    dates = [r for r in ch(
        "SELECT toString(d) FROM default.spots_day_hour GROUP BY d ORDER BY d FORMAT TSV"
    ).split("\n") if r]
    print(f"{len(dates)} day columns: {dates[0]} .. {dates[-1]}")

    MONTHS = [r for r in ch(
        "SELECT DISTINCT toString(month) FROM default.spots_monthly ORDER BY month FORMAT TSV"
    ).split("\n") if r]
    globals()["MONTHS"] = MONTHS
    print(f"months: {', '.join(m[:7] for m in MONTHS)}")

    # The dumps are months old by the time they are imported, so a "now-90d"
    # default renders every board empty and reads as a broken datasource. Pin the
    # default range to the data, padded by a day at each end.
    TIME_FROM = f"{dates[0]}T00:00:00.000Z"
    TIME_TO = f"{dates[-1]}T23:59:59.000Z"
    globals()["TIME_FROM"], globals()["TIME_TO"] = TIME_FROM, TIME_TO
    print(f"default range: {TIME_FROM} .. {TIME_TO}")

    # Sentence for the month-comparison board's note, so it describes the data
    # that is actually loaded rather than a hard-coded example.
    part = [r.split("\t") for r in ch(
        "SELECT toString(d), toString(hours) FROM default.spots_days "
        "WHERE NOT complete ORDER BY d FORMAT TSV").split("\n") if r]
    globals()["PARTIAL_NOTE"] = (
        "Right now " + ", ".join(f"**{d}** covers only {h} h" for d, h in part)
        + " - those days are excluded from every per-day figure."
    ) if part else "Right now every loaded day is whole."

    # drop the previous-generation dashboards
    for old in ("ft8-overview", "ft8-zonepair", "ft8-geo", "ft8-bands"):
        try:
            graf("DELETE", f"/api/dashboards/uid/{old}")
            print(f"removed old {old}")
        except urllib.error.HTTPError:
            pass

    builders = (lambda: d_openings(dates), d_band, d_path, lambda: d_map(dates),
                d_spacewx, d_conditions, d_greyline, d_months)
    for build in builders:
        d = build()
        res = graf("POST", "/api/dashboards/db", d)
        print(f"  {res['status']:8}  {res['url']}")
    print("done")
