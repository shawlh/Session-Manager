#!/usr/bin/env python3
"""
SessionEnd hook — fires when a Claude Code session closes.

If the sessions-manager agent successfully stored a session entry during
the conversation, it writes .session-stored and this script does nothing
further. That path never actually fires in practice: storage was specified
as "invoke sessions-manager with ACTION: store at session end" in CLAUDE.md,
but nothing in a conversation tells the model a session is ending — the user
just closes the window after their last answer. Every entry in sessions.json
was a stub until this hook started summarizing itself.

So this is no longer just a low-fidelity last resort. When no real store
happened, it reads the transcript directly (the hook already has
transcript_path) and calls `claude -p` headlessly to generate an actual
summary — no reliance on the in-conversation model remembering anything.
`--setting-sources ""` on that call is load-bearing: without it, the
headless call would load this same hook config and could recurse.

Only if the headless summarization itself fails (claude binary missing,
timeout, bad JSON) does it fall back to the old placeholder stub — so a
session record is never silently lost either way.

Also cleans up turn counter and any stale flag files from this session.
"""

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import transcript_utils as tx

DATA_DIR = Path(r"C:\Users\LynnShaw\Desktop\Claude\data\session-manager")
SESSIONS_FILE = DATA_DIR / "sessions.json"
KEYWORDS_FILE = DATA_DIR / "keywords-taxonomy.json"
SCRIPTS_DIR = Path(r"C:\dev\Session-Manager\.claude\scripts")

MIN_TURNS_FOR_CAPTURE = 3
CLAUDE_CALL_TIMEOUT_SECONDS = 60
MAX_DIGEST_CHARS = 20000
JIRA_TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,6}\b")


def detect_repo() -> str:
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            name = result.stdout.strip().rstrip("/").split("/")[-1]
            return name[:-4] if name.endswith(".git") else name
    except Exception:
        pass
    return "unknown"


def turn_count(path: Path) -> int:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8")).get("turn", 0)
        except Exception:
            pass
    return 0


def gather_digest(transcript_path: str) -> dict:
    """Mechanically pull dialogue text, files touched, and Jira tickets —
    no LLM involved, so these are exact rather than model-guessed."""
    lines = []
    jira_tickets = set()
    for role, text in tx.iter_role_text(transcript_path):
        snippet = text.strip()
        if not snippet:
            continue
        jira_tickets.update(JIRA_TICKET_RE.findall(snippet))
        lines.append(f"{role.upper()}: {snippet[:600]}")

    files_touched = []
    for path in tx.edited_file_paths(transcript_path):
        if path not in files_touched:
            files_touched.append(path)
    files_touched = files_touched[-15:]

    digest = "\n".join(lines)
    # Keep the tail — the end of the conversation is most representative of
    # what the session actually concluded with.
    if len(digest) > MAX_DIGEST_CHARS:
        digest = digest[-MAX_DIGEST_CHARS:]

    return {
        "digest": digest,
        "files_touched": files_touched,
        "jira_tickets": sorted(jira_tickets),
        "line_count": len(lines),
    }


def build_prompt(digest: str, repo: str) -> str:
    return f"""You are archiving a finished coding-assistant session into a long-term memory store. Below is the session's dialogue (roles prefixed, individual turns truncated).

Repo: {repo}

--- TRANSCRIPT ---
{digest}
--- END TRANSCRIPT ---

Return ONLY a JSON object (no markdown fences, no commentary before or after) with exactly these fields:
{{
  "summary": "one sentence, past tense, max 200 characters, describing what was actually done",
  "themes": ["high-level topic", "..."],
  "key_subjects": ["specific concept, component, or file named", "..."],
  "tags": ["short lowercase tag", "..."],
  "action_items": ["an open to-do that goes stale once done", "..."],
  "decisions": ["a durable, reusable conclusion reached this session, distinct from action_items", "..."]
}}

Keep each array to at most 8 items. If the session had no real substance (a single question answered, no follow-up work), keep arrays short or empty. Never invent details that are not present in the transcript."""


