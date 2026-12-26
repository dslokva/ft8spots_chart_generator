import os
import sys
import time
import queue
import base64
import threading
import http.client
import urllib.parse
import multiprocessing
from functools import wraps
from datetime import datetime, timedelta, timezone
from concurrent.futures import ProcessPoolExecutor

import mysql.connector
import maidenhead as mh
import indexed_bzip2 as ibz2
from clickhouse_driver import Client

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DUMP_DIR     = "D:/PSKReporterLocal"
CH_HOST      = "127.0.0.1"
CH_PORT_TCP  = 9000
CH_PORT_HTTP = 8123
CH_USER      = "default"
CH_PASSWORD  = "1q2w3e$R"
CH_DB        = "default"

MYSQL_CFG     = dict(host='localhost', database='main', user='root', password='1q2w3e$R')
STATION_TABLE = "main.ft8_stationinfo_2026"

# Tuning. Defaults measured on this 16-core box against report-2026-08-06.sql.bz2:
# 8 parse workers / 6 upload threads gave the best wall time; going wider spends
# more on inter-process copying than it wins back in parsing.
PARSE_WORKERS  = min(8, os.cpu_count() or 4)
UPLOAD_THREADS = 6
DECOMP_THREADS = max(2, (os.cpu_count() or 4) // 2)
READ_CHUNK     = 32 << 20      # decompressed bytes handed to one parse worker
CSV_BATCH      = 500_000       # rows per insert when re-uploading an existing CSV

# Writing the intermediate CSV costs roughly 8 GB of disk writes per dump file.
# It only buys the ability to re-upload without re-decompressing, which matters
# much less now that decompression is parallel. Flip to True if you want it.
WRITE_CSV_CHECKPOINT = False

COLUMNS       = "utc,band,zone1,zone2,grid1,grid2,lat1,lon1,lat2,lon2,cnt,snr"
CSV_HEADER    = COLUMNS + "\n"
INSERT_PREFIX = "INSERT INTO `report` VALUES ("

workDir = os.path.dirname(os.path.realpath(__file__))

# The progress output uses box-drawing and arrow characters. A bare Windows
# console is cp1251 here and would raise UnicodeEncodeError on them, so pin
# stdout to UTF-8 and never let a progress line kill a long-running import.
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except (AttributeError, OSError):
    pass


def spots_table_name(reportSuffix: str) -> str:
    return f"spots_sum_grid_ll_{reportSuffix[:7].replace('-', '_')}"


def benchmark(method):
    @wraps(method)
    def timed(*args, **kw):
        ts = time.monotonic()
        result = method(*args, **kw)
        te = time.monotonic()
        print(f'{method.__name__}: {te - ts:2.3f} sec.')
        return result
    return timed


class Progress:
    """
    Time-throttled progress printer for long-running pipeline steps.
    Each printed line is self-contained and prefixed with a label, so
    output from concurrent threads stays readable when lines interleave.
    """

    def __init__(self, label: str, total: int = 0, interval: float = 2.0):
        self.label     = label
        self.total     = total
        self.count     = 0
        self._start    = time.monotonic()
        self._last     = 0.0
        self._interval = interval

    def update(self, n: int = 1):
        self.count += n

    @property
    def _elapsed(self) -> float:
        return time.monotonic() - self._start

    @property
    def _rate(self) -> float:
        e = self._elapsed
        return self.count / e if e > 0 else 0.0

    def tick(self, extra: str = '', force: bool = False):
        now = time.monotonic()
        if not force and (now - self._last) < self._interval:
            return
        self._last = now
        self._print(extra)

    def _print(self, extra: str = ''):
        rate = self._rate
        if self.total > 0:
            pct   = self.count / self.total
            bw    = 28
            bar   = '█' * int(bw * pct) + '░' * (bw - int(bw * pct))
            eta_s = str(timedelta(seconds=int((self.total - self.count) / rate))) if rate > 0 else '?'
            print(f"  {self.label}  [{bar}] {pct*100:5.1f}%  "
                  f"{self.count:,}/{self.total:,}  {rate:,.0f}/s  ETA {eta_s}{extra}")
        else:
            elapsed_s = str(timedelta(seconds=int(self._elapsed)))
            print(f"  {self.label}  {self.count:,}  {rate:,.0f}/s  elapsed {elapsed_s}{extra}")

    def finish(self, extra: str = ''):
        elapsed_s = str(timedelta(seconds=int(self._elapsed)))
        rate      = self._rate
        if self.total > 0:
            print(f"  {self.label}  done: {self.count:,}/{self.total:,} in {elapsed_s}  ({rate:,.0f}/s){extra}")
        else:
            print(f"  {self.label}  done: {self.count:,} in {elapsed_s}  ({rate:,.0f}/s){extra}")


# ---------------------------------------------------------------------------
# Station zone lookup tables
# ---------------------------------------------------------------------------
#
# The hot loop used to do, for every spot row: two dict lookups returning
# (ituZone, grid) tuples, two mh.to_location() calls and four float->str
# conversions. Grid and lat/lon depend only on the station, and the 2.6M
# stations collapse to ~175k distinct (zone, grid) pairs, so all of that is
# precomputed once here. The loop is left with two int lookups and some
# string concatenation.
#
# Layout:
#   id2combo[station_id] -> combo index (int), missing => unknown station
#   zone_str[i]   = "14"            (ituZone, already stringified)
#   grid_str[i]   = "KO85kv"
#   latlon_str[i] = "55.9583,37.5"  (both coords, preformatted)
#
# Two stations share a combo index exactly when they share both zone AND grid,
# so comparing combo indices reproduces the old `zone1 == zone2` tuple
# comparison bit for bit.


@benchmark
def getStationZonesInfo():
    connection = connectToMySQLDB('main')
    cursor = connection.cursor()
    cursor.execute(f"select id, ituZone, grid FROM {STATION_TABLE} WHERE ituZone != 0;")
    rows = cursor.fetchall()
    cursor.close()
    connection.close()

    combos: dict = {}
    zone_str, grid_str, latlon_str = [], [], []
    id2combo: dict = {}
    unusable = 0

    for station_id, zone, grid in rows:
        key = (zone, grid)
        idx = combos.get(key)
        if idx is None:
            try:
                lat, lon = mh.to_location(grid)
            except ValueError:
                # Malformed locator (e.g. odd length). This used to raise
                # mid-file and abort the whole import; now the station is
                # dropped once, and the count is reported below.
                unusable += 1
                continue
            idx = len(zone_str)
            combos[key] = idx
            zone_str.append(str(zone))
            grid_str.append(grid)
            latlon_str.append(f"{lat},{lon}")
        id2combo[station_id] = idx

    print(f"Zone tables: {len(id2combo):,} stations, {len(zone_str):,} distinct "
          f"(zone, grid) combos, {unusable} unusable grid(s)")
    return id2combo, zone_str, grid_str, latlon_str


# ---------------------------------------------------------------------------
# Parse workers
# ---------------------------------------------------------------------------
# Parsing is pure Python, so it runs in separate processes — threads would be
# serialised by the GIL and gain nothing.

_ID2COMBO = _ZONE_STR = _GRID_STR = _LATLON_STR = None


def _init_parse_worker(id2combo, zone_str, grid_str, latlon_str):
    global _ID2COMBO, _ZONE_STR, _GRID_STR, _LATLON_STR
    _ID2COMBO, _ZONE_STR, _GRID_STR, _LATLON_STR = id2combo, zone_str, grid_str, latlon_str


def _parse_chunk(chunk: bytes):
    """
    Turn a slice of the decompressed dump (always whole lines) into a block of
    CSV bytes ready to be POSTed to ClickHouse.

    Returns (csv_bytes, row_count, malformed_count).
    """
    get  = _ID2COMBO.get
    zone, grid, latlon = _ZONE_STR, _GRID_STR, _LATLON_STR
    plen = len(INSERT_PREFIX)
    out  = []
    ap   = out.append
    malformed = 0

    for line in chunk.decode().splitlines():
        if not line.startswith(INSERT_PREFIX):
            continue
        # strip the "INSERT INTO ... VALUES (" head and the trailing ");"
        for record in line[plen:-2].split('),('):
            fields = record.split(',')
            if len(fields) != 15:
                malformed += 1
                continue
            if fields[4] != "'FT8'":
                continue
            c1 = get(int(fields[1]), -1)
            if c1 < 0:
                continue
            c2 = get(int(fields[2]), -1)
            if c2 < 0 or c1 == c2:
                continue
            snr = fields[7]
            ap(f"{fields[9]},{fields[14][1:-1]},{zone[c1]},{zone[c2]},"
               f"{grid[c1]},{grid[c2]},{latlon[c1]},{latlon[c2]},1,"
               f"{'0' if snr == 'NULL' else snr}\n")

    return ''.join(out).encode(), len(out), malformed


# ---------------------------------------------------------------------------
# ClickHouse
# ---------------------------------------------------------------------------

_CH_AUTH = base64.b64encode(f"{CH_USER}:{CH_PASSWORD}".encode()).decode()


class ClickHouseHTTP:
    """
    Minimal HTTP client with a persistent connection. One instance per thread.

    The native driver serialises every row in Python before sending it. POSTing
    a preformatted CSV block instead hands that work to the server, and leaves
    the upload thread parked in a socket write (GIL released) while the parse
    workers keep going.
    """

    def __init__(self):
        self.conn = None

    def _connect(self):
        if self.conn is None:
            self.conn = http.client.HTTPConnection(CH_HOST, CH_PORT_HTTP, timeout=600)

    def execute(self, sql: str, body: bytes = None) -> bytes:
        for attempt in (1, 2):
            try:
                self._connect()
                self.conn.request(
                    'POST',
                    '/?query=' + urllib.parse.quote(sql),
                    body=body,
                    headers={'Authorization': 'Basic ' + _CH_AUTH,
                             'Content-Length': str(len(body) if body else 0)},
                )
                resp = self.conn.getresponse()
                data = resp.read()
                if resp.status != 200:
                    raise RuntimeError(
                        f"ClickHouse HTTP {resp.status}: {data[:500].decode(errors='replace')}")
                return data
            except (http.client.HTTPException, OSError):
                # stale keep-alive connection — drop it and retry once
                self.close()
                if attempt == 2:
                    raise
        return b''

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def connectToClickHouseDB():
    try:
        client = Client(host=CH_HOST, port=CH_PORT_TCP, user=CH_USER,
                        password=CH_PASSWORD, database=CH_DB)
        server_version = client.execute('SELECT version()')
        print("Connected to Clickhouse Server, version: {}".format(server_version[0][0]))
        return client
    except Exception as e:
        print("Error while connecting to Clickhouse", e)


def connectToMySQLDB(schemaName):
    try:
        connection = mysql.connector.connect(**dict(MYSQL_CFG, database=schemaName))
        if connection.is_connected():
            print("Connected to MySQL Server, version: {}".format(connection.get_server_info()))
            return connection
    except Exception as e:
        print("Error while connecting to MySQL", e)


def determineUTCminMax(reportSuffix, clickhouseClient):
    utcMin = 0
    utcMax = 0
    tableSuffix = reportSuffix[:7].replace("-", "_")
    result = clickhouseClient.execute(
        f'SELECT min(utc) AS minUTC, max(utc) AS maxUTC FROM spots_{tableSuffix}')

    if result and len(result[0]) == 2:
        utcMin = datetime.fromtimestamp(result[0][0], timezone.utc)
        utcMax = datetime.fromtimestamp(result[0][1], timezone.utc)

    print(f"UTC from table spots_{tableSuffix}, min: {utcMin}, max: {utcMax}")
    return utcMin, utcMax


def count_csv_rows(path: str) -> int:
    """Fast data-row count for large CSV files. Reads in 4 MB chunks, excludes header."""
    count = 0
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b''):
            count += chunk.count(b'\n')
    return max(0, count - 1)


