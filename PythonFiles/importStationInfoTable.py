"""
stationInfo dump  ->  main.ft8_stationinfo_<year>  in a single pass.

Replaces the two manual steps that used to be needed after every PSKReporter
snapshot:

    1. restore stationInfo-yearto-*.sql.bz2 into main.stationinfo
    2. INSERT INTO main.ft8_stationinfo_2026 (...)
       SELECT id, callsign, dxcc_id, LEFT(locator, 6), lastseen, 0
       FROM main.stationinfo
       WHERE locator IS NOT NULL AND dxcc_id IS NOT NULL

Loading the full dump first costs an extra ~45M-row table and a second full
scan to produce a table ~15x smaller. Here the bz2 is decompressed on several
C threads, the INSERT statements are parsed in a process pool, and only the
six columns that survive the WHERE clause are written straight to the target
table. The staging table is never created.

Usage:
    python importStationInfoTable.py                        # default dump, upsert
    python importStationInfoTable.py --mode rebuild         # truncate first
    python importStationInfoTable.py --file D:/x.sql.bz2 --table main.ft8_stationinfo_2025
    python importStationInfoTable.py --dry-run              # parse only, no writes
"""

import os
import re
import sys
import time
import queue
import argparse
import threading
import multiprocessing
from datetime import timedelta
from concurrent.futures import ProcessPoolExecutor

import mysql.connector
from mysql.connector import Error as MySQLError
import indexed_bzip2 as ibz2

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DUMP_FILE  = "E:/PSKReporterLocal/stationInfo-yearto-2026-12-01.sql.bz2"
MYSQL_CFG  = dict(host='localhost', database='main', user='root',
                  password='1q2w3e$R', charset='utf8mb4')

# Tuning. Decompression is the floor here: the parse pool keeps up with it at
# these settings on this 16-core box, and the writers idle between batches.
PARSE_WORKERS   = min(8, os.cpu_count() or 4)
DECOMP_THREADS  = max(2, (os.cpu_count() or 4) // 2)
WRITER_THREADS  = 4
READ_CHUNK      = 32 << 20     # decompressed bytes handed to one parse worker
IN_FLIGHT       = PARSE_WORKERS + 2   # chunks allowed in the parse pool at once
ROWS_PER_INSERT = 20_000       # rows per multi-row INSERT (~1 MB statement)
DEADLOCK_RETRIES = 5           # concurrent upserts can deadlock on InnoDB

# The progress bar uses box-drawing characters; a bare Windows console is
# cp1251 here and would raise UnicodeEncodeError on them.
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except (AttributeError, OSError):
    pass


# ---------------------------------------------------------------------------
# Dump parsing
# ---------------------------------------------------------------------------
#
# The source rows cannot be split on commas: decoderSoftware, antennaInformation
# and rigInformation are free text and routinely contain them. So every column is
# matched explicitly, which also means a match is proof that the row is well
# formed — the captured groups are complete MySQL literals and can be pasted into
# the INSERT below as they are, still carrying mysqldump's own escaping.
#
# The column list is NOT hardcoded. PSKReporter changes it between snapshots:
# the 2024-09 dump has 16 columns, the 2026-12 dump has 17 (rigInformation was
# added). A fixed pattern silently matches nothing on the other one, so the
# layout is read from the CREATE TABLE block that mysqldump writes at the head
# of every dump, and the row pattern is generated from it.

_STR = r"(?:'[^'\\]*(?:\\.[^'\\]*)*'|NULL)"   # unrolled: linear, no backtracking
_NUM = r"(?:-?[0-9][0-9.eE+-]*|NULL)"

_NUMERIC_TYPES = {'int', 'tinyint', 'smallint', 'mediumint', 'bigint', 'double',
                  'float', 'decimal', 'numeric', 'bit', 'year', 'bool', 'boolean'}

# Columns this import needs, in the order build_statement() writes them.
WANTED = ('id', 'callsign', 'dxcc_id', 'locator', 'lastseen')

INSERT_RE = re.compile(r"INSERT\s+(?:IGNORE\s+)?INTO\s+`([^`]+)`\s+VALUES\s*", re.I)

SOURCE_TABLE = "stationinfo"      # compared case-insensitively

CREATE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`stationInfo`\s*\((.*?)\n\)",
    re.S | re.I)
