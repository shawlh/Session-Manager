#!/usr/bin/env python3
"""
Stop hook — fires after every Claude turn.

Detects when work has narrowed onto one area of the codebase while the
context window is under pressure (a compaction has already happened). When
both are true, it writes focus-suggestion.json so the next UserPromptSubmit
can surface a /compact suggestion — addressing the common "why is Claude
ignoring my earlier instructions" confusion, whose real cause is that those
instructions have aged out of the active window.

Focus is measured structurally from the transcript: the directories of the
most recent file edits. If most of the last few edits cluster under one
directory subtree, focus has narrowed. No LLM call.

Cost: Stop fires every turn, so this exits fast. The only real work is
reading the transcript's tool_use blocks (a few hundred at most) and a
Counter over a short path list — sub-10ms.
"""

import json
import sys
from collections import Counter
from pathlib import Path

import transcript_utils as tx

DATA_DIR = Path(r"C:\Users\LynnShaw\Desktop\Claude\data\session-manager")

# Focus narrowing: of the last N edits, how many must share a directory subtree.
RECENT_EDITS_WINDOW = 4
NARROWING_THRESHOLD = 3
# Don't suggest until the session has real depth.
MIN_TURNS_BEFORE_SUGGEST = 5


def read_counter(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"turn": 0, "last_suggested_dir": ""}


def write_counter(path: Path, data: dict) -> None:
    try:
        path.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def edit_dirs(transcript_path: str) -> list[str]:
    """Parent directory of each edited file, oldest first."""
    return [str(Path(p).parent) for p in tx.edited_file_paths(transcript_path)]


def deepest_shared_dir(dirs: list[str]) -> str:
    """
    Longest common path prefix (by path segment) of a set of directories.
    This is what lets edits to src/auth/ and src/auth/handlers/ count as the
    same focus area instead of two unrelated directories.
    """
    if not dirs:
        return ""
    split = [Path(d).parts for d in dirs]
    common = []
    for segments in zip(*split):
        first = segments[0]
        if all(s == first for s in segments):
            common.append(first)
        else:
            break
    if not common:
        return ""
    return str(Path(*common))


def check_focus_narrowing(dirs: list[str]) -> tuple[bool, str, int, int]:
    """
    Returns (narrowed, directory, edit_count_in_cluster, window_size).

    Looks at the last RECENT_EDITS_WINDOW edits. Clusters them by their
    deepest shared directory subtree; if NARROWING_THRESHOLD of them fall in
    the largest cluster, focus has narrowed onto that subtree.
    """
    if len(dirs) < RECENT_EDITS_WINDOW:
        return False, "", 0, 0

    recent = dirs[-RECENT_EDITS_WINDOW:]
    recent = [d for d in recent if d not in (".", "")]
    if not recent:
        return False, "", 0, 0

    # Most common exact directory in the window.
    top_dir, top_count = Counter(recent).most_common(1)[0]

    # Widen: also count edits that live under a shared subtree with the
    # leader, so a module split across subdirectories still clusters.
    cluster = [d for d in recent if d == top_dir or d.startswith(top_dir + "/")
               or top_dir.startswith(d + "/")]
    if len(cluster) > top_count:
        directory = deepest_shared_dir(cluster) or top_dir
        count = len(cluster)
    else:
        directory, count = top_dir, top_count

    if count >= NARROWING_THRESHOLD:
        return True, directory, count, len(recent)
    return False, "", 0, 0


def compaction_count(rolling_summary_path: Path) -> int:
    if not rolling_summary_path.exists():
        return 0
    try:
        return len(json.loads(rolling_summary_path.read_text(encoding="utf-8")).get("epochs", []))
    except Exception:
        return 0


def main():
    raw = sys.stdin.read()
    try:
        hook_input = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)

    # Keyed by session_id — without this, concurrent sessions (common for
    # this user) all read/write the SAME turn counter and step on each
    # other's counts, and one session's SessionEnd wipes another's mid-flight.
    session_id = hook_input.get("session_id", "unknown")
    turn_counter_path = DATA_DIR / f"turn-counter-{session_id}.json"
    focus_suggestion_path = DATA_DIR / f"focus-suggestion-{session_id}.json"
    rolling_summary_path = DATA_DIR / f"rolling-summary-{session_id}.json"

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    counter = read_counter(turn_counter_path)
    counter["turn"] += 1
    turn = counter["turn"]

    # A suggestion is only useful once context is actually under pressure.
    # No compaction yet → nothing to suggest. This is also the cheapest gate,
    # so check it before parsing the transcript.
    n_compactions = compaction_count(rolling_summary_path)
    transcript_path = hook_input.get("transcript_path", "")

    if (n_compactions > 0 and turn >= MIN_TURNS_BEFORE_SUGGEST
            and transcript_path and not focus_suggestion_path.exists()):
        dirs = edit_dirs(transcript_path)
        narrowed, directory, count, window = check_focus_narrowing(dirs)
        # Don't re-suggest the same directory we already flagged this session.
        if narrowed and directory != counter.get("last_suggested_dir", ""):
            focus_suggestion_path.write_text(json.dumps({
                "directory": directory,
                "edit_count_in_dir": count,
                "total_recent_edits": window,
                "compaction_count": n_compactions,
                "detected_at_turn": turn,
            }), encoding="utf-8")
            counter["last_suggested_dir"] = directory

    write_counter(turn_counter_path, counter)
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