def ensure_table_snr_column(table_name, clickhouseClient):
    """Add snr Int32 column to existing tables that predate the SNR change."""
    columns = clickhouseClient.execute(
        f"SELECT name FROM system.columns WHERE database='{CH_DB}' AND table='{table_name}'"
    )
    existing = {row[0] for row in columns}
    if 'snr' not in existing:
        clickhouseClient.execute(
            f'ALTER TABLE {CH_DB}.`{table_name}` ADD COLUMN `snr` Int32 DEFAULT 0')
        print(f"Added snr column to {table_name}")
    if 'cnt' in existing:
        col_type = clickhouseClient.execute(
            f"SELECT type FROM system.columns WHERE database='{CH_DB}' "
            f"AND table='{table_name}' AND name='cnt'"
        )
        if col_type and col_type[0][0] == 'UInt8':
            clickhouseClient.execute(
                f'ALTER TABLE {CH_DB}.`{table_name}` MODIFY COLUMN `cnt` UInt32')
            print(f"Upgraded cnt UInt8→UInt32 in {table_name}")


def create_spots_table(table_name, clickhouseClient):
    clickhouseClient.execute(
        f'CREATE TABLE IF NOT EXISTS {CH_DB}.{table_name}'
        '(`utc` Int32, `band` String, `zone1` Int32, `zone2` Int32, '
        '`grid1` String, `grid2` String, '
        '`lat1` Float64, `lon1` Float64, `lat2` Float64, `lon2` Float64, '
        '`cnt` UInt32, `snr` Int32) '
        'ENGINE = SummingMergeTree '
        'ORDER BY (utc, band, zone1, zone2, grid1, grid2, lat1, lon1, lat2, lon2) '
        'PARTITION BY toYYYYMMDD(toDateTime(utc)) '
        'PRIMARY KEY (utc, band, zone1, zone2, grid1, grid2, lat1, lon1, lat2, lon2);'
    )
    ensure_table_snr_column(table_name, clickhouseClient)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def _upload_worker(upload_q: queue.Queue, table_name: str, errors: list):
    """Drain CSV blocks from the queue and POST them to ClickHouse."""
    ch  = ClickHouseHTTP()
    sql = f'INSERT INTO {CH_DB}.{table_name} ({COLUMNS}) FORMAT CSV'
    try:
        while True:
            body = upload_q.get()
            if body is None:
                break
            if body:
                try:
                    ch.execute(sql, body)
                except Exception as exc:
                    errors.append(exc)
    finally:
        ch.close()


