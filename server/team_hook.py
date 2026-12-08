#!/usr/bin/env python3
"""Lifecycle hook auditor for agent-team.

Automatically captures:
- PostToolUse(send_message): mirrors Chief Manager <-> Employee messages into team.db.
- Stop: captures a registered employee's final assistant reply from transcript.jsonl
        and updates its status (idle / waiting_approval / blocked).
- Records observed (ANTIGRAVITY_PROJECT_ID, workspacePaths) pairs into known_projects.

Unrelated conversations exit immediately with `{}` and zero database writes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Dict

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from team_store import TeamStore, resolve_data_dir  # noqa: E402


def _read_stdin_json() -> Dict[str, Any]:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw = buf.read().decode("utf-8", errors="replace").strip()
    else:
        raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _emit_empty() -> None:
    out = b"{}\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(out)
        buf.flush()
    else:
        sys.stdout.write("{}\n")
        sys.stdout.flush()


def _maybe_record_workspace(store: TeamStore, payload: Dict[str, Any]) -> None:
    proj_id = (os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    ws_paths = payload.get("workspacePaths") or []
    if not isinstance(ws_paths, list) or not ws_paths:
        return
    first_ws = next((str(p).strip() for p in ws_paths if isinstance(p, str) and p.strip()), "")
    if not first_ws:
        return
    try:
        resolved_ws = str(Path(first_ws).expanduser().resolve())
    except OSError:
        return
    existing = store.get_known_projects()
    already = any(
        (p.get("workspacePath") or "").lower() == resolved_ws.lower()
        and (not proj_id or p.get("projectId") == proj_id)
        for p in existing
    )
    if not already:
        merged = [{"projectId": proj_id, "workspacePath": resolved_ws, "name": Path(resolved_ws).name}] + existing
        store.save_known_projects(merged)


def process_hook_payload(payload: Dict[str, Any], data_dir: Path) -> bool:
    db_file = data_dir / "team.db"
    if not db_file.is_file():
        return False

    event_name = str(payload.get("hookEventName") or "")
    conv_id = str(payload.get("conversationId") or "").strip()

    store = TeamStore(data_dir)
    _maybe_record_workspace(store, payload)

    if event_name == "PostToolUse":
        tool_call = payload.get("toolCall") or {}
        if not isinstance(tool_call, dict):
            return False
        tool_name = str(tool_call.get("name") or "").lower()
        if tool_name != "send_message":
            return False
        args = tool_call.get("args") or {}
        if not isinstance(args, dict):
            return False
        recipient = str(args.get("Recipient") or args.get("recipient") or "").strip()
        message = str(args.get("Message") or args.get("message") or "").strip()
        if not recipient or not message:
            return False
        if not (store.is_tracked_conversation(conv_id) or store.is_tracked_conversation(recipient)):
            return False
        step_idx = payload.get("stepIdx")
        step_int = int(step_idx) if isinstance(step_idx, int) else None
        return store.record_hook_send_message(
            sender_conversation_id=conv_id,
            recipient_conversation_id=recipient,
            message_text=message,
            step_idx=step_int,
        )

    if event_name == "Stop":
        if not conv_id or not store.is_tracked_conversation(conv_id):
            return False
        transcript_path = payload.get("transcriptPath")
        termination_reason = str(payload.get("terminationReason") or "")
        error = str(payload.get("error") or "")
        return store.record_hook_stop(
            conversation_id=conv_id,
            transcript_path=str(transcript_path) if transcript_path else None,
            termination_reason=termination_reason,
            error=error,
        )

    return False


def main() -> int:
    try:
        payload = _read_stdin_json()
        if payload:
            process_hook_payload(payload, resolve_data_dir())
    except Exception as exc:
        sys.stderr.write(f"[agent-team-hook] non-fatal error: {exc}\n")
        sys.stderr.flush()
    _emit_empty()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
