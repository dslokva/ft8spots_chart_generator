"""
One entry point for the Grafana side of the project.

Wraps build_rollups.py, build_dashboards.py and check_panels.py so the usual
jobs are one command instead of three remembered in the right order.

    py grafana/update.py            # after importing spot dumps - everything
    py grafana/update.py wx         # after a KAextractor run - rollups only
    py grafana/update.py panels     # after editing build_dashboards.py
    py grafana/update.py check      # just run the 114 panel queries
    py grafana/update.py --no-check # skip the verification step
    py grafana/update.py --list     # show what each mode runs, run nothing

Why the modes differ:

- New spot data changes the rollups *and* the dashboards. The day columns in
  the "band x day" grids, the month pickers and the default time range are all
  baked into the dashboard JSON when it is built, so new months do not appear
  until build_dashboards.py runs again.
- New space weather only touches the `derived` stage: space_wx_ext is a table
  and goes stale, while the three join views on top of it are live. Nothing
  about the dashboards changes, so they are left alone.

Paths resolve from this file's own location, so the working directory does not
matter. Everything runs under the same interpreter that started this script -
these three scripts are stdlib-only, so the system `py` is fine (unlike
KAextractor.py, which needs the venv for clickhouse-driver).
"""
import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

ROLLUPS = ("build_rollups.py", [])
DERIVED = ("build_rollups.py", ["--only", "derived"])
BOARDS = ("build_dashboards.py", [])
CHECK = ("check_panels.py", [])

MODES = {
    "spots": ("after importing spot dumps: rollups, dashboards, verify",
              [ROLLUPS, BOARDS]),
    "wx": ("after a KAextractor run: rebuild the derived rollups only",
           [DERIVED]),
    "panels": ("after editing build_dashboards.py: dashboards only",
               [BOARDS]),
    "check": ("verify only - run every panel query against ClickHouse",
              []),
    "rollups": ("rollups only, no dashboards",
                [ROLLUPS]),
}


def run(script, args):
    cmd = [sys.executable, os.path.join(HERE, script), *args]
    label = " ".join([script, *args])
    print(f"\n{'=' * 72}\n== {label}\n{'=' * 72}", flush=True)
    t0 = time.monotonic()
    # Not capturing output: the rollup stages take minutes and print progress
    # as they go, which is the whole point of watching them.
    rc = subprocess.call(cmd)
    dt = time.monotonic() - t0
    print(f"-- {label}: {'ok' if rc == 0 else f'FAILED (exit {rc})'} in {dt:.0f}s",
          flush=True)
    return rc, dt


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", nargs="?", default="spots", choices=sorted(MODES),
                    help="what changed (default: spots)")
    ap.add_argument("--no-check", action="store_true",
                    help="skip the panel-query verification at the end")
    ap.add_argument("--list", action="store_true",
                    help="print what each mode runs and exit")
    args = ap.parse_args()

    if args.list:
        for name in sorted(MODES):
            why, steps = MODES[name]
            print(f"  {name:<8} {why}")
            for script, extra in steps + [CHECK]:
                print(f"           -> {' '.join([script, *extra])}")
        return 0

    why, steps = MODES[args.mode]
    steps = list(steps)
    if not args.no_check:
        steps.append(CHECK)
    if not steps:
        print(f"nothing to do for mode '{args.mode}' with --no-check")
        return 0

    print(f"mode: {args.mode} - {why}")
    total, results = time.monotonic(), []
    for script, extra in steps:
        rc, dt = run(script, extra)
        results.append((" ".join([script, *extra]), rc, dt))
        if rc != 0:
            # Stop here: a failed rollup makes the dashboard build meaningless,
            # and a failed dashboard build makes the panel check misleading.
            print(f"\nstopped after a failure in {script}", file=sys.stderr)
            break

    print(f"\n{'=' * 72}")
    for label, rc, dt in results:
        print(f"  {'ok  ' if rc == 0 else 'FAIL'}  {dt:>5.0f}s  {label}")
    print(f"  total {time.monotonic() - total:.0f}s")
    failed = [r for _, r, _ in results if r != 0]
    if not failed:
        print("\n  http://localhost:3000/dashboards -> folder 'FT8 Propagation'")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