def _csv_writer_worker(write_q: queue.Queue, path: str, errors: list):
    """Optional checkpoint writer — only started when WRITE_CSV_CHECKPOINT is on."""
    try:
        with open(path, 'wb') as fp:
            fp.write(CSV_HEADER.encode())
            while True:
                body = write_q.get()
                if body is None:
                    break
                fp.write(body)
    except Exception as exc:
        errors.append(exc)
        # keep draining so the producer does not block on a full queue
        while write_q.get() is not None:
            pass


def _upload_existing_csv(csv_path, table_name, reportSuffix):
    """Re-upload a CSV checkpoint produced by an earlier run."""
    print(f"[{reportSuffix}] CSV checkpoint found, uploading directly.")
    total_rows = count_csv_rows(csv_path)
    print(f"[{reportSuffix}] Uploading {total_rows:,} rows → ClickHouse")
    progress = Progress(f"[{reportSuffix}] →CH", total=total_rows)

    ch  = ClickHouseHTTP()
    sql = f'INSERT INTO {CH_DB}.{table_name} ({COLUMNS}) FORMAT CSV'
    try:
        with open(csv_path, 'rb') as f:
            f.readline()                       # skip header
            pending, rows = [], 0
            for line in f:
                pending.append(line)
                rows += 1
                if rows == CSV_BATCH:
                    ch.execute(sql, b''.join(pending))
                    progress.update(rows)
                    progress.tick()
                    pending, rows = [], 0
            if pending:
                ch.execute(sql, b''.join(pending))
                progress.update(rows)
    finally:
        ch.close()
    progress.finish()


