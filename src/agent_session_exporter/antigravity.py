"""Collect local Antigravity App and agy CLI conversation steps."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

from .core import Config, EventStore, normalize_event

APP_DIRS = ("antigravity", "antigravity-cli")


def _local_path(value: str) -> str:
    if os.name != "nt" and PureWindowsPath(value).is_absolute():
        try:
            return subprocess.check_output(
                ["wslpath", "-u", value], text=True, stderr=subprocess.PIPE, timeout=3
            ).rstrip("\r\n")
        except subprocess.SubprocessError as error:
            raise ValueError("Cannot map Antigravity path into WSL.") from error
    return value


def _user_text(text: str) -> str:
    text = text.strip()
    if text.startswith("<USER_REQUEST>"):
        request, end, _ = text.removeprefix("<USER_REQUEST>").rpartition("</USER_REQUEST>")
        return request.strip() if end else ""
    return text


def _read_steps(path: Path) -> dict[int, dict[str, Any]]:
    steps = {}
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("status") != "DONE":
                continue
            index = row.get("step_index")
            timestamp = row.get("created_at")
            text = row.get("content")
            if type(index) is not int or index < 0:
                continue
            if not isinstance(timestamp, str) or not timestamp.strip() or not isinstance(text, str):
                continue
            truncated = row.get("truncated_fields", [])
            if not isinstance(truncated, list) or "content" in truncated:
                continue
            if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                role, text = "user", _user_text(text)
            elif row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL":
                role, text = "assistant", text.strip()
            else:
                continue
            if text:
                steps[index] = {
                    "hook_event_name": "TranscriptMessage",
                    "step_index": index,
                    "timestamp": timestamp,
                    "role": role,
                    "text": text,
                }
    return steps


def _ingest_transcript(
    store: EventStore, config: Config, logs: Path, session_id: str,
) -> tuple[int, str]:
    steps = {}
    # The short file can omit part of a credential. Only accept intact steps.
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        candidate = logs / name
        try:
            if candidate.is_file() and not candidate.is_symlink():
                steps.update(_read_steps(candidate))
        except FileNotFoundError:
            continue
    if not any(step["role"] == "user" for step in steps.values()):
        return 0, ""

    inserted = 0
    for index in sorted(steps):
        payload = {"session_id": session_id, **steps[index]}
        envelope = normalize_event(payload, "antigravity", config)
        _, added = store.add_event(envelope)
        inserted += int(added)
    return inserted, steps[max(steps)]["timestamp"]


def capture_antigravity(
    store: EventStore, config: Config, payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Read a native Stop hook, retaining the prompt if the log isn't ready."""
    session_id = payload.get("conversationId")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("Antigravity requires a conversationId.")
    if payload.get("hookEventName") != "Stop":
        raise ValueError("Expected an Antigravity Stop hook.")
    if payload.get("rootConversationId") not in (None, "", session_id):
        return None

    transcript = payload.get("transcriptPath")
    logs = None
    if isinstance(transcript, str) and transcript:
        path = Path(_local_path(transcript)).expanduser()
        if not path.is_absolute() or path.name != "transcript.jsonl":
            raise ValueError("Expected an absolute Antigravity transcript.jsonl path.")
        # The IDE shares hooks.json, but its conversations are outside this opt-in.
        if len(path.parts) >= 6 and path.parts[-6] == "antigravity-ide":
            return None
        if path.parts[-5:] != ("brain", session_id, ".system_generated", "logs", path.name):
            raise ValueError("Antigravity transcript path does not match conversationId.")
        logs = path.parent

    cwd = payload.get("cwd")
    paths = payload.get("workspacePaths")
    if not cwd and isinstance(paths, list) and len(paths) == 1:
        cwd = paths[0]
    event = {
        "session_id": session_id,
        "hook_event_name": "StopFailure" if payload.get("terminationReason") == "ERROR" else "Stop",
        "cwd": _local_path(cwd) if isinstance(cwd, str) else "",
    }
    if logs is not None:
        event["transcript_path"] = str(logs / "transcript.jsonl")
        _, event["timestamp"] = _ingest_transcript(store, config, logs, session_id)
    prompt = payload.get("lastUserInput")
    if not event.get("timestamp") and isinstance(prompt, str):
        event["prompt"] = _user_text(prompt)
    return normalize_event(event, "antigravity", config)


def sync_antigravity(config: Config, windows_home: Path | None = None) -> tuple[int, int]:
    """Backfill both surfaces, including only the explicitly selected Windows user."""
    homes = [Path.home()]
    if windows_home is not None:
        if not (windows_home / ".gemini").is_dir():
            raise ValueError(f"No .gemini directory in {windows_home}.")
        homes.append(windows_home)
    inserted = examined = 0
    with EventStore(config.state_dir) as store:
        for home in homes:
            for app in APP_DIRS:
                brain = home / ".gemini" / app / "brain"
                for logs in sorted(brain.glob("*/.system_generated/logs")):
                    if not logs.resolve().is_relative_to(brain.resolve()):
                        continue
                    count, timestamp = _ingest_transcript(store, config, logs, logs.parents[1].name)
                    inserted += count
                    examined += int(bool(timestamp))
    return inserted, examined