# A column line starts with a backtick; PRIMARY KEY / KEY / UNIQUE KEY lines
# start with a letter, so anchoring on the backtick skips the index block.
COLDEF_RE = re.compile(r"^\s*`([^`]+)`\s+([A-Za-z]+)", re.M)


def read_dump_columns(dump_file: str, probe_bytes: int = 256 << 10):
    """
    Pull the stationInfo column list out of the dump's own CREATE TABLE block.

    Returns [(name, type), ...] in declaration order. Only the head of the file
    is decompressed — the DDL is written before the first INSERT.
    """
    import bz2
    with bz2.open(dump_file, 'rt', encoding='utf-8', errors='replace') as fh:
        head = fh.read(probe_bytes)

    block = CREATE_RE.search(head)
    if block is None:
        raise ValueError(
            f"no `CREATE TABLE `stationInfo`` block in the first "
            f"{probe_bytes >> 10} KB of {dump_file} — is this a stationInfo dump?")

    columns = COLDEF_RE.findall(block.group(1))
    if not columns:
        raise ValueError(f"could not read any column definitions from {dump_file}")

    missing = [c for c in WANTED if c not in {n.lower() for n, _ in columns}]
    if missing:
        raise ValueError(f"{dump_file} has no column(s) {', '.join(missing)}; "
                         f"found: {', '.join(n for n, _ in columns)}")
    return columns


def build_row_re(columns):
    """
    Generate the per-row pattern for a given column layout.

    Every column is matched so the pattern spans exactly one complete row, but
    only the five in WANTED are captured. Returns (compiled pattern, group
    numbers in WANTED order).
    """
    wanted_at = {name: i for i, name in enumerate(WANTED)}
    groups = [0] * len(WANTED)
    parts = [r"\("]
    next_group = 0

    for i, (name, coltype) in enumerate(columns):
        base = _NUM if coltype.lower() in _NUMERIC_TYPES else _STR
        slot = wanted_at.get(name.lower())
        if slot is None:
            parts.append(base)
        else:
            next_group += 1
            groups[slot] = next_group
            parts.append(f"({base})")
        parts.append(',' if i < len(columns) - 1 else r"\)")

    return re.compile(''.join(parts)), tuple(groups)


# Set per process by init_parse_worker(); parsing runs in a pool because it is
# pure Python and threads would just serialise on the GIL.
_ROW_RE = None
_GROUPS = None


def init_parse_worker(pattern: str, groups: tuple):
    global _ROW_RE, _GROUPS
    _ROW_RE = re.compile(pattern)
    _GROUPS = groups

_UNESCAPE = {'0': '\0', 'b': '\b', 'n': '\n', 'r': '\r', 't': '\t',
             'Z': '\x1a', "'": "'", '"': '"', '\\': '\\', '%': '\\%', '_': '\\_'}