@benchmark
def process_report_dump_file(reportSuffix, zone_tables, clickhouseClient):
    """
    bz2 dump → ClickHouse in a single pass.

      * indexed_bzip2 decompresses on several C threads (GIL released)
      * newline-aligned chunks fan out to a process pool that does the parsing
      * finished CSV blocks fan out to upload threads that POST them

    All three stages run concurrently, so wall time is roughly the slowest
    single stage rather than the sum of the three.
    """
    if not clickhouseClient:
        print("No valid Clickhouse client")
        return

    bz2_path   = f"{DUMP_DIR}/report-{reportSuffix}.sql.bz2"
    csv_path   = f"{DUMP_DIR}/spots-sum-grid-ll-{reportSuffix}.csv"
    table_name = spots_table_name(reportSuffix)

    create_spots_table(table_name, clickhouseClient)

    if os.path.isfile(csv_path):
        _upload_existing_csv(csv_path, table_name, reportSuffix)
        return

    if not os.path.isfile(bz2_path):
        raise FileNotFoundError(bz2_path)

    file_size = os.path.getsize(bz2_path)
    print(f"[{reportSuffix}] Decompressing {file_size / 1024**2:.1f} MB  →  {table_name}")

    errors: list = []
    upload_q: queue.Queue = queue.Queue(maxsize=UPLOAD_THREADS * 2)
    uploaders = [threading.Thread(target=_upload_worker,
                                  args=(upload_q, table_name, errors), daemon=True)
                 for _ in range(UPLOAD_THREADS)]
    for t in uploaders:
        t.start()

    write_q = None
    writer  = None
    if WRITE_CSV_CHECKPOINT:
        write_q = queue.Queue(maxsize=8)
        writer  = threading.Thread(target=_csv_writer_worker,
                                   args=(write_q, csv_path, errors), daemon=True)
        writer.start()

    progress  = Progress(f"[{reportSuffix}] rows")
    malformed = 0
    pending: list = []

    def drain(fut):
        nonlocal malformed
        csv_bytes, n_rows, n_bad = fut.result()
        malformed += n_bad
        progress.update(n_rows)
        if csv_bytes:
            upload_q.put(csv_bytes)
            if write_q is not None:
                write_q.put(csv_bytes)

    try:
        with ProcessPoolExecutor(max_workers=PARSE_WORKERS,
                                 initializer=_init_parse_worker,
                                 initargs=zone_tables) as pool:
            buf = b''
            with ibz2.open(bz2_path, parallelization=DECOMP_THREADS) as fin:
                while True:
                    block = fin.read(READ_CHUNK)
                    if not block:
                        break
                    buf += block
                    nl = buf.rfind(b'\n')
                    if nl < 0:
                        continue
                    chunk, buf = buf[:nl + 1], buf[nl + 1:]
                    pending.append(pool.submit(_parse_chunk, chunk))

                    # Keep at most 2 chunks in flight per worker so the
                    # decompressor cannot run ahead and exhaust memory.
                    while len(pending) >= PARSE_WORKERS * 2:
                        drain(pending.pop(0))
                        progress.tick()

            for fut in pending:
                drain(fut)
    finally:
        for _ in uploaders:
            upload_q.put(None)
        for t in uploaders:
            t.join()
        if writer is not None:
            write_q.put(None)
            writer.join()

    progress.finish()
    if malformed:
        print(f"[{reportSuffix}] WARNING: skipped {malformed:,} malformed record(s)")
    if errors:
        raise errors[0]


