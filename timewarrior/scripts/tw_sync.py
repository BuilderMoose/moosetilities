#!/usr/bin/env python3

import os
import glob
import subprocess
import json
import argparse
from datetime import datetime, timedelta, timezone
import sys

LOG_DIR = os.path.expanduser("~/.config/mooseware/logs")
BREAK_TAG = "break"


def run_tw(args, dry_run=False):
    cmd = ["timew"] + args
    if dry_run:
        print(f"[DRY RUN] Would run: {' '.join(cmd)}")
        return ""
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error running {' '.join(cmd)}:\n{result.stderr}")
        sys.exit(1)
    return result.stdout


def get_tw_data():
    try:
        tw_export = subprocess.run(["timew", "export"], capture_output=True, text=True)
        return json.loads(tw_export.stdout)
    except FileNotFoundError:
        print("Error: 'timew' command not found. Is Timewarrior installed and in your PATH?")
        sys.exit(1)
    except json.JSONDecodeError:
        return []


def parse_tw_start_local(tw_start_str):
    """Converts Timewarrior's UTC timestamp (YYYYMMDDTHHMMSSZ) to a naive local datetime."""
    utc_dt = datetime.strptime(tw_start_str, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return utc_dt.astimezone().replace(tzinfo=None)


def get_recent_logs():
    log_files = glob.glob(os.path.join(LOG_DIR, "Log_*.txt"))
    if not log_files:
        print(f"Error: No log files found in {LOG_DIR}")
        sys.exit(1)
    return sorted(log_files, key=os.path.getmtime, reverse=True)


def get_mac_sleep_timer_minutes():
    try:
        result = subprocess.run(["pmset", "-g"], capture_output=True, text=True)
        for line in result.stdout.split('\n'):
            line = line.strip()
            if line.startswith("sleep ") or line.startswith("sleep\t"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1])
    except Exception as e:
        print(f"Warning: Could not read pmset sleep timer: {e}")
    return 0


def get_event_time(event_type, log_file):
    last_event_time_str = None
    with open(log_file, 'r') as f:
        for line in f:
            if event_type in line:
                last_event_time_str = line.split()[0]

    if last_event_time_str:
        try:
            return datetime.fromisoformat(last_event_time_str)
        except ValueError:
            print(f"Error: Log timestamp {last_event_time_str} is not in ISO format.")
            sys.exit(1)
    return None


def get_begin_time(log_file):
    candidates = []
    for label in ("STATUS: UNLOCKED", "SESSION START"):
        t = get_event_time(label, log_file)
        if t is not None:
            candidates.append((t, label))
    if not candidates:
        return None, None
    return max(candidates, key=lambda x: x[0])


def get_lock_time(log_file):
    last_locked = get_event_time("STATUS: LOCKED", log_file)
    last_sleep = get_event_time("STATUS: ABOUT TO SLEEP", log_file)
    session_end = get_event_time("SESSION END", log_file)

    candidates = [
        (t, label)
        for t, label in (
            (last_locked, "STATUS: LOCKED"),
            (last_sleep, "STATUS: ABOUT TO SLEEP"),
            (session_end, "SESSION END"),
        )
        if t is not None
    ]
    if not candidates:
        return None, None

    event_time, event_label = max(candidates, key=lambda x: x[0])

    if event_label == "STATUS: ABOUT TO SLEEP" and (not last_locked or last_sleep > last_locked):
        sleep_mins = get_mac_sleep_timer_minutes()
        if sleep_mins > 0:
            print(f"Detected sleep event. Subtracting Mac sleep timer ({sleep_mins} mins) from lock time...")
            event_time = event_time - timedelta(minutes=sleep_mins)

    return event_time, event_label


def get_latest_lock_time(logs):
    # Check latest log first; if no lock event (e.g. fresh reboot), check the previous log
    for log_file in logs[:2]:
        lock_time, lock_label = get_lock_time(log_file)
        if lock_time:
            return lock_time, lock_label, log_file
    return None, None, None


def handle_end(dry_run=False):
    logs = get_recent_logs()
    event_time, event_label, log_file = get_latest_lock_time(logs)

    if not event_time:
        print("Error: Could not find LOCKED, ABOUT TO SLEEP, or SESSION END in the latest logs.")
        sys.exit(1)

    if dry_run:
        print(f"[DRY RUN] Selected end event: {event_label} @ {event_time.isoformat()} (from {os.path.basename(log_file)})")

    tw_data = get_tw_data()
    if not tw_data or "end" in tw_data[-1]:
        print("No active Timewarrior segment to stop.")
        return

    now = datetime.now()
    if event_time.date() != now.date():
        print(f"Error: The end event did not occur today ({now.date()}).")
        sys.exit(1)

    end_time_str = event_time.strftime("%Y-%m-%dT%H:%M:%S")
    print(f"Stopping active segment at {end_time_str}...")
    run_tw(["stop", end_time_str], dry_run=dry_run)
    print("Done.")


