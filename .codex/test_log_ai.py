"""Focused regression tests for the Codex session logger."""

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("codex_log_ai", Path(__file__).with_name("log_ai.py"))
log_ai = importlib.util.module_from_spec(spec)
spec.loader.exec_module(log_ai)
claude_spec = importlib.util.spec_from_file_location(
    "claude_log_ai", Path(__file__).parents[1] / ".claude" / "hooks" / "log_ai.py"
)
claude_log_ai = importlib.util.module_from_spec(claude_spec)
claude_spec.loader.exec_module(claude_log_ai)


class CodexLoggerTests(unittest.TestCase):
    def test_log_matches_claude_markdown_format(self):
        class FixedDateTime:
            @staticmethod
            def now():
                from datetime import datetime

                return datetime(2026, 9, 30, 12, 0, 0)

        parsed = {
            "tool_calls": [{"tool": "Bash", "input": {"command": "git status"}}],
            "final_response": "Finished the change.",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.object(log_ai, "datetime", FixedDateTime), patch.object(
                claude_log_ai, "datetime", FixedDateTime
            ):
                codex_file = log_ai.write_log(root / "codex", "session-123", "Check this", parsed)
                claude_file = claude_log_ai.write_log(root / "claude", "session-123", "Check this", parsed)
            self.assertEqual(codex_file.name, claude_file.name)
            self.assertEqual(codex_file.read_text(encoding="utf-8"), claude_file.read_text(encoding="utf-8"))

    def test_hook_config_has_prompt_and_stop_commands(self):
        config = json.loads(Path(__file__).with_name("hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(set(config["hooks"]), {"UserPromptSubmit", "Stop"})
        for event, action in (("UserPromptSubmit", "prompt"), ("Stop", "stop")):
            command = config["hooks"][event][0]["hooks"][0]
            self.assertEqual(command["commandWindows"], f'python ".codex/log_ai.py" {action}')

    def test_native_codex_transcript_logs_like_claude(self):
        prompt = (
            "# Context from my IDE setup:\n\n## Active file: instructions.md\n\n"
            "## Open tabs:\n- instructions.md: instructions.md\n\n## My request:\nCheck this"
        )
        calls = [
            {"type": "function_call", "name": "Bash", "arguments": '{"command":"git status"}'},
            {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"},
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for length in (999, 1000, 1001, 5000):
                with self.subTest(length=length):
                    response = "Done.\n\n" + "x" * (length - 7)
                    codex_entries = [
                        {"type": "response_item", "payload": item}
                        for item in [
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]},
                            *calls,
                            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": response}]},
                        ]
                    ]
                    claude_entries = [
                        {"message": {"role": "user", "content": [{"type": "text", "text": prompt}]}},
                        {"message": {"role": "assistant", "content": [
                            {"type": "tool_use", "name": "Bash", "input": {"command": "git status"}},
                            {"type": "tool_use", "name": "apply_patch", "input": {"arguments": calls[1]["input"]}},
                            {"type": "text", "text": response},
                        ]}},
                    ]
                    parsed = []
                    for name, logger, entries in (
                        ("codex", log_ai, codex_entries),
                        ("claude", claude_log_ai, claude_entries),
                    ):
                        transcript = root / f"{name}.jsonl"
                        transcript.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
                        parsed.append(logger.parse_transcript(str(transcript)))
                    self.assertEqual(parsed[0]["user_messages"], [prompt])
                    self.assertEqual(parsed[0]["final_response"], response)
                    self.assertEqual(len(parsed[0]["tool_calls"]), 2)
                    with patch.object(log_ai, "datetime", wraps=claude_log_ai.datetime) as fixed_time:
                        fixed_time.now.return_value = claude_log_ai.datetime(2026, 10, 1, 12, 0, 0)
                        with patch.object(claude_log_ai, "datetime", fixed_time):
                            codex_file = log_ai.write_log(root / "codex", "session-123", prompt, parsed[0])
                            claude_file = claude_log_ai.write_log(root / "claude", "session-123", prompt, parsed[1])
                    content = codex_file.read_text(encoding="utf-8")
                    self.assertEqual(content, claude_file.read_text(encoding="utf-8"))
                    self.assertIn(prompt, content)
                    self.assertEqual("_(truncated" in content, length > 1000)

    def test_json_string_tool_arguments_are_summarised(self):
        lines = log_ai.summarise_tool_calls(
            [{"tool": "Bash", "input": '{"command":"git status"}'}]
        )
        self.assertEqual(lines, ["- **Bash:** `git status`"])

    def test_exec_wrapper_shows_commands_and_patch_files(self):
        patch_text = "*** Begin Patch\n*** Update File: docs/design.md\n@@\n-old\n+new\n*** Add File: notes.md\n+Hello\n*** End Patch"
        script = (
            'const results = await Promise.allSettled(['
            'tools.exec_command({cmd:"git status",max_output_tokens:1000}),'
            'tools.exec_command({cmd:"rg --files"})]);'
            f'await tools.apply_patch({json.dumps(patch_text)});'
        )
        self.assertEqual(log_ai.summarise_tool_calls([{"tool": "exec", "input": script}]), [
            "- **Bash:** `git status`",
            "- **Bash:** `rg --files`",
            "- **Edit:** `docs/design.md`",
            "- **Write:** `notes.md`",
        ])

    def test_exec_wrapper_with_json_keys_shows_command(self):
        script = 'text(await tools.exec_command({"cmd":"git status --short","workdir":"."}));'
        self.assertEqual(log_ai.summarise_tool_calls([{"tool": "exec", "input": script}]), [
            "- **Bash:** `git status --short`",
        ])

    def test_clarification_reply_is_readable_without_changing_other_prompts(self):
        prompt = '<send_user_message_question_reply>\n' + json.dumps([
            {"questionItemId": "internal-id", "question": "Accept policies 2–7?", "answer": "Accept all six"},
            {"question": "Keep legacy games?", "answer": "Yes"},
        ]) + '\n</send_user_message_question_reply>'
        parsed = {"tool_calls": [], "final_response": "Done"}
        with tempfile.TemporaryDirectory() as temp_dir:
            content = log_ai.write_log(Path(temp_dir), "session", prompt, parsed).read_text(encoding="utf-8")
        self.assertIn("**Question:** Accept policies 2–7?\n\n**Answer:** Accept all six", content)
        self.assertIn("**Question:** Keep legacy games?\n\n**Answer:** Yes", content)
        self.assertNotIn("internal-id", content)
        self.assertNotIn("send_user_message_question_reply", content)

    def test_question_tool_and_direct_codex_commands_are_readable(self):
        self.assertEqual(log_ai.summarise_tool_calls([
            {"tool": "exec_command", "input": {"cmd": "git status"}},
            {"tool": "request_user_input_async", "input": {"questions": [{"title": "Accept policies 2–7?", "options": ["Yes", "No"]}]}},
        ]), ["- **Bash:** `git status`", "- **Question:** Accept policies 2–7?"])

    def test_unrecognised_exec_and_malformed_reply_preserve_evidence(self):
        self.assertTrue(log_ai.summarise_tool_calls([{"tool": "exec", "input": "text(42)"}]))
        prompt = "<send_user_message_question_reply>invalid</send_user_message_question_reply>"
        self.assertEqual(log_ai.format_prompt(prompt), prompt)

    def test_log_commit_excludes_previously_staged_work(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)

            def git(*args):
                return subprocess.run(
                    ["git", "-c", f"safe.directory={repo}", *args],
                    cwd=repo,
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=10,
                ).stdout.strip()

            git("init", "-q")
            git("config", "user.name", "Codex Hook Test")
            git("config", "user.email", "codex-hook-test@example.invalid")
            git("config", "commit.gpgsign", "false")
            staged = repo / "work.txt"
            staged.write_text("user work", encoding="utf-8")
            git("add", "work.txt")
            log_dir = repo / "ai_log"
            log_dir.mkdir()
            log_file = log_dir / "session.md"
            log_file.write_text("# AI Session Log\n", encoding="utf-8")

            log_ai.git_commit(repo, log_file)

            self.assertEqual(git("show", "--pretty=format:", "--name-only", "HEAD"), "ai_log/session.md")
            self.assertEqual(git("diff", "--cached", "--name-only"), "work.txt")


if __name__ == "__main__":
    unittest.main()