# @benchmark
# def aggregate_15min_data(reportSuffix, clickhouseClient):
#     minDT, maxDT = determineUTCminMax(reportSuffix, clickhouseClient)
#
#     fetchDateStep1 = minDT.replace(hour=minDT.time().hour, minute=0, second=0, microsecond=0)
#     fetchDateStep2 = fetchDateStep1 + timedelta(minutes=15)
#
#     # make suitable array for min/max dates in selected range from DB
#     counts = []
#     while fetchDateStep2 <= maxDT:
#         counts.append([fetchDateStep1.strftime('%Y-%m-%d'),
#                        fetchDateStep1.timestamp(), fetchDateStep2.timestamp()])
#         fetchDateStep1 = fetchDateStep2
#         fetchDateStep2 = fetchDateStep1 + timedelta(minutes=15)
#
#     counts.append([fetchDateStep1.strftime('%Y-%m-%d'),
#                    fetchDateStep1.timestamp(), maxDT.timestamp()])
#
#     list_bands = ['10m', '12m', '15m', '17m', '20m', '30m', '40m', '60m', '80m', '160m']


def processReportFiles(zone_tables):
    # reportSuffix = ["2023-01-01", "2023-01-04", "2023-01-06", "2023-01-08", "2023-01-11"]
    # reportSuffix = ["2023-02-02", "2023-02-04", "2023-02-07", "2023-02-08", "2023-02-10"]
    # reportSuffix = ["2024-07-02", "2024-07-03"]
    # reportSuffix = ["2024-08-13"]
    reportSuffix = ["2026-08-01"]

    # One file at a time: a single file already keeps every core busy
    # (PARSE_WORKERS processes plus the decompressor's own threads), so running
    # files concurrently only adds memory pressure and ClickHouse merge load.
    client = connectToClickHouseDB()
    if not client:
        return

    print(f"\n=== Processing {len(reportSuffix)} file(s), "
          f"{PARSE_WORKERS} parse workers / {UPLOAD_THREADS} upload threads ===")

    for report in reportSuffix:
        try:
            process_report_dump_file(report, zone_tables, client)
            print(f"[{report}] done")
        except Exception as exc:
            print(f"[{report}] FAILED: {exc}")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        startDT = datetime.now()
        print("CSV import program started at: " + str(startDT))

        zone_tables = getStationZonesInfo()

        if len(zone_tables[0]) > 0:
            processReportFiles(zone_tables)
        else:
            print('Error - station zone table is empty')

        print(f"CSV import program ended at: {str(datetime.now())}, "
              f"total time spent: {str(datetime.now() - startDT)}")
    except Exception as e:
        print("Processing error: ", e)
