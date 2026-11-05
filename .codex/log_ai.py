#!/usr/bin/env python3
"""Log Codex prompts and responses to ai_log/ (configured in .codex/hooks.json)."""

import json
import ast
import hashlib
import os
import re
import sys
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

TEMP_PROMPTS_DIR = Path(tempfile.gettempdir()) / "codex_ai_prompts"
TEMP_LOCKS_DIR = Path(tempfile.gettempdir()) / "codex_ai_locks"
RETRY_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 0.25
GIT_COMMAND_TIMEOUT_SECONDS = 30
LOCK_TIMEOUT_SECONDS = 60


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def repository_key(repo_root: Path) -> str:
    normalized = os.path.normcase(str(repo_root.resolve()))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def prompt_file(repo_root: Path, session_id: str) -> Path:
    session_key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return TEMP_PROMPTS_DIR / repository_key(repo_root) / f"{session_key}.txt"


def save_prompt(repo_root: Path, session_id: str, prompt: str):
    write_atomic(prompt_file(repo_root, session_id), prompt)


def pop_prompt(repo_root: Path, session_id: str) -> str:
    filename = prompt_file(repo_root, session_id)
    try:
        prompt = filename.read_text(encoding="utf-8")
        filename.unlink()
        return prompt
    except FileNotFoundError:
        return "_(prompt not captured)_"


