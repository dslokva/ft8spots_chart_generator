"""
Run every panel query in the FT8 dashboards against ClickHouse and report.

There is no grafana-image-renderer installed, so this is how a panel gets
verified: fetch the dashboards back out of Grafana, substitute the Grafana
macros and template variables the way the datasource plugin would, execute each
query, and report the ones that error or come back empty.

    py grafana/check_panels.py                 # all FT8 dashboards
    py grafana/check_panels.py ft8-conditions  # one, by uid
    py grafana/check_panels.py -v              # print the first row of each

Exit status is non-zero if any query errored, so it is usable as a smoke test
after `build_dashboards.py`. An *empty* result is reported but not fatal: some
panels are legitimately empty until more months are loaded.
"""
import base64
import concurrent.futures as cf
import json
import re
import sys
import time
import urllib.error
import urllib.request

GRAFANA = "http://localhost:3000"
GRAF_USER, GRAF_PWD = "admin", "1q2w3e$R"
CH_URL = "http://localhost:8123/"
CH_USER, CH_PWD = "default", "1q2w3e$R"

# Panels within a dashboard are checked concurrently - independent read-only
# queries, which is also how Grafana itself loads a board.
WORKERS = 8
# A panel slower than this is worth knowing about: it is what makes a board
# feel stuck when someone opens it.
SLOW_SECONDS = 3.0

# What the template variables resolve to while checking. These mirror the
# defaults set in build_dashboards.py; the point is to exercise the SQL, so one
# representative value per variable is enough.
VARS = {
    "tz": "0",
    "dxcol": "dx6k",
    "zoneA": "27",
    "zoneB": "28",
    "minspots": "500",
    "band": "20m",
    "mA": "",          # filled from the data below
    "mB": "",
}


def _auth(user, pwd):
    return "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()


def graf(path):
    req = urllib.request.Request(GRAFANA + path)
    req.add_header("Authorization", _auth(GRAF_USER, GRAF_PWD))
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def ch(sql, timeout=300):
    req = urllib.request.Request(CH_URL, data=sql.encode(), method="POST")
    req.add_header("Authorization", _auth(CH_USER, CH_PWD))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, r.read().decode()
    except urllib.error.HTTPError as e:
        return False, e.read().decode()


def resolve(sql, t_from, t_to):
    """Apply the substitutions grafana-clickhouse-datasource would apply."""
    # $__timeFilter(expr) / $__timeFilter( expr ) -> a BETWEEN over the range
    sql = re.sub(
        r"\$__timeFilter\(\s*([^()]*(?:\([^()]*\)[^()]*)*)\)",
        lambda m: f"({m.group(1).strip()} BETWEEN toDateTime('{t_from}') "
                  f"AND toDateTime('{t_to}'))",
        sql)
    # ${band:singlequote} with a multi-value variable expands to a quoted list
    sql = sql.replace("${band:singlequote}", f"'{VARS['band']}'")
    for name, val in VARS.items():
        sql = sql.replace("${" + name + "}", val)
        sql = re.sub(r"\$" + name + r"\b", val, sql)
    return sql


def panels_of(dash):
    """Flatten the panel tree - panels nested inside collapsed rows included."""
    for p in dash.get("panels", []):
        yield p
        for inner in p.get("panels", []):
            yield inner


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    verbose = "-v" in sys.argv

    # Month variables come from the data, like the dashboards' own pickers.
    ok, out = ch("SELECT DISTINCT toString(month) FROM default.spots_monthly "
                 "ORDER BY month FORMAT TSV")
    months = [m[:7] for m in out.split("\n") if m] if ok else []
    if months:
        VARS["mA"], VARS["mB"] = months[0], months[-1]
    print(f"months: {months}")

    uids = args or [d["uid"] for d in graf("/api/search?limit=100")
                    if d.get("type") == "dash-db" and d["uid"].startswith("ft8-")]

    n_ok = n_empty = n_err = 0
    slow = []
    for uid in uids:
        dash = graf(f"/api/dashboards/uid/{uid}")["dashboard"]
        t = dash.get("time", {})
        t_from = (t.get("from", "")[:19].replace("T", " ") or "2000-01-01 00:00:00")
        t_to = (t.get("to", "")[:19].replace("T", " ") or "2100-01-01 00:00:00")
        if t_from.startswith("now") or t_to.startswith("now"):
            # Relative range: the space-weather board uses now-5y. Resolve it
            # wide enough that nothing is filtered out by accident.
            t_from, t_to = "1994-01-01 00:00:00", "2100-01-01 00:00:00"
        print(f"\n=== {uid}  [{t_from} .. {t_to}] ===", flush=True)

        jobs = [((p.get("title") or p.get("type"))[:62], resolve(raw, t_from, t_to))
                for p in panels_of(dash)
                for tgt in p.get("targets", [])
                for raw in [tgt.get("rawSql")] if raw]

        # Grafana fires a dashboard's panels concurrently too, so this is both
        # much faster than one at a time and closer to what the server actually
        # sees when someone opens the board.
        def timed(job):
            title, sql = job
            t0 = time.monotonic()
            good, out = ch(sql + "\nFORMAT TSVWithNames")
            return title, sql, good, out, time.monotonic() - t0

        with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            done = list(pool.map(timed, jobs))   # map keeps the authored order

        for title, sql, good, out, dt in done:
            mark = f"{dt:5.1f}s"
            if dt >= SLOW_SECONDS:
                slow.append((dt, uid, title))
            if not good:
                n_err += 1
                msg = out.strip().split("\n")[0][:150]
                print(f"  FAIL  {mark}  {title}\n          {msg}")
                print("        " + " ".join(sql.split())[:220])
            else:
                rows = [r for r in out.split("\n") if r][1:]
                if rows:
                    n_ok += 1
                    print(f"  ok    {mark}  {title}  ({len(rows)} rows)")
                    if verbose:
                        print(f"          {rows[0][:200]}")
                else:
                    n_empty += 1
                    print(f"  EMPTY {mark}  {title}")

    if slow:
        print(f"\nslowest panels (>= {SLOW_SECONDS}s) - these are what make a board "
              f"feel stuck when it opens:")
        for dt, uid, title in sorted(slow, reverse=True)[:10]:
            print(f"  {dt:6.1f}s  {uid:<16} {title}")

    print(f"\n{n_ok} ok, {n_empty} empty, {n_err} failed")
    return 1 if n_err else 0


if __name__ == "__main__":
    sys.exit(main())
