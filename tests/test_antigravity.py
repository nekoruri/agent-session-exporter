from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_session_exporter.cli import run
from agent_session_exporter.core import EventStore
from agent_session_exporter.hooks import antigravity_hooks, install_local_hooks


def step(index: int, text: str, *, user: bool = False, **fields: object) -> dict:
    return {
        "step_index": index,
        "created_at": f"2026-12-01T02:03:{index:02d}Z",
        "type": "USER_INPUT" if user else "PLANNER_RESPONSE",
        "source": "USER_EXPLICIT" if user else "MODEL",
        "status": "DONE",
        "content": text,
        **fields,
    }


def transcript(home: Path, app: str, session: str, *rows: dict) -> Path:
    logs = home / ".gemini" / app / "brain" / session / ".system_generated/logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "transcript.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


class AntigravityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.windows = self.home / "Windows User"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.config = self.home / "config.toml"
        self.config.write_text(
            f'vault_path = "{self.home}/vault"\nstate_dir = "{self.home}/state"\n'
            'device_id = "test"\npath_timezone = "UTC"\n',
            encoding="utf-8",
        )

    def cli(self, *args: str, payload: dict | None = None) -> str:
        data = json.dumps(payload, ensure_ascii=False).encode()
        with (
            patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="ascii")),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(run(["--config", str(self.config), *args]), 0)
        return output.getvalue()

    def test_native_hooks_preserve_other_groups_and_direct_handlers(self) -> None:
        target = self.home / ".gemini/config/hooks.json"
        target.parent.mkdir(parents=True)
        other = {"Stop": [{"command": "other"}]}
        target.write_text(json.dumps({"existing": other}), encoding="utf-8-sig")
        for count in (1, 0):
            self.assertEqual(install_local_hooks("antigravity"), (target, count))
        settings = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(settings.pop("existing"), other)
        self.assertEqual(settings, json.loads(self.cli("hooks", "--source", "antigravity")))
        self.assertEqual(settings["agent-session-exporter"]["Stop"], [
            {"type": "command", "command": "ase capture --source antigravity"}
        ])

    def test_windows_hook_targets_current_wsl_and_quotes_paths(self) -> None:
        (self.windows / ".gemini").mkdir(parents=True)
        args = ("--source", "antigravity", "--windows-home", str(self.windows),
                "--executable", "/home/some user/bin/ase")
        with patch.dict(os.environ, WSL_DISTRO_NAME="Ubuntu-24.04"):
            preview = json.loads(self.cli("hooks", *args))
            self.cli("install-hooks", *args)
            with self.assertRaises(ValueError):
                antigravity_hooks('/bin/ase" & other', via_wsl=True)
        installed = self.windows / ".gemini/config/hooks.json"
        self.assertEqual(json.loads(installed.read_text()), preview)
        self.assertEqual(preview["agent-session-exporter"]["Stop"][0]["command"],
                         'wsl.exe --distribution Ubuntu-24.04 --exec '
                         '"/home/some user/bin/ase" capture --source antigravity')

    def test_backfill_deduplicates_copies_and_keeps_appended_turns_after_log_removal(self) -> None:
        rows = [step(0, "質問", user=True), step(2, "回答")]
        transcript(self.home, "antigravity", "shared", *rows)
        transcript(self.home, "antigravity-cli", "shared", *rows)
        app = transcript(self.windows, "antigravity", "app", *rows)
        args = ("antigravity-sync", "--windows-home", str(self.windows))
        self.assertIn("inserted=4", self.cli(*args))
        self.assertFalse((self.home / "vault").exists())
        self.assertIn("written=2", self.cli(*args, "--sync"))
        self.assertIn("inserted=0", self.cli(*args))
        transcript(self.home, "antigravity-cli", "shared", *rows,
                   step(3, "質問", user=True), step(4, "続き"))
        self.assertIn("inserted=2", self.cli(*args))
        app.unlink()
        self.assertIn("written=1 unchanged=1", self.cli("sync"))
        notes = list((self.home / "vault").rglob("*.md"))
        self.assertEqual(len(notes), 2)
        note = next(p for p in notes if "shared" in p.name).read_text()
        self.assertIn('started_at: "2026-12-01T02:03:00Z"', note)
        self.assertIn('updated_at: "2026-12-01T02:03:04Z"', note)
        self.assertEqual(note.count("## User"), 2)
        self.assertIn("続き", note)

    def test_copies_resumed_separately_keep_both_replies_at_the_same_index(self) -> None:
        question = step(0, "質問", user=True)
        transcript(self.home, "antigravity", "fork", question, step(2, "アプリの回答"))
        transcript(self.home, "antigravity-cli", "fork", question, step(2, "CLIの回答"))
        self.assertIn("inserted=3", self.cli("antigravity-sync", "--sync"))
        note = next((self.home / "vault").rglob("*.md")).read_text()
        self.assertEqual(note.count("## User"), 1)
        self.assertIn("アプリの回答", note)
        self.assertIn("CLIの回答", note)

    def test_stop_imports_only_completed_visible_steps_and_redacts_before_storage(self) -> None:
        secret = "ghp_" + "a" * 36
        question = step(0, "<USER_REQUEST>\n設計は？\n</USER_REQUEST>\n"
                           "<ADDITIONAL_METADATA>omit</ADDITIONAL_METADATA>", user=True)
        path = transcript(
            self.home, "antigravity-cli", "cli", question,
            step(1, "omit", type="SYSTEM_MESSAGE"),
            step(2, "omit", type="GENERIC"),
            step(3, "omit", status="RUNNING"),
            step(4, "omit", truncated_fields=["content"]),
            step(5, "末尾", thinking="omit", tool_calls=[{"args": "omit"}]),
            step(6, "omit", truncated_fields=["content"]),
            step(7, "omit", truncated_fields=True),
        )
        path.with_name("transcript_full.jsonl").write_text(
            json.dumps(step(4, "全文 " + secret)) + "\n", encoding="utf-8"
        )
        with path.open("ab") as stream:
            stream.write(b'null\n{"content": "\xff')
        payload = {
            "conversationId": "cli", "hookEventName": "Stop",
            "transcriptPath": str(path), "workspacePaths": [str(self.home / "project")],
            "lastUserInput": "omit", "error": "omit",
        }
        for _ in range(2):
            self.assertEqual(self.cli("capture", "--source", "antigravity", payload=payload), "{}\n")
        self.assertIn("inserted=0", self.cli("antigravity-sync"))
        with EventStore(self.home / "state") as store:
            events = store.session_events("antigravity", "test", "cli")
        self.assertEqual(len(events), 4)
        note = next((self.home / "vault").rglob("*.md")).read_text()
        self.assertIn("# 設計は？", note)
        self.assertIn('project: "project"', note)
        self.assertIn('status: "stopped"', note)
        self.assertIn("全文 [REDACTED]", note)
        self.assertLess(note.index("全文"), note.index("末尾"))
        for content in (str(events), note):
            self.assertNotIn("omit", content)
            self.assertNotIn(secret, content)
            self.assertNotIn("USER_REQUEST", content)

    def test_windows_stop_maps_paths_and_ignores_subagent(self) -> None:
        path = transcript(self.windows, "antigravity", "native", step(0, "確認", user=True))
        payload = {
            "hookEventName": "Stop", "conversationId": "native",
            "transcriptPath": r"C:\Users\me\transcript.jsonl", "cwd": r"D:\my project",
        }
        with patch("agent_session_exporter.antigravity.subprocess.check_output") as command:
            command.side_effect = [str(path) + "\n", str(self.home / "my project") + "\n"]
            self.cli("capture", "--source", "antigravity",
                     payload={**payload, "rootConversationId": "root"})
            command.assert_not_called()
            self.cli("capture", "--source", "antigravity", payload=payload)
            self.assertEqual([call.args[0] for call in command.call_args_list], [
                ["wslpath", "-u", payload["transcriptPath"]], ["wslpath", "-u", payload["cwd"]]
            ])
        note = next((self.home / "vault").rglob("*.md")).read_text()
        self.assertIn("# 確認", note)
        self.assertIn('project: "my project"', note)

    def test_mismatched_conversation_and_ide_are_not_imported(self) -> None:
        payload = {"conversationId": "one", "hookEventName": "Stop"}
        path = transcript(self.home, "antigravity", "two", step(0, "other", user=True))
        with self.assertRaisesRegex(ValueError, "conversationId"):
            self.cli("capture", "--source", "antigravity", payload={
                **payload, "transcriptPath": str(path),
            })
        ide = transcript(self.home, "antigravity-ide", "one", step(0, "other", user=True))
        self.cli("capture", "--source", "antigravity", payload={
            **payload, "transcriptPath": str(ide),
        })
        with EventStore(self.home / "state") as store:
            self.assertEqual(store.list_events(), [])

    def test_missing_transcript_uses_prompt_and_respects_deferred_sync(self) -> None:
        with self.config.open("a") as stream:
            stream.write("sync_on_capture = false\n")
        self.cli("capture", "--source", "antigravity", payload={
            "conversationId": "fallback", "hookEventName": "Stop",
            "lastUserInput": "未保存の質問", "terminationReason": "ERROR",
            "workspacePaths": ["/one", "/two"],
        })
        self.assertFalse((self.home / "vault").exists())
        self.cli("sync")
        note = next((self.home / "vault").rglob("*.md")).read_text()
        self.assertIn('project: "unknown"', note)
        self.assertIn('status: "failed"', note)
        self.assertIn("# 未保存の質問", note)