def handle_begin(dry_run=False):
    logs = get_recent_logs()
    latest_log = logs[0]
    begin_time, begin_label = get_begin_time(latest_log)

    if not begin_time:
        print("Error: Could not find UNLOCKED or SESSION START in the latest log.")
        sys.exit(1)

    if dry_run:
        print(f"[DRY RUN] Selected begin event: {begin_label} @ {begin_time.isoformat()} (from {os.path.basename(latest_log)})")

    now = datetime.now()
    if begin_time.date() != now.date():
        print(f"Error: The start/unlock event did not occur today ({now.date()}).")
        sys.exit(1)

    tw_data = get_tw_data()
    begin_time_str = begin_time.strftime("%Y-%m-%dT%H:%M:%S")

    if tw_data and "end" not in tw_data[-1]:
        active_start = parse_tw_start_local(tw_data[-1]["start"])
        active_start_str = active_start.strftime("%Y-%m-%dT%H:%M:%S")

        if active_start.date() != now.date():
            print(
                f"Error: Active segment started on a previous day ({active_start_str}). "
                "Please stop it manually before starting today's session."
            )
            sys.exit(1)

        if active_start >= begin_time:
            print(
                f"Error: Active segment started ({active_start_str}) at or after "
                f"the latest start/unlock time ({begin_time_str})."
            )
            sys.exit(1)

        lock_time, lock_label, lock_log = get_latest_lock_time(logs)

        if lock_time and active_start < lock_time <= begin_time:
            if dry_run:
                print(f"[DRY RUN] Selected close event: {lock_label} @ {lock_time.isoformat()} (from {os.path.basename(lock_log)})")
            stop_time_str = lock_time.strftime("%Y-%m-%dT%H:%M:%S")
            print(f"Active segment detected. Stopping it at lock time {stop_time_str}...")
            run_tw(["stop", stop_time_str], dry_run=dry_run)
        else:
            print(f"Active segment detected but no valid lock time found. Stopping it at unlock time {begin_time_str}...")
            run_tw(["stop", begin_time_str], dry_run=dry_run)

    print(f"Starting new segment at {begin_time_str}...")
    run_tw(["start", begin_time_str], dry_run=dry_run)
    print("Done.")


def handle_break(dry_run=False):
    logs = get_recent_logs()
    latest_log = logs[0]
    lock_time, lock_label, lock_log = get_latest_lock_time(logs)
    last_unlocked, unlock_label = get_begin_time(latest_log)

    if not lock_time or not last_unlocked:
        print("Error: Could not find both a LOCKED/SLEEP/SESSION END and UNLOCKED/SESSION START status in the latest logs.")
        sys.exit(1)

    if dry_run:
        print(f"[DRY RUN] Selected lock event:   {lock_label} @ {lock_time.isoformat()} (from {os.path.basename(lock_log)})")
        print(f"[DRY RUN] Selected unlock event: {unlock_label} @ {last_unlocked.isoformat()} (from {os.path.basename(latest_log)})")

    now = datetime.now()
    if lock_time.date() != now.date() or last_unlocked.date() != now.date():
        print(f"Error: The latest lock/unlock events did not occur today ({now.date()}).")
        sys.exit(1)

    if lock_time >= last_unlocked:
        print("Error: Lock time is equal to or after the unlock time.")
        sys.exit(1)

    tw_data = get_tw_data()
    if not tw_data or "end" in tw_data[-1]:
        print("Error: No active Timewarrior segment found.")
        sys.exit(1)

    active_interval = tw_data[-1]
    active_start = parse_tw_start_local(active_interval["start"])
    active_tags = active_interval.get("tags", [])
    active_is_break = BREAK_TAG.lower() in [t.lower() for t in active_tags]

    lock_str = lock_time.strftime("%Y-%m-%dT%H:%M:%S")
    unlock_str = last_unlocked.strftime("%Y-%m-%dT%H:%M:%S")

    if active_is_break:
        print(f"Active segment is already a break. Capping break at {unlock_str}...")
        run_tw(["stop", unlock_str], dry_run=dry_run)
        run_tw(["start", unlock_str], dry_run=dry_run)
    else:
        if active_start >= lock_time:
            print(
                f"Error: Active segment started ({active_start.strftime('%Y-%m-%dT%H:%M:%S')}) "
                f"at or after the lock time ({lock_str})."
            )
            sys.exit(1)

        print(f"Stopping active segment at {lock_str}...")
        run_tw(["stop", lock_str], dry_run=dry_run)

        print(f"Inserting '{BREAK_TAG}' from {lock_str} to {unlock_str}...")
        run_tw(["track", lock_str, "-", unlock_str, BREAK_TAG], dry_run=dry_run)

        print(f"Starting new untagged segment at {unlock_str}...")
        run_tw(["start", unlock_str], dry_run=dry_run)

    print("Done.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Timewarrior gap sync tool")
    parser.add_argument("--end", action="store_true", help="Stop current segment at lock/sleep/session-end time")
    parser.add_argument("--begin", action="store_true", help="Start new segment at unlock/session-start time")
    parser.add_argument("--break", dest="add_break", action="store_true", help="Insert a break between lock and unlock time and start a new segment")
    parser.add_argument("-n", "--dry-run", action="store_true", help="Preview selected log file, timestamp, and timew commands without executing them")
    args = parser.parse_args()

    if args.end:
        handle_end(dry_run=args.dry_run)
    elif args.begin:
        handle_begin(dry_run=args.dry_run)
    elif args.add_break:
        handle_break(dry_run=args.dry_run)
    else:
        print("Please specify --end, --begin, or --break")