@contextmanager
def repository_lock(repo_root: Path):
    """Serialize hook Git transactions for one repository."""
    TEMP_LOCKS_DIR.mkdir(parents=True, exist_ok=True)
    lock_file = open(TEMP_LOCKS_DIR / f"{repository_key(repo_root)}.lock", "a+b")
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS

    if os.name == "nt":
        import msvcrt

        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        while True:
            try:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    lock_file.close()
                    raise TimeoutError("Timed out waiting for the repository log lock")
                time.sleep(RETRY_DELAY_SECONDS)
        try:
            yield
        finally:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            lock_file.close()
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    lock_file.close()
                    raise TimeoutError("Timed out waiting for the repository log lock")
                time.sleep(RETRY_DELAY_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            lock_file.close()


def write_atomic(filename: Path, content: str):
    """Write content completely, then replace the destination in one step."""
    filename.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{filename.name}.", suffix=".tmp", dir=str(filename.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_name, filename)
        temp_name = None
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def parse_transcript(transcript_path: str) -> dict:
    """
    Parse a Claude Code JSONL transcript and extract:
      - The latest user message text
      - All tool calls with their inputs
      - Claude's final assistant text response

    Claude Code transcript entries look like:
      {"type": "assistant", "message": {"role": "assistant", "content": [...]}, ...}
      {"type": "user",      "message": {"role": "user",      "content": [...]}, ...}

    Older / alternate formats may have role/content at the top level, so we
    try both layouts.
    """
    tool_calls = []
    assistant_texts = []
    user_messages = []

    if not transcript_path:
        return {
            "user_messages": [],
            "tool_calls": [],
            "final_response": "",
        }

    try:
        with open(transcript_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if not isinstance(entry, dict):
                    continue

                # Native Codex rollouts wrap response items in payload.
                if entry.get("type") == "response_item" and isinstance(entry.get("payload"), dict):
                    entry = {"item": entry["payload"]}

                # ── Resolve role & content ────────────────────────────────
                # Primary layout: {type, message: {role, content}}
                msg = entry.get("message")
                if isinstance(msg, dict):
                    role = msg.get("role", "")
                    content = msg.get("content", [])
                else:
                    # Fallback: role/content at top level
                    role = entry.get("role", "")
                    content = entry.get("content", [])
                # ─────────────────────────────────────────────────────────

                # Content can be a plain string
                if isinstance(content, str):
                    if role == "user":
                        user_messages.append(content)
                    elif role == "assistant":
                        assistant_texts.append(content)
                    continue

                if not isinstance(content, list):
                    continue

                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type", "")

                    if role == "user" and btype == "text":
                        text = block.get("text", "").strip()
                        if text:
                            user_messages.append(text)

                    elif role == "assistant" and btype == "text":
                        text = block.get("text", "").strip()
                        if text:
                            assistant_texts.append(text)

                    elif btype in ("tool_use", "function_call"):
                        name = block.get("name", "unknown")
                        inp = block.get("input", block.get("arguments", {}))
                        tool_calls.append({"tool": name, "input": inp})

                # Codex transcript entries can expose response items at the
                # top level instead of Claude's message/content structure.
                item = entry.get("item")
                if isinstance(item, dict):
                    item_type = item.get("type", "")
                    role = item.get("role", "")
                    item_content = item.get("content", [])
                    if isinstance(item_content, str):
                        if role == "user":
                            user_messages.append(item_content.strip())
                        elif role == "assistant":
                            assistant_texts.append(item_content.strip())
                    elif isinstance(item_content, list):
                        for block in item_content:
                            if not isinstance(block, dict):
                                continue
                            text = block.get("text", block.get("value", ""))
                            if not isinstance(text, str) or not text.strip():
                                continue
                            if role == "user" or item_type in ("input_text", "user_message"):
                                user_messages.append(text.strip())
                            elif role == "assistant" or item_type in ("output_text", "assistant_message"):
                                assistant_texts.append(text.strip())

                    if item_type in ("function_call", "tool_call", "custom_tool_call"):
                        tool_calls.append({
                            "tool": item.get("name", item.get("call_id", "unknown")),
                            "input": item.get("arguments", item.get("input", {})),
                        })

    except FileNotFoundError:
        pass

    return {
        "user_messages": user_messages,
        "tool_calls": tool_calls,
        "final_response": assistant_texts[-1] if assistant_texts else "",
    }


def format_prompt(prompt: str) -> str:
    """Display app clarification replies as questions and answers."""
    prompt = prompt.strip()
    opening = "<send_user_message_question_reply>"
    closing = "</send_user_message_question_reply>"
    if not (prompt.startswith(opening) and prompt.endswith(closing)):
        return prompt
    try:
        replies = json.loads(prompt[len(opening):-len(closing)])
    except json.JSONDecodeError:
        return prompt
    if not isinstance(replies, list) or not replies or any(
        not isinstance(reply, dict)
        or not isinstance(reply.get("question"), str)
        or not isinstance(reply.get("answer"), str)
        for reply in replies
    ):
        return prompt
    return "\n\n".join(
        f"**Question:** {reply['question']}\n\n**Answer:** {reply['answer']}"
        for reply in replies
    )


def summarise_exec(script: str) -> list[str]:
    """Read literal tool inputs from JS wrappers without executing code."""
    literal = r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')'''
    calls = list(re.finditer(r"\btools\.(\w+)\s*\(", script))
    lines = []
    for index, call in enumerate(calls):
        name = call.group(1)
        end = calls[index + 1].start() if index + 1 < len(calls) else len(script)
        arguments = script[call.end():end]
        if name == "exec_command":
            match = re.search(r"(?:\bcmd|[\"']cmd[\"'])\s*:\s*" + literal, arguments)
        elif name == "apply_patch":
            match = re.match(r"\s*" + literal, arguments)
        else:
            match = None
        if match:
            try:
                value = ast.literal_eval(match.group(1))
            except (ValueError, SyntaxError):
                match = None
        if match:
            inp = {"cmd": value} if name == "exec_command" else {"arguments": value}
            lines.extend(summarise_tool_calls([{"tool": name, "input": inp}]))
        else:
            # Keep unfamiliar/dynamic calls visible rather than silently dropping them.
            preview = " ".join(arguments.split())[:100]
            lines.append(f"- **{name}:** `{preview}`")
    return lines


def summarise_tool_calls(tool_calls: list) -> list[str]:
    """Return human-readable bullet lines for each tool call."""
    lines = []
    for tc in tool_calls:
        tool = tc["tool"]
        inp = tc["input"]
        if isinstance(inp, str):
            try:
                inp = json.loads(inp)
            except json.JSONDecodeError:
                inp = {"arguments": inp}
        if not isinstance(inp, dict):
            inp = {"arguments": inp}

        if tool == "exec" and isinstance(inp.get("arguments"), str):
            wrapped = summarise_exec(inp["arguments"])
            lines.extend(wrapped or [f"- **exec:** `{' '.join(inp['arguments'].split())[:120]}`"])
        elif tool in ("Bash", "exec_command"):
            cmd = inp.get("command", inp.get("cmd", "")).strip().replace("\n", " ")
            lines.append(f"- **Bash:** `{cmd[:120]}`")
        elif tool == "apply_patch" and isinstance(inp.get("arguments"), str) and re.search(
            r"^\*\*\* (?:Add|Update|Delete) File: ", inp["arguments"], re.MULTILINE
        ):
            for action, fp in re.findall(
                r"^\*\*\* (Add|Update|Delete) File: (.+)$", inp["arguments"], re.MULTILINE
            ):
                label = {"Add": "Write", "Update": "Edit", "Delete": "Delete"}[action]
                lines.append(f"- **{label}:** `{fp.strip()}`")
        elif tool == "request_user_input_async":
            for question in inp.get("questions", []):
                lines.append(f"- **Question:** {question.get('title', '?')}")
        elif tool in ("Write", "Create"):
            fp = inp.get("file_path", inp.get("path", "?"))
            lines.append(f"- **{tool}:** `{fp}`")
        elif tool in ("Edit", "MultiEdit", "StrReplace"):
            fp = inp.get("file_path", inp.get("path", "?"))
            lines.append(f"- **Edit:** `{fp}`")
        elif tool == "Read":
            fp = inp.get("file_path", inp.get("path", "?"))
            lines.append(f"- **Read:** `{fp}`")
        elif tool in ("Glob", "Grep"):
            pattern = inp.get("pattern", inp.get("glob", "?"))
            lines.append(f"- **{tool}:** `{pattern}`")
        elif tool == "WebFetch":
            url = inp.get("url", "?")
            lines.append(f"- **WebFetch:** {url}")
        elif tool == "WebSearch":
            q = inp.get("query", "?")
            lines.append(f"- **WebSearch:** {q}")
        else:
            lines.append(f"- **{tool}:** {json.dumps(inp)[:100]}")
    return lines


def write_log(log_dir: Path, session_id: str, prompt: str, parsed: dict):
    """Write the markdown log file."""
    log_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    short_id = session_id[:8] if session_id else "unknown"
    filename = log_dir / f"{ts}_{short_id}.md"

    tool_lines = summarise_tool_calls(parsed["tool_calls"])
    tool_section = "\n".join(tool_lines) if tool_lines else "_No tools used._"

    # Trim the final response for the log (cap at ~1 000 chars)
    final = parsed["final_response"].strip()
    if len(final) > 1000:
        final = final[:1000] + "\n\n_(truncated — see full transcript for details)_"

    content = f"""# AI Session Log

**Date:** {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
**Session ID:** `{session_id}`

---

## User Prompt

{format_prompt(prompt)}

---

## Tools Used

{tool_section}

---

## AI Summary

{final if final else "_No summary available._"}
"""

    last_error = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            write_atomic(filename, content)
            return filename
        except OSError as error:
            last_error = error
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(RETRY_DELAY_SECONDS)

    raise OSError(f"Unable to write AI log after {RETRY_ATTEMPTS} attempts") from last_error


def _git_commit_unlocked(repo_root: Path, log_file: Path):
    """Stage and commit the log file, retrying transient Git failures."""
    rel = log_file.relative_to(repo_root)

    def run(cmd):
        last_result = None
        last_error = None
        for attempt in range(RETRY_ATTEMPTS):
            try:
                result = subprocess.run(
                    cmd,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=GIT_COMMAND_TIMEOUT_SECONDS,
                )
                last_result = result
                if result.returncode == 0:
                    return result
                last_error = result.stderr.strip() or result.stdout.strip()
            except (OSError, subprocess.TimeoutExpired) as error:
                last_error = str(error)
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(RETRY_DELAY_SECONDS)

        if last_result is not None:
            print(
                f"Git command failed after {RETRY_ATTEMPTS} attempts: {last_error}",
                file=sys.stderr,
            )
        else:
            print(
                f"Git command could not run after {RETRY_ATTEMPTS} attempts: {last_error}",
                file=sys.stderr,
            )
        return None

    # Some managed/cloud-synced workspaces are owned by a different Windows
    # identity. Scope the trust exception to this repository and this hook's
    # Git operations instead of changing the user's global Git configuration.
    git = ["git", "-c", f"safe.directory={repo_root}"]

    # Check we're inside a git repo
    result = run(git + ["rev-parse", "--is-inside-work-tree"])
    if result is None:
        print("Not a git repo — skipping commit/push.", file=sys.stderr)
        return

    if run(git + ["add", str(rel)]) is None:
        return
    # Also stage the .gitkeep so ai_log/ is always tracked
    gitkeep = repo_root / "ai_log" / ".gitkeep"
    if gitkeep.exists():
        if run(git + ["add", str(gitkeep.relative_to(repo_root))]) is None:
            return

    commit_msg = f"ai_log: record session {log_file.stem}"
    if run(git + ["commit", "-m", commit_msg, "--", "ai_log/"]) is None:
        return

    print(f"✅ ai_log committed: {rel}", file=sys.stderr)

def git_commit(repo_root: Path, log_file: Path):
    """Stage and commit one log without overlapping another hook process."""
    with repository_lock(repo_root):
        _git_commit_unlocked(repo_root, log_file)


# ──────────────────────────────────────────────
# Entry points
# ──────────────────────────────────────────────

def handle_prompt():
    """Called on UserPromptSubmit — save the prompt for later."""
    data = json.loads(sys.stdin.read())
    session_id = data.get("session_id", "")
    prompt = data.get("prompt", "").strip()

    if prompt and session_id:
        repo_root = Path(data.get("cwd", os.getcwd()))
        save_prompt(repo_root, session_id, prompt)


def handle_stop():
    """Called on Stop — write the log and commit it."""
    data = json.loads(sys.stdin.read())

    # Avoid re-triggering if a Stop hook is already running
    if data.get("stop_hook_active"):
        return

    session_id = data.get("session_id", "")
    transcript_path = data.get("transcript_path", "")
    cwd = data.get("cwd", os.getcwd())
    repo_root = Path(cwd)
    log_dir = repo_root / "ai_log"

    # Retrieve the prompt saved during UserPromptSubmit
    prompt = pop_prompt(repo_root, session_id)

    parsed = parse_transcript(transcript_path)

    # Codex supplies the latest assistant response directly on Stop. Claude
    # does not, so this is only a fallback for Codex hook payloads.
    last_assistant_message = data.get("last_assistant_message")
    if last_assistant_message and not parsed["final_response"]:
        parsed["final_response"] = last_assistant_message

    # Fall back to transcript's first user message if prompt wasn't captured
    if prompt == "_(prompt not captured)_" and parsed["user_messages"]:
        prompt = parsed["user_messages"][0]

    log_file = write_log(log_dir, session_id, prompt, parsed)
    git_commit(repo_root, log_file)


def handle_debug():
    """
    Debug helper — parse a transcript and print what was extracted.
    Usage:  python3 log_ai.py debug /path/to/transcript.jsonl
    """
    if len(sys.argv) < 3:
        print("Usage: python3 log_ai.py debug <transcript_path>", file=sys.stderr)
        sys.exit(1)
    transcript_path = sys.argv[2]
    parsed = parse_transcript(transcript_path)
    print(f"User messages found : {len(parsed['user_messages'])}")
    for i, m in enumerate(parsed["user_messages"], 1):
        print(f"  [{i}] {m[:120]}")
    print(f"\nTool calls found    : {len(parsed['tool_calls'])}")
    for tc in parsed["tool_calls"]:
        print(f"  {tc['tool']} — {str(tc['input'])[:80]}")
    print(f"\nFinal response      : {parsed['final_response'][:300] if parsed['final_response'] else '(none)'}")


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────

if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if action == "prompt":
            handle_prompt()
        elif action == "stop":
            handle_stop()
        elif action == "debug":
            handle_debug()
        else:
            print(f"Unknown action: {action}", file=sys.stderr)
            sys.exit(1)
    except Exception as e:
        # Never crash loudly — hooks should be transparent
        print(f"[log_ai.py] Error: {e}", file=sys.stderr)