def call_claude_headless(prompt: str) -> dict:
    result = subprocess.run(
        ["claude", "-p", "--model", "claude-haiku-4-5-20251001",
         "--output-format", "json", "--setting-sources", ""],
        input=prompt, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=CLAUDE_CALL_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeError(f"claude -p exited {result.returncode}: {result.stderr[:300]}")

    envelope = json.loads(result.stdout.strip())
    if envelope.get("is_error"):
        raise RuntimeError(f"claude -p reported an error: {str(envelope.get('result'))[:300]}")

    text = envelope.get("result", "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("headless response was not a JSON object")
    return parsed


def sanitize_list(val, cap=8) -> list[str]:
    if not isinstance(val, list):
        return []
    return [str(v).strip() for v in val if str(v).strip()][:cap]


def compute_tokens(entry: dict) -> str:
    doc_parts = (
        entry["themes"] + entry["key_subjects"] + entry["tags"]
        + entry["decisions"] + entry["files_touched"]
        + [entry["summary"]] + entry["action_items"]
    )
    doc_text = " ".join(doc_parts)
    try:
        result = subprocess.run(
            ["python3", str(SCRIPTS_DIR / "rank_sessions.py"), "--emit-tokens", doc_text],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return ""


def validate_entry(entry: dict) -> bool:
    try:
        result = subprocess.run(
            ["python3", str(SCRIPTS_DIR / "validate-entry.py"), "--entry-json", json.dumps(entry)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        return json.loads(result.stdout.strip()).get("valid", False)
    except Exception:
        return False


def update_keyword_frequencies(themes: list[str], tags: list[str]) -> None:
    if not KEYWORDS_FILE.exists():
        return
    try:
        taxonomy = json.loads(KEYWORDS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    lookup = {t.lower() for t in themes + tags}
    changed = False
    for terms in taxonomy.values():
        for entry in terms:
            if entry.get("term", "").lower() in lookup:
                entry["frequency"] = entry.get("frequency", 0) + 1
                changed = True
    if changed:
        KEYWORDS_FILE.write_text(json.dumps(taxonomy, indent=2), encoding="utf-8")


def append_session(entry: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    sessions = []
    if SESSIONS_FILE.exists():
        # Deliberately NOT caught here: a parse failure on an existing,
        # non-empty file must abort rather than fall through to an empty
        # list — silently continuing would overwrite (and destroy) every
        # prior session entry via the write_text() below.
        raw = SESSIONS_FILE.read_text(encoding="utf-8").strip()
        sessions = json.loads(raw) if raw else []
    sessions.append(entry)
    SESSIONS_FILE.write_text(json.dumps(sessions, indent=2), encoding="utf-8")


def write_placeholder_stub(repo: str, turns: int) -> None:
    stub = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "initiative": {"name": "unknown", "id": "unknown"},
        "repo": repo,
        "jira_tickets": [],
        "themes": [],
        "key_subjects": [],
        "tags": [],
        "summary": f"Session ended without summary capture ({turns} turns). Back-fill recommended.",
        "action_items": ["back-fill this session summary"],
        "mcp_unresolved": True,
        "stub": True,
    }
    append_session(stub)


def auto_capture(transcript_path: str, repo: str) -> bool:
    """Returns True if a real entry was captured and stored."""
    if not transcript_path:
        return False

    digest_info = gather_digest(transcript_path)
    if digest_info["line_count"] == 0:
        return False

    parsed = call_claude_headless(build_prompt(digest_info["digest"], repo))

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "initiative": {"name": "unknown", "id": "unknown"},
        "repo": repo,
        "jira_tickets": digest_info["jira_tickets"],
        "themes": sanitize_list(parsed.get("themes")),
        "key_subjects": sanitize_list(parsed.get("key_subjects")),
        "tags": sanitize_list(parsed.get("tags")),
        "summary": str(parsed.get("summary", "")).strip()[:200] or "Session ended; no summary text returned.",
        "action_items": sanitize_list(parsed.get("action_items"), cap=10),
        "decisions": sanitize_list(parsed.get("decisions"), cap=10),
        "files_touched": digest_info["files_touched"],
        "mcp_unresolved": True,
        "auto_captured": True,
    }
    entry["_tokens"] = compute_tokens(entry)

    if not validate_entry(entry):
        return False

    append_session(entry)
    update_keyword_frequencies(entry["themes"], entry["tags"])
    return True


def main():
    raw = sys.stdin.read()
    try:
        hook_input = json.loads(raw)
    except json.JSONDecodeError:
        hook_input = {}
    session_id = hook_input.get("session_id", "unknown") if isinstance(hook_input, dict) else "unknown"
    transcript_path = hook_input.get("transcript_path", "") if isinstance(hook_input, dict) else ""

    session_stored = DATA_DIR / f".session-stored-{session_id}"
    turn_counter = DATA_DIR / f"turn-counter-{session_id}.json"
    focus_suggestion = DATA_DIR / f"focus-suggestion-{session_id}.json"
    reinject_flag = DATA_DIR / f"pending-reinject-{session_id}.flag"
    injected_sessions = DATA_DIR / f"injected-sessions-{session_id}.json"
    rolling_summary = DATA_DIR / f"rolling-summary-{session_id}.json"
    current_initiative = DATA_DIR / f"current-initiative-{session_id}.json"

    # Read the turn count BEFORE cleanup deletes turn_counter — otherwise
    # turn_count() always sees a missing file and returns 0, so capture
    # never fires regardless of how long the session was.
    turns = turn_count(turn_counter)

    for f in (turn_counter, focus_suggestion, reinject_flag, injected_sessions,
              rolling_summary, current_initiative):
        f.unlink(missing_ok=True)

    # If the in-conversation agent already stored a (better, MCP-enriched)
    # entry, nothing left to do.
    if session_stored.exists():
        session_stored.unlink(missing_ok=True)
        return

    if turns < MIN_TURNS_FOR_CAPTURE:
        return

    repo = detect_repo()

    try:
        if auto_capture(transcript_path, repo):
            return
    except Exception:
        pass

    # Headless summarization failed for some reason — never lose the record
    # silently, just fall back to the low-fidelity placeholder.
    write_placeholder_stub(repo, turns)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
