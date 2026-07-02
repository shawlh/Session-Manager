#!/usr/bin/env python3
"""
backfill-sessions.py — one-off tool to backfill sessions.json from historical
transcripts that predate the SessionEnd auto-capture fix (or that ended before
session-manager was even wired up, so they never got a stub either).

Not run by any hook — run by hand:
    python3 backfill-sessions.py --dry-run [--since YYYY-MM-DD] [--limit N]
    python3 backfill-sessions.py [--since YYYY-MM-DD] [--limit N]

For every *.jsonl transcript under ~/.claude/projects/*/ that has no existing
sessions.json entry within DEDUP_WINDOW_SECONDS of its end time, and has at
least MIN_TURNS_FOR_CAPTURE role-text turns, this runs the same headless
`claude -p` capture logic session-fallback.py uses on a live SessionEnd, and
appends a new entry. Repo is detected from the transcript's own recorded
`cwd` (via `git -C <cwd>`), not the caller's cwd, since these are historical
sessions from many different directories.

This calls the Anthropic API once per qualifying transcript — for a large
backlog that's real time and real (if small) cost. Always dry-run first to
see the count and skim for junk before spending anything, and consider
--since/--limit to work through history in batches rather than one long run.
"""

import argparse
import json
import subprocess
import sys
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS_DIR = Path(__file__).parent
PROJECTS_DIR = Path.home() / ".claude" / "projects"
DEDUP_WINDOW_SECONDS = 120


def load_session_fallback():
    spec = importlib.util.spec_from_file_location(
        "session_fallback", SCRIPTS_DIR / "session-fallback.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sf = load_session_fallback()


def transcript_end_info(path: Path) -> dict:
    """Last recorded timestamp and first recorded cwd in a transcript. Reads
    the whole file since not every line carries both fields and transcripts
    are small enough for this to be cheap."""
    last_ts = None
    cwd = ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {"last_ts": None, "cwd": ""}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if obj.get("cwd") and not cwd:
                cwd = obj["cwd"]
            if obj.get("timestamp"):
                last_ts = obj["timestamp"]
    return {"last_ts": last_ts, "cwd": cwd}


def repo_for_cwd(cwd: str) -> str:
    if not cwd:
        return "unknown"
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            name = result.stdout.strip().rstrip("/").split("/")[-1]
            return name[:-4] if name.endswith(".git") else name
    except Exception:
        pass
    return "unknown"


def already_captured(end_dt: datetime, existing_timestamps: list[str]) -> bool:
    for ts in existing_timestamps:
        try:
            existing_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            continue
        if abs((existing_dt - end_dt).total_seconds()) <= DEDUP_WINDOW_SECONDS:
            return True
    return False


def find_candidates(since_dt, existing_timestamps):
    candidates = []
    for path in sorted(PROJECTS_DIR.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime):
        info = transcript_end_info(path)
        if not info["last_ts"]:
            continue
        try:
            end_dt = datetime.fromisoformat(info["last_ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        if since_dt and end_dt < since_dt:
            continue
        if already_captured(end_dt, existing_timestamps):
            continue
        digest_info = sf.gather_digest(str(path))
        if digest_info["line_count"] < sf.MIN_TURNS_FOR_CAPTURE:
            continue
        candidates.append((path, info, end_dt, digest_info))
    return candidates


def main():
    parser = argparse.ArgumentParser(description="Backfill sessions.json from historical transcripts")
    parser.add_argument("--since", default=None, help="Only consider transcripts ending on/after this date (YYYY-MM-DD)")
    parser.add_argument("--limit", type=int, default=None, help="Cap the number of NEW entries captured this run")
    parser.add_argument("--dry-run", action="store_true", help="List what would be captured without calling claude or writing anything")
    args = parser.parse_args()

    since_dt = None
    if args.since:
        since_dt = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)

    existing = []
    if sf.SESSIONS_FILE.exists():
        raw = sf.SESSIONS_FILE.read_text(encoding="utf-8").strip()
        existing = json.loads(raw) if raw else []
    existing_timestamps = [e.get("timestamp", "") for e in existing]

    all_transcripts = list(PROJECTS_DIR.glob("*/*.jsonl"))
    candidates = find_candidates(since_dt, existing_timestamps)

    print(f"{len(all_transcripts)} transcripts scanned, {len(candidates)} candidates for backfill "
          f"(already-captured and sub-{sf.MIN_TURNS_FOR_CAPTURE}-line sessions excluded).")

    if args.limit:
        candidates = candidates[: args.limit]
        print(f"Limiting this run to {len(candidates)} candidates (--limit {args.limit}).")

    if args.dry_run:
        for path, info, end_dt, digest_info in candidates:
            repo = repo_for_cwd(info["cwd"])
            print(f"  {end_dt.isoformat()}  repo={repo:30s}  lines={digest_info['line_count']:4d}  {path.name}")
        print("Dry run — nothing captured or written.")
        return

    new_entries = []
    for i, (path, info, end_dt, digest_info) in enumerate(candidates, 1):
        repo = repo_for_cwd(info["cwd"])
        print(f"[{i}/{len(candidates)}] capturing {path.name} ({repo}, {end_dt.date()})...", flush=True)
        try:
            parsed = sf.call_claude_headless(sf.build_prompt(digest_info["digest"], repo))
        except Exception as e:
            print(f"  SKIPPED (headless call failed: {e})")
            continue

        entry = {
            "timestamp": info["last_ts"],
            "initiative": {"name": "unknown", "id": "unknown"},
            "repo": repo,
            "jira_tickets": digest_info["jira_tickets"],
            "themes": sf.sanitize_list(parsed.get("themes")),
            "key_subjects": sf.sanitize_list(parsed.get("key_subjects")),
            "tags": sf.sanitize_list(parsed.get("tags")),
            "summary": str(parsed.get("summary", "")).strip()[:200] or "Session ended; no summary text returned.",
            "action_items": sf.sanitize_list(parsed.get("action_items"), cap=10),
            "decisions": sf.sanitize_list(parsed.get("decisions"), cap=10),
            "files_touched": digest_info["files_touched"],
            "mcp_unresolved": True,
            "auto_captured": True,
            "backfilled": True,
        }
        entry["_tokens"] = sf.compute_tokens(entry)

        if not sf.validate_entry(entry):
            print("  SKIPPED (failed schema validation)")
            continue

        new_entries.append(entry)
        print(f"  captured: {entry['summary'][:90]}")

    if not new_entries:
        print("No new entries captured.")
        return

    # Single read-modify-write at the end, re-reading fresh in case real
    # sessions ended (and stored their own entries) while this was running.
    current = []
    if sf.SESSIONS_FILE.exists():
        raw = sf.SESSIONS_FILE.read_text(encoding="utf-8").strip()
        current = json.loads(raw) if raw else []
    current.extend(new_entries)
    current.sort(key=lambda e: e.get("timestamp", ""))
    sf.SESSIONS_FILE.write_text(json.dumps(current, indent=2), encoding="utf-8")

    for entry in new_entries:
        sf.update_keyword_frequencies(entry["themes"], entry["tags"])

    print(f"Wrote {len(new_entries)} new entries to {sf.SESSIONS_FILE}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