def _grid_literal(locator_literal: str) -> str:
    """
    LEFT(locator, 6) on a MySQL string literal, returned as a literal.

    Grid squares are alphanumeric, so the fast path is a plain slice. A locator
    carrying a backslash escape would make byte offsets lie about character
    offsets, so that case is unescaped and re-escaped properly.
    """
    inner = locator_literal[1:-1]
    if '\\' not in inner:
        return f"'{inner[:6]}'"

    out, i, n = [], 0, len(inner)
    while i < n:
        ch = inner[i]
        if ch == '\\' and i + 1 < n:
            out.append(_UNESCAPE.get(inner[i + 1], inner[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    plain = ''.join(out)[:6].replace('\\', '\\\\').replace("'", "\\'")
    return f"'{plain}'"


def parse_chunk(chunk: bytes):
    """
    Turn a slice of the decompressed dump (always whole lines) into ready-made
    INSERT value lists.

    Returns (blobs, seen, kept, no_locator, no_dxcc, no_callsign, gaps, foreign)
    where blobs is a list of (values_bytes, row_count) pairs holding at most
    ROWS_PER_INSERT rows each, and `gaps` counts bytes the row pattern could not
    account for — any non-zero value means the generated row pattern stopped
    matching the dump and rows were dropped.
    """
    row_re, groups = _ROW_RE, _GROUPS
    rows: list = []
    blobs: list = []
    ap = rows.append
    seen = kept = no_locator = no_dxcc = no_callsign = gaps = foreign = 0

    for line in chunk.decode().splitlines():
        head = INSERT_RE.match(line)
        if head is None:
            continue
        if head.group(1).lower() != SOURCE_TABLE:
            foreign += 1
            continue

        pos = head.end()
        for m in row_re.finditer(line, pos):
            if m.start() != pos:
                gaps += m.start() - pos
            pos = m.end() + 1          # step over the ',' or the trailing ';'
            seen += 1

            station_id, callsign, dxcc_id, locator, lastseen = m.group(*groups)
            # Same filter as the old WHERE clause, plus callsign: the target
            # column is NOT NULL and the server runs STRICT_TRANS_TABLES, so a
            # station without one would abort the whole batch.
            if locator == 'NULL':
                no_locator += 1
                continue
            if dxcc_id == 'NULL':
                no_dxcc += 1
                continue
            if callsign == 'NULL':
                no_callsign += 1
                continue

            ap(f"({station_id},{callsign},{dxcc_id},"
               f"{_grid_literal(locator)},{lastseen},0)")
            kept += 1

            if len(rows) == ROWS_PER_INSERT:
                blobs.append((','.join(rows).encode(), len(rows)))
                rows.clear()
                ap = rows.append

        # pos now sits just past the ';'. Anything else is unparsed tail.
        if pos < len(line):
            gaps += len(line) - pos

    if rows:
        blobs.append((','.join(rows).encode(), len(rows)))

    return blobs, seen, kept, no_locator, no_dxcc, no_callsign, gaps, foreign


# ---------------------------------------------------------------------------
# Progress / status
# ---------------------------------------------------------------------------

class ImportStatus:
    """
    Live status line plus the end-of-run report.

    Percentage comes from the compressed read position, which is the only
    cheap total available: the decompressed size of a bz2 is unknown until
    the whole index is built.
    """

    def __init__(self, label: str, compressed_total: int, interval: float = 0.5):
        self.label = label
        self.compressed_total = compressed_total
        self.compressed_done = 0
        self.decompressed = 0
        self.seen = 0
        self.kept = 0
        self.written = 0
        self.no_locator = 0
        self.no_dxcc = 0
        self.no_callsign = 0
        self.gaps = 0
        self.foreign = 0
        self._start = time.monotonic()
        self._last = 0.0
        self._interval = interval

    def add_parsed(self, result):
        _, seen, kept, no_loc, no_dxcc, no_call, gaps, foreign = result
        self.seen += seen
        self.kept += kept
        self.no_locator += no_loc
        self.no_dxcc += no_dxcc
        self.no_callsign += no_call
        self.gaps += gaps
        self.foreign += foreign

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._start

    @property
    def rate(self) -> float:
        e = self.elapsed
        return self.seen / e if e > 0 else 0.0

    def tick(self, force: bool = False):
        now = time.monotonic()
        if not force and (now - self._last) < self._interval:
            return
        self._last = now

        pct = (self.compressed_done / self.compressed_total
               if self.compressed_total else 0.0)
        bar_w = 30
        filled = int(bar_w * pct)
        bar = '█' * filled + '░' * (bar_w - filled)
        eta = (str(timedelta(seconds=int(self.elapsed * (1 - pct) / pct)))
               if pct > 0.001 else '?')
        print(f"\r  [{bar}] {pct*100:5.1f}%  "
              f"read {self.seen:,}  kept {self.kept:,}  written {self.written:,}  "
              f"{self.rate:,.0f} rows/s  ETA {eta}   ",
              end='', flush=True)

    def report(self, mode: str, table: str, before: dict, after: dict):
        el = str(timedelta(seconds=int(self.elapsed)))
        skipped = self.no_locator + self.no_dxcc + self.no_callsign
        print(f"\n\n{'=' * 68}")
        print(f"  Import finished in   {el}   (mode: {mode})")
        print(f"  Target table         {table}")
        print(f"  Decompressed         {self.decompressed / 1024**3:.2f} GB")
        print(f"  {'-' * 64}")
        pct_kept = f"   ({self.kept / self.seen * 100:.1f}%)" if self.seen else ""
        print(f"  Rows in dump         {self.seen:,}")
        print(f"  Rows kept            {self.kept:,}{pct_kept}")
        print(f"  Rows written         {self.written:,}")
        print(f"  Skipped              {skipped:,}")
        print(f"    no locator         {self.no_locator:,}")
        print(f"    no dxcc_id         {self.no_dxcc:,}")
        print(f"    no callsign        {self.no_callsign:,}")
        print(f"  Throughput           {self.rate:,.0f} rows/s read, "
              f"{self.written / self.elapsed if self.elapsed else 0:,.0f} rows/s written")
        print(f"  {'-' * 64}")
        print(f"  Table rows           {before['rows']:,}  ->  {after['rows']:,}"
              f"   ({after['rows'] - before['rows']:+,})")
        print(f"  ituZone resolved     {before['zoned']:,}  ->  {after['zoned']:,}")
        print(f"  ituZone pending      {before['pending']:,}  ->  {after['pending']:,}"
              f"   (run dbZoneFiller.py)")
        print(f"  lastseen range       {after['seen_min']}  ..  {after['seen_max']}")
        if self.foreign:
            print(f"  NOTE: ignored {self.foreign} INSERT line(s) for other tables")
        if self.gaps:
            print(f"  WARNING: {self.gaps:,} unparsed byte(s) — the dump layout may "
                  f"have changed, rows were LOST")
        print(f"{'=' * 68}")


# ---------------------------------------------------------------------------
# MySQL
# ---------------------------------------------------------------------------

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    `id`       int NOT NULL AUTO_INCREMENT,
    `callsign` varchar(24) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NOT NULL,
    `dxcc_id`  int NOT NULL,
    `grid`     varchar(10) NOT NULL,
    `lastseen` date DEFAULT NULL,
    `ituZone`  int DEFAULT NULL,
    PRIMARY KEY (`id`),
    KEY `ft8_stationinfo_callsign_IDX` (`callsign`) USING BTREE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""


def connect():
    return mysql.connector.connect(**MYSQL_CFG)


def build_statement(table: str, mode: str, values: bytes) -> bytes:
    """
    Assemble one complete INSERT around a pre-rendered VALUES body.

    rebuild — the table was just truncated, so a plain INSERT is enough and is
              the fastest path.
    upsert  — the dump is a full snapshot that overlaps what is already stored,
              so re-inserting would collide on the primary key and every column
              is refreshed instead. ituZone is the one that must not be
              clobbered: dbZoneFiller.py spends a long time filling it, and the
              answer only changes when the grid does. Assignments are applied
              left to right, so `grid` still holds the stored value while
              ituZone is evaluated, and is overwritten on the next line.
    """
    cols = (f"INSERT INTO {table} "
            "(`id`,`callsign`,`dxcc_id`,`grid`,`lastseen`,`ituZone`) VALUES ").encode()
    if mode == 'rebuild':
        return cols + values

    bare = table.split('.')[-1]
    tail = (
        " AS new ON DUPLICATE KEY UPDATE "
        "`callsign`=new.`callsign`,"
        "`dxcc_id`=new.`dxcc_id`,"
        "`lastseen`=new.`lastseen`,"
        f"`ituZone`=IF(`{bare}`.`grid`=new.`grid`,`{bare}`.`ituZone`,0),"
        "`grid`=new.`grid`"
    ).encode()
    return cols + values + tail


def table_stats(conn, table: str) -> dict:
    cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*), SUM(ituZone > 0), SUM(ituZone = 0 OR ituZone IS NULL), "
                f"MIN(lastseen), MAX(lastseen) FROM {table}")
    rows, zoned, pending, seen_min, seen_max = cur.fetchone()
    cur.close()
    return dict(rows=rows or 0, zoned=int(zoned or 0), pending=int(pending or 0),
                seen_min=seen_min, seen_max=seen_max)


def writer_worker(write_q: queue.Queue, table: str, mode: str,
                  status: ImportStatus, lock: threading.Lock, errors: list):
    """Drain VALUES bodies from the queue and execute them against MySQL."""
    conn = cur = None
    try:
        conn = connect()
        conn.autocommit = True
        cur = conn.cursor()
        while True:
            item = write_q.get()
            if item is None:
                break
            values, n = item
            stmt = build_statement(table, mode, values)
            for attempt in range(1, DEADLOCK_RETRIES + 1):
                try:
                    cur.execute(stmt)
                    with lock:
                        status.written += n
                    break
                except MySQLError as exc:
                    # 1213 deadlock, 1205 lock wait timeout — the batch did not
                    # apply, so replaying it is safe.
                    if exc.errno in (1213, 1205) and attempt < DEADLOCK_RETRIES:
                        time.sleep(0.1 * attempt)
                        continue
                    errors.append(exc)
                    break
    except Exception as exc:
        errors.append(exc)
        # keep draining so the producer does not block on a full queue
        while write_q.get() is not None:
            pass
    finally:
        if cur is not None:
            cur.close()
        if conn is not None and conn.is_connected():
            conn.close()


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def run_import(dump_file: str, table: str, mode: str, dry_run: bool) -> int:
    if not os.path.isfile(dump_file):
        raise FileNotFoundError(dump_file)

    compressed_size = os.path.getsize(dump_file)

    # Read the layout out of the dump before touching the database — a dump
    # whose schema cannot be understood should fail here, not halfway through.
    columns = read_dump_columns(dump_file)
    row_pattern, groups = build_row_re(columns)

    conn = connect()
    print(f"Connected to MySQL {conn.get_server_info()}")
    setup = conn.cursor()
    setup.execute(TABLE_DDL.format(table=table))
    setup.close()
    conn.commit()

    before = table_stats(conn, table)
    print(f"\nSource dump    {dump_file}  ({compressed_size / 1024**2:.0f} MB compressed)")
    print(f"Dump schema    {len(columns)} columns, reading "
          f"{', '.join(WANTED)} (group {', '.join(str(g) for g in groups)})")
    print(f"Target table   {table}  "
          f"({before['rows']:,} rows, {before['pending']:,} awaiting ituZone)")
    print(f"Mode           {mode}{'  [DRY RUN — nothing is written]' if dry_run else ''}")
    print(f"Workers        {PARSE_WORKERS} parse / {WRITER_THREADS} writer / "
          f"{DECOMP_THREADS} decompress\n")

    if mode == 'rebuild' and not dry_run:
        trunc = conn.cursor()
        trunc.execute(f"TRUNCATE TABLE {table}")
        trunc.close()
        print(f"Truncated {table} — {before['rows']:,} row(s) removed, "
              f"all ituZone values will need recomputing.\n")

    status = ImportStatus(table, compressed_size)
    errors: list = []
    lock = threading.Lock()

    write_q: queue.Queue = queue.Queue(maxsize=WRITER_THREADS * 4)
    writers = []
    if not dry_run:
        writers = [threading.Thread(target=writer_worker,
                                    args=(write_q, table, mode, status, lock, errors),
                                    daemon=True)
                   for _ in range(WRITER_THREADS)]
        for t in writers:
            t.start()

    pending: list = []

    def drain(fut):
        result = fut.result()
        status.add_parsed(result)
        if not dry_run:
            for blob in result[0]:
                write_q.put(blob)

    try:
        with ProcessPoolExecutor(max_workers=PARSE_WORKERS,
                                 initializer=init_parse_worker,
                                 initargs=(row_pattern.pattern, groups)) as pool:
            buf = b''
            with ibz2.open(dump_file, parallelization=DECOMP_THREADS) as fin:
                while True:
                    block = fin.read(READ_CHUNK)
                    if not block:
                        break
                    status.decompressed += len(block)
                    # tell_compressed() is a bit offset into the .bz2 stream. It
                    # drops back to 0 once the last block has been consumed, so
                    # clamp it upwards or the bar resets to 0% on the final read.
                    status.compressed_done = max(status.compressed_done,
                                                 fin.tell_compressed() // 8)
                    buf += block
                    nl = buf.rfind(b'\n')
                    if nl < 0:
                        continue
                    chunk, buf = buf[:nl + 1], buf[nl + 1:]
                    pending.append(pool.submit(parse_chunk, chunk))

                    # Collect whatever is already finished. Without this the
                    # counters only move when the in-flight cap is hit, which
                    # leaves the status line reading "0 rows" for the first
                    # READ_CHUNK * IN_FLIGHT bytes of a run.
                    while pending and pending[0].done():
                        drain(pending.pop(0))

                    # Hard cap: the decompressor is faster than the parse pool
                    # on this box, so without backpressure it runs ahead and
                    # the queued chunks pile up in memory.
                    while len(pending) >= IN_FLIGHT:
                        drain(pending.pop(0))

                    status.tick()

            for fut in pending:
                drain(fut)
                status.tick()
    finally:
        for _ in writers:
            write_q.put(None)
        for t in writers:
            t.join()

    status.compressed_done = compressed_size
    status.tick(force=True)

    after = before if dry_run else table_stats(conn, table)
    status.report(mode, table, before, after)
    conn.close()

    if errors:
        print(f"\n{len(errors)} database error(s) during import; first one:")
        raise errors[0]
    return 0 if status.gaps == 0 else 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def default_table_for(dump_file: str) -> str:
    """ft8_stationinfo_<year> taken from the dump name, e.g. ...-2026-12-01 -> 2026."""
    m = re.search(r"(\d{4})-\d{2}-\d{2}", os.path.basename(dump_file))
    year = m.group(1) if m else time.strftime('%Y')
    return f"main.ft8_stationinfo_{year}"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--file', default=DUMP_FILE, help="stationInfo .sql.bz2 dump")
    p.add_argument('--table', default=None,
                   help="target table (default: derived from the dump's year)")
    p.add_argument('--mode', choices=('upsert', 'rebuild'), default='upsert',
                   help="upsert: refresh in place, keep ituZone where the grid is "
                        "unchanged (default). rebuild: truncate first, every "
                        "ituZone has to be recomputed")
    p.add_argument('--dry-run', action='store_true',
                   help="parse and report, write nothing")
    args = p.parse_args(argv)

    table = args.table or default_table_for(args.file)
    started = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f"stationInfo import started at {started}")

    try:
        return run_import(args.file, table, args.mode, args.dry_run)
    except KeyboardInterrupt:
        print("\n\nInterrupted. Batches already sent are committed; rerun in "
              "upsert mode to finish.")
        return 130
    except (MySQLError, FileNotFoundError) as exc:
        print(f"\nImport failed: {exc}")
        return 1


if __name__ == '__main__':
    multiprocessing.freeze_support()
    sys.exit(main())
