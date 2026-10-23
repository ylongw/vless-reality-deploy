#!/usr/bin/env python3
"""Persist Xray per-device byte counters and display or export usage."""

import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


DEFAULT_DB = "/var/lib/xray/traffic.sqlite3"
DEFAULT_CONFIG = "/usr/local/etc/xray/config.json"


def connect(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous_umask = os.umask(0o077)
    try:
        db = sqlite3.connect(path, timeout=45)
    finally:
        os.umask(previous_umask)
    os.chmod(path, 0o600)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS state (
            user TEXT PRIMARY KEY,
            session TEXT NOT NULL,
            uplink INTEGER NOT NULL,
            downlink INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS samples (
            captured_at TEXT NOT NULL,
            user TEXT NOT NULL,
            uplink INTEGER NOT NULL,
            downlink INTEGER NOT NULL,
            session TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS samples_user_time
            ON samples(user, captured_at);
    """)
    return db


def record_sample(db, users, counters, session, captured_at):
    """Record deltas without resetting Xray; survive normal restarts or resets."""
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        for user in users:
            current = tuple(max(0, int(counters.get(user, {}).get(direction, 0)))
                            for direction in ("uplink", "downlink"))
            previous = db.execute(
                "SELECT session, uplink, downlink FROM state WHERE user = ?", (user,)
            ).fetchone()
            deltas = []
            for index, value in enumerate(current, 1):
                if previous is None or previous[0] != session or value < previous[index]:
                    deltas.append(value)
                else:
                    deltas.append(value - previous[index])
            db.execute("INSERT INTO samples VALUES (?, ?, ?, ?, ?)",
                       (captured_at, user, *deltas, session))
            db.execute("INSERT OR REPLACE INTO state VALUES (?, ?, ?, ?)",
                       (user, session, *current))


def collect(db, config_path):
    # Serialize the API read as well as the write, so concurrent manual/timer
    # samples cannot mistake an older snapshot for a counter reset.
    db.execute("BEGIN IMMEDIATE")
    config = json.loads(Path(config_path).read_text())
    users = sorted({client["email"] for inbound in config.get("inbounds", [])
                    for client in inbound.get("settings", {}).get("clients", [])
                    if client.get("email")})
    session = subprocess.check_output(
        ["systemctl", "show", "xray", "-p", "InvocationID", "--value"],
        text=True, timeout=10
    ).strip()
    if not session or not users:
        raise RuntimeError("Xray must be running with named device identities")
    result = subprocess.run(
        ["/usr/local/bin/xray", "api", "statsquery", "--server=127.0.0.1:10085",
         "-pattern=user>>>", "-reset=false"],
        check=True, capture_output=True, text=True, timeout=15
    )
    current_session = subprocess.check_output(
        ["systemctl", "show", "xray", "-p", "InvocationID", "--value"],
        text=True, timeout=10
    ).strip()
    if current_session != session:
        raise RuntimeError("Xray restarted during the sample; retry collection")
    counters = {}
    for stat in json.loads(result.stdout).get("stat", []):
        parts = stat["name"].split(">>>")
        if len(parts) == 4 and parts[0] == "user" and parts[2] == "traffic":
            counters.setdefault(parts[1], {})[parts[3]] = int(stat.get("value", 0))
    captured_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
    record_sample(db, users, counters, session, captured_at)
    print(f"Recorded {len(users)} devices at {captured_at}")


def report(db, by_route=False):
    rows = [dict(zip(("user", "uplink_bytes", "downlink_bytes", "total_bytes", "last_sample"), row))
            for row in db.execute("""
                SELECT user, SUM(uplink), SUM(downlink), SUM(uplink + downlink), MAX(captured_at)
                FROM samples GROUP BY user ORDER BY user
            """)]
    if by_route:
        return rows
    devices = {}
    for row in rows:
        name = row["user"].removesuffix("+eu@vps") + "@vps" if row["user"].endswith("+eu@vps") else row["user"]
        if name not in devices:
            devices[name] = {**row, "user": name}
        else:
            for key in ("uplink_bytes", "downlink_bytes", "total_bytes"):
                devices[name][key] += row[key]
            devices[name]["last_sample"] = max(devices[name]["last_sample"], row["last_sample"])
    return sorted(devices.values(), key=lambda row: row["user"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("collect", help="Save current counters without resetting them")
    show = commands.add_parser("show", help="Show persisted totals since deployment")
    show.add_argument("--json", action="store_true")
    show.add_argument("--by-route", action="store_true", help="Separate original US and +eu identities")
    commands.add_parser("export", help="Export all sampled deltas as CSV (Asia/Shanghai)")
    args = parser.parse_args()
    db = connect(args.db)
    try:
        if args.command == "collect":
            collect(db, args.config)
        elif args.command == "show":
            rows = report(db, by_route=args.by_route)
            if args.json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                print(f"{'Device':24s} {'Upload MiB':>12s} {'Download MiB':>14s} {'Total MiB':>12s}")
                for row in rows:
                    print(f"{row['user']:24s} {row['uplink_bytes']/2**20:12.2f} "
                          f"{row['downlink_bytes']/2**20:14.2f} {row['total_bytes']/2**20:12.2f}")
                print("Persisted totals; sample timestamps use Asia/Shanghai (UTC+8).")
        else:
            writer = csv.writer(sys.stdout)
            writer.writerow(("captured_at_asia_shanghai", "user", "uplink_bytes", "downlink_bytes"))
            writer.writerows(db.execute("SELECT captured_at, user, uplink, downlink FROM samples ORDER BY captured_at, user"))
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        print("Traffic operation failed; check Xray, its local stats API, and database permissions.", file=sys.stderr)
        raise SystemExit(1)
