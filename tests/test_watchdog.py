#!/usr/bin/env python3
"""Unit tests for agy-anti-drift watchdog and statusline hooks.

Run via:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_SCRIPT = REPO_ROOT / "scripts" / "watchdog.py"
STATUSLINE_SCRIPT = REPO_ROOT / "scripts" / "statusline.py"
CONTRIBUTE_SCRIPT = REPO_ROOT / "scripts" / "contribute.py"

VALID_PRE_TOOL_KEYS = {"decision", "reason", "permissionOverrides", "overwrite"}
VALID_PRE_TOOL_DECISIONS = {
    "allow",
    "deny",
    "ask",
    "force_ask",
    "auto_approve",
    "deny_unless_prior_grant",
}
VALID_POST_TOOL_KEYS = {"overwriteResult"}
VALID_PRE_INVOCATION_KEYS = {"injectSteps", "terminationBehavior"}
VALID_TERMINATION_BEHAVIORS = {"", "terminate"}
VALID_INJECT_STEP_KEYS = {"systemMessage", "userMessage", "errorMessage"}

ESCAPE_HATCH_TOOLS = [
    "read_file",
    "send_message",
    "ask_question",
    "update_steps",
    "post_message",
    "read_board",
    "swarm_wait",
    "manage_task",
    "manage_subagents",
    "mcp_agy-fast_fast_batch_search",
    "mcp_agy-fast_fast_quick_outline",
    "mcp_agy-fast_fast_read_slices",
]


def assert_strict_protojson(
    testcase: unittest.TestCase, hook_subcmd: str, payload: Any
) -> dict[str, Any]:
    """Validate strict AGY camelCase protojson schema per docs/hooks.md."""
    testcase.assertIsInstance(
        payload, dict, f"{hook_subcmd} stdout must be a JSON object, got {type(payload)}"
    )

    # Disallow snake_case top-level keys or invalid Claude-Code-style keys.
    for key in payload:
        testcase.assertNotIn(
            "_",
            key,
            f"{hook_subcmd} emitted non-camelCase top-level key {key!r}",
        )
        testcase.assertNotEqual(
            key,
            "additionalContext",
            f"{hook_subcmd} emitted invalid AGY key 'additionalContext'",
        )

    if hook_subcmd == "post-tool":
        unknown = set(payload.keys()) - VALID_POST_TOOL_KEYS
        testcase.assertFalse(
            unknown, f"post-tool emitted unknown keys: {sorted(unknown)}"
        )
        # Our watchdog must NEVER overwrite real tool output.
        testcase.assertNotIn(
            "overwriteResult",
            payload,
            "post-tool must NEVER emit overwriteResult",
        )
        testcase.assertEqual(payload, {}, "post-tool must always emit {}")

    elif hook_subcmd == "pre-invocation":
        unknown = set(payload.keys()) - VALID_PRE_INVOCATION_KEYS
        testcase.assertFalse(
            unknown, f"pre-invocation emitted unknown keys: {sorted(unknown)}"
        )
        if "terminationBehavior" in payload:
            testcase.assertIn(
                payload["terminationBehavior"],
                VALID_TERMINATION_BEHAVIORS,
                f"invalid terminationBehavior: {payload['terminationBehavior']!r}",
            )
        if "injectSteps" in payload:
            steps = payload["injectSteps"]
            testcase.assertIsInstance(steps, list, "injectSteps must be a list")
            for idx, step in enumerate(steps):
                testcase.assertIsInstance(step, dict, f"injectSteps[{idx}] must be dict")
                step_keys = set(step.keys())
                testcase.assertTrue(
                    step_keys and step_keys.issubset(VALID_INJECT_STEP_KEYS),
                    f"injectSteps[{idx}] invalid keys: {sorted(step_keys)}",
                )
                if "systemMessage" in step:
                    sm = step["systemMessage"]
                    testcase.assertIsInstance(
                        sm,
                        dict,
                        "systemMessage step must be a nested object, not a plain string",
                    )
                    testcase.assertIn(
                        "systemMessage",
                        sm,
                        "systemMessage object must contain 'systemMessage' string",
                    )
                    testcase.assertIsInstance(sm["systemMessage"], str)
                    if "metadata" in sm:
                        testcase.assertIsInstance(sm["metadata"], dict)
                        if "user_markdown" in sm["metadata"]:
                            testcase.assertIsInstance(
                                sm["metadata"]["user_markdown"], str
                            )
                if "userMessage" in step:
                    testcase.assertIsInstance(step["userMessage"], str)
                if "errorMessage" in step:
                    em = step["errorMessage"]
                    testcase.assertIsInstance(em, dict)
                    testcase.assertIsInstance(em.get("userMessage"), str)

    elif hook_subcmd == "pre-tool":
        unknown = set(payload.keys()) - VALID_PRE_TOOL_KEYS
        testcase.assertFalse(
            unknown, f"pre-tool emitted unknown keys: {sorted(unknown)}"
        )
        if "decision" in payload:
            testcase.assertIn(
                payload["decision"],
                VALID_PRE_TOOL_DECISIONS,
                f"invalid pre-tool decision: {payload['decision']!r}",
            )
        if "reason" in payload:
            testcase.assertIsInstance(payload["reason"], str)
        if "permissionOverrides" in payload:
            testcase.assertIsInstance(payload["permissionOverrides"], list)
        if "overwrite" in payload:
            testcase.assertIsInstance(payload["overwrite"], dict)
    else:
        testcase.fail(f"Unknown hook subcommand for schema check: {hook_subcmd}")

    return payload


class WatchdogTestBase(unittest.TestCase):
    """Shared harness running watchdog.py and statusline.py in isolated temp dirs."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agy_anti_drift_test_")
        self.tmp_path = Path(self.tmp.name)
        self.state_dir = self.tmp_path / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.transcript_path = self.tmp_path / "transcript.jsonl"
        self.conv_id = "conv-test-0001"
        self._step_idx = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        # Strip any ambient anti-drift overrides from host shell.
        for k in list(env.keys()):
            if k.startswith("AGY_ANTI_DRIFT_") or k.startswith("AGY_DRIFT_"):
                env.pop(k, None)
        env["AGY_ANTI_DRIFT_STATE_DIR"] = str(self.state_dir)
        env["AGY_ANTI_DRIFT_MODE"] = "enforce"
        if extra:
            env.update(extra)
        return env

    def run_watchdog(
        self,
        subcmd: str,
        stdin_obj: Any = None,
        *,
        raw_stdin: str | None = None,
        env_extra: dict[str, str] | None = None,
        validate_schema: bool = True,
    ) -> tuple[int, dict[str, Any], str]:
        stdin_text = (
            raw_stdin
            if raw_stdin is not None
            else json.dumps(stdin_obj if stdin_obj is not None else {})
        )
        proc = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), subcmd],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=self.base_env(env_extra),
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"watchdog {subcmd} must always exit 0, got {proc.returncode}; stderr={proc.stderr!r}",
        )
        stdout = proc.stdout.strip()
        self.assertTrue(
            stdout,
            f"watchdog {subcmd} produced empty stdout; stderr={proc.stderr!r}",
        )
        parsed = json.loads(stdout)
        if validate_schema and subcmd in ("post-tool", "pre-invocation", "pre-tool"):
            assert_strict_protojson(self, subcmd, parsed)
        return proc.returncode, parsed, proc.stderr

    def post_tool(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        *,
        error: str | None = None,
        conv_id: str | None = None,
        transcript_path: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._step_idx += 1
        payload: dict[str, Any] = {
            "conversationId": conv_id or self.conv_id,
            "hookEventName": "PostToolUse",
            "stepIdx": self._step_idx,
            "transcriptPath": (
                str(self.transcript_path) if transcript_path is None else transcript_path
            ),
            "toolCall": {
                "id": f"toolu_{self._step_idx:04d}",
                "name": tool,
                "args": args or {},
            },
        }
        if error:
            payload["error"] = error
        _, out, _ = self.run_watchdog("post-tool", payload, env_extra=env_extra)
        return out

    def pre_invocation(
        self,
        invocation_num: int = 1,
        *,
        conv_id: str | None = None,
        transcript_path: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "conversationId": conv_id or self.conv_id,
            "hookEventName": "PreInvocation",
            "invocationNum": invocation_num,
            "initialNumSteps": self._step_idx,
            "transcriptPath": (
                str(self.transcript_path) if transcript_path is None else transcript_path
            ),
        }
        _, out, _ = self.run_watchdog("pre-invocation", payload, env_extra=env_extra)
        return out

    def pre_tool(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        *,
        conv_id: str | None = None,
        transcript_path: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._step_idx += 1
        payload = {
            "conversationId": conv_id or self.conv_id,
            "hookEventName": "PreToolUse",
            "stepIdx": self._step_idx,
            "transcriptPath": (
                str(self.transcript_path) if transcript_path is None else transcript_path
            ),
            "toolCall": {
                "id": f"toolu_{self._step_idx:04d}",
                "name": tool,
                "args": args or {},
            },
        }
        _, out, _ = self.run_watchdog("pre-tool", payload, env_extra=env_extra)
        return out

    def session_file(self, conv_id: str | None = None) -> Path:
        cid = conv_id or self.conv_id
        return self.state_dir / "sessions" / f"{cid}.json"

    def read_session(self, conv_id: str | None = None) -> dict[str, Any]:
        p = self.session_file(conv_id)
        return json.loads(p.read_text(encoding="utf-8"))

    def write_session(self, data: dict[str, Any], conv_id: str | None = None) -> None:
        p = self.session_file(conv_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def read_telemetry(self) -> list[dict[str, Any]]:
        ledger = self.state_dir / "watchdog_telemetry.jsonl"
        if not ledger.exists():
            return []
        rows = []
        for line in ledger.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    def append_visible_transcript(
        self, text: str, *, offset_sec: float = 0.0
    ) -> None:
        ts = datetime.now(timezone.utc) + timedelta(seconds=offset_sec)
        rec = {
            "step_index": self._step_idx + 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": "gemini-4-neon-high",
            "input_tokens": 5000,
            "cache_read_tokens": 2000,
            "output_tokens": 120,
            "content": text,
            "truncated_fields": [],
        }
        with self.transcript_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


class TestProtoJsonAndFailOpen(WatchdogTestBase):
    """Strict AGY camelCase protojson compliance and fail-open resilience."""

    def test_clean_hooks_emit_strict_protojson_and_exit_zero(self) -> None:
        self.assertEqual(self.post_tool("read_file", {"Path": "/tmp/a.py"}), {})
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        self.assertEqual(self.pre_invocation(invocation_num=1), {})
        out = self.pre_tool("read_file", {"Path": "/tmp/a.py"})
        self.assertNotEqual(out.get("decision"), "deny")

    def test_fail_open_on_empty_and_malformed_stdin(self) -> None:
        for subcmd in ("post-tool", "pre-invocation", "pre-tool"):
            for bad in ("", "   ", "{not valid json", "[]", "null", "123", '"hello"'):
                with self.subTest(subcmd=subcmd, raw=bad):
                    rc, out, _ = self.run_watchdog(subcmd, raw_stdin=bad)
                    self.assertEqual(rc, 0)
                    self.assertEqual(out, {})

    def test_fail_open_on_missing_transcript_and_corrupted_state(self) -> None:
        missing_tx = str(self.tmp_path / "does_not_exist" / "transcript.jsonl")
        self.assertEqual(
            self.post_tool("run_command", {"CommandLine": "ls"}, transcript_path=missing_tx),
            {},
        )
        # Corrupt session JSON on disk.
        self.session_file().write_text("{corrupt json", encoding="utf-8")
        self.assertEqual(
            self.post_tool("run_command", {"CommandLine": "pwd"}, transcript_path=missing_tx),
            {},
        )
        self.assertEqual(
            self.pre_invocation(invocation_num=1, transcript_path=missing_tx), {}
        )
        out = self.pre_tool("run_command", {"CommandLine": "pwd"}, transcript_path=missing_tx)
        self.assertNotEqual(out.get("decision"), "deny")

    def test_fail_open_on_unwritable_state_dir(self) -> None:
        blocker_file = self.tmp_path / "not_a_dir"
        blocker_file.write_text("file-blocking-dir", encoding="utf-8")
        env = {"AGY_ANTI_DRIFT_STATE_DIR": str(blocker_file)}
        for subcmd in ("post-tool", "pre-invocation", "pre-tool"):
            with self.subTest(subcmd=subcmd):
                rc, out, _ = self.run_watchdog(
                    subcmd,
                    {
                        "conversationId": "conv-unwritable",
                        "invocationNum": 2,
                        "toolCall": {"id": "t1", "name": "run_command", "args": {}},
                    },
                    env_extra=env,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(out, {})


class TestAdditionalLoopSignatures(WatchdogTestBase):
    """Exercise both new loop signatures through the actual hook commands."""

    def append_record(self, record):
        with self.transcript_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def monologue(self, count=3):
        for i in range(count):
            self.append_record({"role": "assistant", "content": f"Thinking again {i}"})

    def schema_errors(self):
        for i, error in enumerate(("AttributeError: unknown attribute", "KeyError: missing name", "ValidationError: bad field")):
            self.post_tool("run_command", {"CommandLine": f"probe_{i}"}, error=error)

    def test_monologue_no_tools_in_fresh_session(self):
        self.append_record({"type": "USER_INPUT", "content": "Find the cause"})
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=2), {})
        self.monologue(1)
        out = self.pre_invocation(invocation_num=3)
        self.assertIn("monologue_stall=3", json.dumps(out))
        self.assertEqual(self.read_session()["tool_count"], 0)
        self.assertEqual(self.pre_invocation(invocation_num=4), {})
        self.assertEqual(self.read_session()["soft_trips"], 1)

    def test_monologue_resets_on_user_and_tool_records(self):
        self.pre_invocation(invocation_num=0)
        self.monologue(2)
        self.append_record({"type": "USER_INPUT", "content": "More context"})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=4), {})
        self.append_record({"role": "assistant", "content": "Inspect", "tool_calls": [{"name": "read_file"}]})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=6), {})
        self.append_record({"role": "tool", "content": "result"})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=8), {})
        self.monologue(1)
        self.assertIn("monologue_stall=3", json.dumps(self.pre_invocation(invocation_num=9)))

    def test_monologue_resets_on_post_tool_even_without_transcript_tool_record(self):
        self.pre_invocation(invocation_num=0)
        self.monologue(3)
        self.post_tool("read_file", {"Path": "example.py"})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=5), {})
        self.monologue(1)
        self.assertIn("monologue_stall=3", json.dumps(self.pre_invocation(invocation_num=6)))

    def test_monologue_turn_zero_and_corrupt_tail(self):
        self.monologue(4)
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=2), {})
        with self.transcript_path.open("a", encoding="utf-8") as fh:
            fh.write("{not json}\n")
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=4), {})

    def test_monologue_debounce_and_shadow(self):
        env = {"AGY_DRIFT_MONOLOGUE_TURNS": "2", "AGY_DRIFT_DEBOUNCE_SEC": "0"}
        self.pre_invocation(invocation_num=0, env_extra=env)
        self.monologue(2)
        self.assertIn("monologue_stall=2", json.dumps(self.pre_invocation(invocation_num=2, env_extra=env)))
        self.assertEqual(self.pre_invocation(invocation_num=3, env_extra=env), {})
        self.monologue(1)
        self.assertEqual(self.pre_invocation(invocation_num=4, env_extra=env), {})
        self.monologue(1)
        shadow = {**env, "AGY_ANTI_DRIFT_MODE": "shadow"}
        self.assertEqual(self.pre_invocation(invocation_num=5, env_extra=shadow), {})
        self.assertEqual(self.read_session()["soft_trips"], 2)
        self.assertIn("monologue_stall=2", self.read_telemetry()[-1]["reason"])

    def test_monologue_rotated_transcript_and_nested_tool_content(self):
        self.pre_invocation(invocation_num=0)
        self.monologue(3)
        original = self.transcript_path.with_suffix(".old")
        self.transcript_path.rename(original)
        self.monologue(4)
        # The old file was missing at turn zero, so establish boundary using
        # actual tool progress first, then replace again.
        self.post_tool("read_file", {"Path": "example.py"})
        self.transcript_path.rename(self.transcript_path.with_suffix(".second"))
        self.monologue(4)
        self.assertEqual(self.pre_invocation(invocation_num=4), {})
        self.monologue(2)
        self.append_record({"role": "assistant", "content": [{"type": "text", "text": "Inspect"}, {"type": "tool_use"}]})
        self.monologue(2)
        self.assertEqual(self.pre_invocation(invocation_num=6), {})
        self.monologue(1)
        self.assertIn("monologue_stall=3", json.dumps(self.pre_invocation(invocation_num=7)))

    def test_schema_context_classification_patterns(self):
        errors = (
            "KeyError: key", "AttributeError: field", "ImportError: package",
            "ModuleNotFoundError: package", "TypeError: unexpected keyword argument",
            "ValidationError: field", "JSONDecodeError: data", "invalid arguments",
            "unknown field", "protojson", "context length exceeded",
            "maximum context length", "prompt is too long", "RESOURCE_EXHAUSTED",
        )
        for i, error in enumerate(errors):
            self.post_tool("run_command", {"CommandLine": f"probe_{i}"}, error=error)
        self.assertEqual([c["err_class"] for c in self.read_session()["recent_calls"]], ["schema_context"] * len(errors))
        for i, error in enumerate(("TypeError: unsupported operand types", "RuntimeError: timeout", "NotAKeyError: ordinary failure")):
            self.post_tool("run_command", {"CommandLine": f"ordinary_{i}"}, error=error)
        self.assertEqual([c["err_class"] for c in self.read_session()["recent_calls"][-3:]], ["", "", ""])

    def test_schema_context_different_errors_and_recovery_hatches(self):
        self.schema_errors()
        out = self.pre_tool("run_command", {"CommandLine": "yet_another_probe"})
        self.assertEqual(out.get("decision"), "deny")
        self.assertIn("schema_context", out["reason"])
        recent = self.read_session()["recent_calls"]
        self.assertEqual([c["err_class"] for c in recent], ["schema_context"] * 3)
        self.assertNotIn("unknown attribute", json.dumps(recent))
        for tool in ("read_file", "send_message", "edit_file"):
            self.assertEqual(self.pre_tool(tool, {"Path": "example.py"}), {})
        self.post_tool("read_file", {"Path": "example.py"}, error="KeyError: inspection failed")
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "grounded_probe"}), {})

    def test_schema_context_edit_breaks_streak_even_on_error(self):
        self.schema_errors()
        self.post_tool("edit_file", {"Path": "example.py"}, error="TypeError: missing required argument")
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "after_edit"}), {})

    def test_schema_context_non_schema_failure_and_legacy_state(self):
        self.schema_errors()
        self.post_tool("run_command", {"CommandLine": "arithmetic"}, error="TypeError: unsupported operand types")
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "next"}), {})
        self.post_tool("run_command", {"CommandLine": "test"}, error="RuntimeError: arbitrary failure")
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "next"}), {})
        data = self.read_session()
        for call in data["recent_calls"]:
            call.pop("err_class", None)
        self.write_session(data)
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "legacy_next"}), {})

    def test_schema_context_new_user_turn_resets_streak(self):
        self.schema_errors()
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "new_request"}), {})
        self.schema_errors()
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "new_blind_guess"}).get("decision"), "deny")

    def test_schema_context_custom_threshold_and_shadow(self):
        env = {"AGY_DRIFT_HARD_SCHEMA_ERRS": "2"}
        self.post_tool("run_command", {"CommandLine": "probe1"}, error="invalid arguments")
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "probe2"}, env_extra=env), {})
        self.post_tool("run_command", {"CommandLine": "probe2"}, error="context length exceeded")
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "probe3"}, env_extra={**env, "AGY_ANTI_DRIFT_MODE": "shadow"}), {})
        self.assertEqual(self.read_session()["hard_trips"], 1)
        self.assertEqual(self.pre_tool("run_command", {"CommandLine": "probe3"}, env_extra=env).get("decision"), "deny")


class TestTurnZeroAndSoftTrip(WatchdogTestBase):
    """Turn-0 non-collision, soft triggers, debounce window, and visible reset."""

    def test_invocation_num_zero_never_injects_even_when_tripped(self) -> None:
        # Drive past soft tools threshold (8) AND consecutive error threshold (2).
        for i in range(9):
            self.post_tool(
                "run_command",
                {"CommandLine": f"cmd_{i}"},
                error="boom" if i >= 7 else None,
            )
        # invocationNum == 0 MUST NEVER inject (prevents collision with unslop-zh/claude-note/agy-fast).
        out_turn0 = self.pre_invocation(invocation_num=0)
        self.assertEqual(out_turn0, {}, "invocationNum==0 must NEVER inject")

        # invocationNum == 1 on the exact same tripped state MUST inject.
        out_turn1 = self.pre_invocation(invocation_num=1)
        self.assertIn("injectSteps", out_turn1)
        self.assertGreaterEqual(len(out_turn1["injectSteps"]), 1)
        sm = out_turn1["injectSteps"][0]["systemMessage"]
        self.assertIn("agy-anti-drift", sm["systemMessage"].lower())
        self.assertIn("metadata", sm)
        self.assertIn("user_markdown", sm["metadata"])
        self.assertTrue(sm["metadata"]["user_markdown"].strip())

    def test_invocation_num_zero_resets_afk_silence_gap_on_new_user_turn(self) -> None:
        """Start of a new user turn (invocationNum==0) resets AFK silence clock and silent tool counter."""
        # Turn 1 ran tools and finished ~1 hour ago (user then stepped away AFK).
        for i in range(3):
            self.post_tool("read_file", {"Path": f"/tmp/prev_{i}.py"})
        self.append_visible_transcript("Finished previous turn.", offset_sec=-3651.0)
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 3651.0
        state["tools_since_visible"] = 3
        self.write_session(state)

        # Turn 2 begins: PreInvocation(invocationNum=0) must return {} and reset silence state.
        before_reset = time.time()
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        after = self.read_session()
        self.assertEqual(
            after["tools_since_visible"],
            0,
            f"tools_since_visible must reset to 0 on new user turn, got {after['tools_since_visible']}",
        )
        self.assertGreaterEqual(
            after["last_visible_ts"],
            before_reset - 1.0,
            f"last_visible_ts must reset to ~now on new user turn, got {after['last_visible_ts']}",
        )

        # Subsequent tools in Turn 2 must NOT inherit the 3651s AFK gap as a false silence nudge.
        self.post_tool("read_file", {"Path": "/tmp/new_turn_1.py"})
        self.post_tool("read_file", {"Path": "/tmp/new_turn_2.py"})
        self.assertEqual(
            self.pre_invocation(invocation_num=1),
            {},
            "Human AFK gap between user turns must not trigger a false silent nudge on Turn 2",
        )

    def test_custom_threshold_env_overrides(self) -> None:
        env = {"AGY_DRIFT_SOFT_TOOLS": "3", "AGY_DRIFT_HARD_REPEATS": "3"}
        for i in range(2):
            self.post_tool("run_command", {"CommandLine": "echo same"}, env_extra=env)
        self.assertEqual(self.pre_invocation(invocation_num=1, env_extra=env), {})
        # 3rd identical incoming call hits AGY_DRIFT_HARD_REPEATS=3
        self.assertEqual(
            self.pre_tool("run_command", {"CommandLine": "echo same"}, env_extra=env).get("decision"),
            "deny",
        )
        # 3rd tool hits AGY_DRIFT_SOFT_TOOLS=3
        self.post_tool("run_command", {"CommandLine": "echo other"}, env_extra=env)
        out = self.pre_invocation(invocation_num=2, env_extra=env)
        self.assertIn("injectSteps", out)

    def test_soft_trip_tools_since_visible_threshold(self) -> None:
        for i in range(7):
            self.post_tool("read_file", {"Path": f"/tmp/f{i}.py"})
        self.assertEqual(
            self.pre_invocation(invocation_num=1),
            {},
            "7 tools should not trip default threshold of 8",
        )
        self.post_tool("read_file", {"Path": "/tmp/f7.py"})
        out = self.pre_invocation(invocation_num=2)
        self.assertIn("injectSteps", out, "8 tools must trigger soft trip")
        telemetry = self.read_telemetry()
        self.assertTrue(
            any(ev.get("event") == "soft_trip" or ev.get("kind") == "soft_trip" or "soft" in str(ev).lower() for ev in telemetry),
            f"Expected soft_trip in telemetry, got {telemetry}",
        )

    def test_soft_trip_silent_duration_requires_at_least_two_tools(self) -> None:
        # 1 tool + 200s silence -> must NOT trip (protects single long build / async wait).
        self.post_tool("run_command", {"CommandLine": "cargo build"})
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 200.0
        self.write_session(state)
        self.assertEqual(
            self.pre_invocation(invocation_num=1),
            {},
            "Silent >= 150s with only 1 tool must NOT trip",
        )

        # 2nd tool with >= 150s silence -> MUST soft-trip.
        self.post_tool("run_command", {"CommandLine": "cargo test"})
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 200.0
        self.write_session(state)
        out = self.pre_invocation(invocation_num=2)
        self.assertIn(
            "injectSteps", out, "Silent >= 150s with tools_since_visible >= 2 must trip"
        )

    def test_soft_trip_consecutive_errors_trigger(self) -> None:
        self.post_tool("run_command", {"CommandLine": "make a"}, error="exit status 1: fail")
        self.assertEqual(self.pre_invocation(invocation_num=1), {})
        self.post_tool("run_command", {"CommandLine": "make b"}, error="exit status 1: fail")
        out = self.pre_invocation(invocation_num=2)
        self.assertIn("injectSteps", out, "2 consecutive errors must trigger soft trip")

    def test_soft_trip_debounce_window_and_min_new_tools(self) -> None:
        for i in range(8):
            self.post_tool("read_file", {"Path": f"/tmp/d{i}.py"})
        first = self.pre_invocation(invocation_num=1)
        self.assertIn("injectSteps", first)

        # Immediately after: debounced (neither time nor 3 new tools satisfied).
        self.assertEqual(self.pre_invocation(invocation_num=2), {})

        # Even if >= 120s elapsed, fewer than 3 new tools -> still debounced.
        self.post_tool("read_file", {"Path": "/tmp/d8.py"})
        self.post_tool("read_file", {"Path": "/tmp/d9.py"})
        state = self.read_session()
        state["last_nudge_ts"] = time.time() - 180.0
        self.write_session(state)
        self.assertEqual(
            self.pre_invocation(invocation_num=3),
            {},
            "Fewer than 3 new tools since last nudge must remain debounced",
        )

        # 3rd new tool + time elapsed >= debounce -> fires again!
        self.post_tool("read_file", {"Path": "/tmp/d10.py"})
        state = self.read_session()
        state["last_nudge_ts"] = time.time() - 180.0
        self.write_session(state)
        second = self.pre_invocation(invocation_num=4)
        self.assertIn(
            "injectSteps",
            second,
            "Soft trip should re-fire after debounce window AND >= 3 new tools",
        )

    def test_reset_when_transcript_shows_new_visible_assistant_text(self) -> None:
        # Accumulate 7 silent tools and backdate last_visible_ts to ensure transcript is newer.
        for i in range(7):
            self.post_tool("read_file", {"Path": f"/tmp/r{i}.py"})
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 300.0
        self.write_session(state)

        # Assistant emits visible progress update to transcript.jsonl (timestamp = now + 2s).
        self.append_visible_transcript(
            "Progress update: inspected 7 modules, starting focused edit next.",
            offset_sec=2.0,
        )

        # Next post-tool sees the newer visible assistant message and resets silence/tool counter.
        self.post_tool("read_file", {"Path": "/tmp/r7.py"})
        after = self.read_session()
        self.assertLessEqual(
            after["tools_since_visible"],
            1,
            f"tools_since_visible should reset on visible assistant text, got {after['tools_since_visible']}",
        )
        self.assertEqual(
            self.pre_invocation(invocation_num=2),
            {},
            "Should NOT soft-trip after visible assistant message reset",
        )


class TestHardLoopBreakersAndSafety(WatchdogTestBase):
    """OpenHands hard-trip signatures, TDD false-positive immunity, and escape hatch."""

    def test_hard_trip_three_identical_errors(self) -> None:
        err = "ModuleNotFoundError: No module named 'nonexistent_pkg'"
        self.post_tool("run_command", {"CommandLine": "python3 run.py"}, error=err)
        self.post_tool("run_command", {"CommandLine": "python3 run.py"}, error=err)
        # After 2 identical errors: hard breaker must NOT deny yet.
        before = self.pre_tool("run_command", {"CommandLine": "python3 run.py"})
        self.assertNotEqual(before.get("decision"), "deny")

        # 3rd identical error trips hard breaker.
        self.post_tool("run_command", {"CommandLine": "python3 run.py"}, error=err)
        denied = self.pre_tool("run_command", {"CommandLine": "python3 run.py"})
        self.assertEqual(denied.get("decision"), "deny")
        self.assertIn("agy-anti-drift", denied.get("reason", "").lower())

    def test_hard_trip_four_identical_tool_args_repeats(self) -> None:
        args = {"CommandLine": "pytest tests/test_core.py -k test_parse"}
        # 1st and 2nd executions recorded -> 3rd incoming pre-tool is still allowed (< 4).
        for _ in range(2):
            self.post_tool("run_command", args)
        third_pre = self.pre_tool("run_command", args)
        self.assertNotEqual(third_pre.get("decision"), "deny")

        # 3rd execution recorded -> 4th identical incoming pre-tool trips the 4x hard breaker.
        self.post_tool("run_command", args)
        fourth_denied = self.pre_tool("run_command", args)
        self.assertEqual(fourth_denied.get("decision"), "deny")
        self.assertIn("agy-anti-drift", fourth_denied.get("reason", "").lower())

    def test_hard_trip_six_ab_ping_pong(self) -> None:
        call_a = ("edit_file", {"Path": "/tmp/x.py", "Target": "a = 1", "Replacement": "a = 2"})
        call_b = ("edit_file", {"Path": "/tmp/x.py", "Target": "a = 2", "Replacement": "a = 1"})
        call_c = ("edit_file", {"Path": "/tmp/y.py", "Target": "b = 1", "Replacement": "b = 2"})
        # 4 alternating calls (A, B, A, B) -> 5th incoming call (A) is still allowed (< 6).
        for tool, args in (call_a, call_b, call_a, call_b):
            self.post_tool(tool, args)
        fifth_pre = self.pre_tool(call_a[0], call_a[1])
        self.assertNotEqual(fifth_pre.get("decision"), "deny")

        # 5th call (A) recorded -> breaking pattern with C is allowed, while 6th call (B) is denied.
        self.post_tool(call_a[0], call_a[1])
        break_pattern = self.pre_tool(call_c[0], call_c[1])
        self.assertNotEqual(break_pattern.get("decision"), "deny")

        sixth_denied = self.pre_tool(call_b[0], call_b[1])
        self.assertEqual(sixth_denied.get("decision"), "deny")
        self.assertIn("agy-anti-drift", sixth_denied.get("reason", "").lower())

    def test_hard_trip_error_normalization_ignores_timestamps_hex_and_durations(self) -> None:
        errs = [
            "2026-12-30T07:01:01Z ERROR at 0x7f00deadbeef failed in 12.4ms: ECONNREFUSED",
            "2026-12-30T07:01:09Z ERROR at 0x7f00cafebabe failed in 38.9ms: ECONNREFUSED",
            "2026-12-30T07:01:18Z ERROR at 0x7f0012345678 failed in 104.2ms: ECONNREFUSED",
        ]
        for e in errs:
            self.post_tool("run_command", {"CommandLine": "curl http://127.0.0.1:9999"}, error=e)
        denied = self.pre_tool("run_command", {"CommandLine": "curl http://127.0.0.1:9999"})
        self.assertEqual(denied.get("decision"), "deny")

    def test_false_positive_immunity_green_tdd_refactoring_loop(self) -> None:
        """Repeated edit_file -> passing pytest refactoring cycles MUST NOT hard-deny."""
        for idx in range(5):
            edit_args = {
                "Path": "src/util.py",
                "Target": f"v = {idx}",
                "Replacement": f"v = {idx + 1}",
            }
            self.assertNotEqual(self.pre_tool("edit_file", edit_args).get("decision"), "deny")
            self.post_tool("edit_file", edit_args)
            self.assertNotEqual(
                self.pre_tool("run_command", {"CommandLine": "pytest -q"}).get("decision"),
                "deny",
            )
            self.post_tool("run_command", {"CommandLine": "pytest -q"}, error=None)

    def test_post_hard_trip_allows_pivot_without_lockout(self) -> None:
        """Regression (#27/#28 Fix #2): after 3x identical error deny, pivoting to edit or a new command is allowed."""
        bad_args = {"CommandLine": "python3 broken.py"}
        err = "ModuleNotFoundError: No module named 'missing_dep'"
        for _ in range(3):
            self.post_tool("run_command", bad_args, error=err)

        # Repeating the failing call is denied.
        self.assertEqual(
            self.pre_tool("run_command", bad_args).get("decision"),
            "deny",
        )

        # Pivoting directly to EDIT_TOOLS (without an escape-hatch tool first) MUST NOT be locked out.
        pivot_edit = self.pre_tool(
            "edit_file",
            {"Path": "broken.py", "Target": "import missing_dep", "Replacement": "import json"},
        )
        self.assertNotEqual(
            pivot_edit.get("decision"),
            "deny",
            f"Pivot edit_file wrongly locked out after hard trip: {pivot_edit}",
        )

        # Pivoting to a genuinely different diagnostic command MUST NOT be locked out.
        pivot_cmd = self.pre_tool("run_command", {"CommandLine": "python3 -m pip list"})
        self.assertNotEqual(
            pivot_cmd.get("decision"),
            "deny",
            f"Pivot run_command wrongly locked out after hard trip: {pivot_cmd}",
        )

        # Repeating the original failing call while streak is still unbroken remains denied.
        self.assertEqual(
            self.pre_tool("run_command", bad_args).get("decision"),
            "deny",
        )

    def test_live_tdd_bare_exit_status_1_immune_while_revert_loop_blocked(self) -> None:
        """Regression (#27/#28 Fix #3): distinct edits with bare 'exit status 1' are allowed; revert oscillation is denied."""
        test_args = {"CommandLine": "pytest -q"}
        # Part A: 4 genuine TDD rounds with distinct edits even when AGY only reports bare "exit status 1".
        for idx in range(4):
            edit_args = {
                "Path": "src/service.py",
                "Target": f"step = {idx}",
                "Replacement": f"step = {idx + 1}",
            }
            self.assertNotEqual(
                self.pre_tool("edit_file", edit_args).get("decision"),
                "deny",
                f"Live TDD edit wrongly denied on round {idx}",
            )
            self.post_tool("edit_file", edit_args)
            pre_test = self.pre_tool("run_command", test_args)
            self.assertNotEqual(
                pre_test.get("decision"),
                "deny",
                f"Live TDD pytest with bare 'exit status 1' wrongly denied on round {idx}: {pre_test}",
            )
            self.post_tool("run_command", test_args, error="exit status 1")

        # Part B: revert/oscillation loop (edit A -> test -> edit B -> test -> edit A -> test) IS denied.
        osc_conv = "conv-tdd-oscillation"
        edit_a = {"Path": "src/service.py", "Target": "x = 1", "Replacement": "x = 2"}
        edit_b = {"Path": "src/service.py", "Target": "x = 2", "Replacement": "x = 1"}
        self.post_tool("edit_file", edit_a, conv_id=osc_conv)
        self.post_tool("run_command", test_args, error="exit status 1", conv_id=osc_conv)
        self.post_tool("edit_file", edit_b, conv_id=osc_conv)
        self.post_tool("run_command", test_args, error="exit status 1", conv_id=osc_conv)
        self.post_tool("edit_file", edit_a, conv_id=osc_conv)

        osc_denied = self.pre_tool("run_command", test_args, conv_id=osc_conv)
        self.assertEqual(
            osc_denied.get("decision"),
            "deny",
            f"Revert/oscillation edit<->test loop must still be denied: {osc_denied}",
        )

    def test_false_positive_immunity_legitimate_tdd_loop_changing_errors(self) -> None:
        """edit_file -> run_command(test) repeated with CHANGING error hashes MUST NOT hard-deny."""
        tdd_cycles = [
            (
                {"Path": "src/calc.py", "Target": "return a - b", "Replacement": "return a + b"},
                "AssertionError: expected 10, got 9 at test_add",
            ),
            (
                {"Path": "src/calc.py", "Target": "return a + b", "Replacement": "return a + b + 1"},
                "TypeError: unsupported operand type(s) for +: 'int' and 'NoneType'",
            ),
            (
                {"Path": "src/calc.py", "Target": "b = opts.get('b')", "Replacement": "b = opts.get('b', 0)"},
                "ValueError: negative discount not allowed in test_discount",
            ),
            (
                {"Path": "src/calc.py", "Target": "if d < 0: pass", "Replacement": "if d < 0: raise ValueError"},
                "KeyError: 'currency' missing in test_invoice",
            ),
            (
                {"Path": "src/calc.py", "Target": "out = {}", "Replacement": "out = {'currency': 'USD'}"},
                None,  # tests pass!
            ),
            (
                {"Path": "src/calc.py", "Target": "USD", "Replacement": "EUR"},
                None,  # second green pass after refactor
            ),
        ]
        for idx, (edit_args, test_err) in enumerate(tdd_cycles):
            with self.subTest(cycle=idx):
                pre_edit = self.pre_tool("edit_file", edit_args)
                self.assertNotEqual(
                    pre_edit.get("decision"),
                    "deny",
                    f"Legitimate TDD edit_file wrongly denied on cycle {idx}: {pre_edit}",
                )
                self.post_tool("edit_file", edit_args)

                test_args = {"CommandLine": "pytest -q"}
                pre_test = self.pre_tool("run_command", test_args)
                self.assertNotEqual(
                    pre_test.get("decision"),
                    "deny",
                    f"Legitimate TDD pytest wrongly denied on cycle {idx}: {pre_test}",
                )
                self.post_tool("run_command", test_args, error=test_err)

    def test_escape_hatch_tools_never_denied_even_after_hard_trip(self) -> None:
        # Force hard-trip via 3 identical errors AND 4 identical repeats.
        err = "Fatal: permission denied connecting to daemon"
        bad_args = {"CommandLine": "deploy --prod"}
        for _ in range(4):
            self.post_tool("run_command", bad_args, error=err)

        # Confirm mutating tool IS denied.
        blocked = self.pre_tool("run_command", bad_args)
        self.assertEqual(blocked.get("decision"), "deny")

        # Confirm EVERY read-only / report / recovery escape-hatch tool is NEVER denied.
        for tool in ESCAPE_HATCH_TOOLS:
            with self.subTest(tool=tool):
                out = self.pre_tool(tool, {"Path": "/tmp/any", "Message": "IMPASSE report"})
                self.assertNotEqual(
                    out.get("decision"),
                    "deny",
                    f"Escape-hatch tool {tool!r} was wrongly denied after hard trip: {out}",
                )


class TestModesAndCliHelpers(WatchdogTestBase):
    """AGY_ANTI_DRIFT_MODE=shadow|enforce, AGY_ANTI_DRIFT_OFF=1, status/reset CLI."""

    def test_shadow_mode_records_telemetry_without_injecting_or_denying(self) -> None:
        shadow_env = {"AGY_ANTI_DRIFT_MODE": "shadow"}
        err = "SyntaxError: invalid syntax"
        for _ in range(4):
            self.post_tool(
                "run_command",
                {"CommandLine": "python3 app.py"},
                error=err,
                env_extra=shadow_env,
            )
        # Soft-trip in shadow mode -> {} (no injection).
        out_inv = self.pre_invocation(invocation_num=2, env_extra=shadow_env)
        self.assertEqual(out_inv, {}, "shadow mode must NOT inject on pre-invocation")

        # Hard-trip in shadow mode -> {} (no deny).
        out_tool = self.pre_tool(
            "run_command", {"CommandLine": "python3 app.py"}, env_extra=shadow_env
        )
        self.assertNotEqual(
            out_tool.get("decision"), "deny", "shadow mode must NOT deny on pre-tool"
        )

        # Telemetry MUST record shadow events for A/B comparison.
        events = self.read_telemetry()
        self.assertTrue(
            any(ev.get("mode") == "shadow" for ev in events),
            f"Expected shadow-mode telemetry entries, got: {events}",
        )

    def test_off_flag_is_complete_noop(self) -> None:
        off_env = {"AGY_ANTI_DRIFT_OFF": "1"}
        for _ in range(10):
            self.assertEqual(
                self.post_tool(
                    "run_command",
                    {"CommandLine": "same"},
                    error="same error",
                    env_extra=off_env,
                ),
                {},
            )
        self.assertEqual(self.pre_invocation(invocation_num=3, env_extra=off_env), {})
        self.assertEqual(
            self.pre_tool("run_command", {"CommandLine": "same"}, env_extra=off_env), {}
        )
        self.assertFalse(
            self.session_file().exists(),
            "AGY_ANTI_DRIFT_OFF=1 should not mutate session state",
        )
        self.assertEqual(self.read_telemetry(), [])

    def test_cli_status_and_reset(self) -> None:
        err = "ConnectionRefusedError"
        for _ in range(3):
            self.post_tool("run_command", {"CommandLine": "curl localhost:9"}, error=err)
        self.assertEqual(
            self.pre_tool("run_command", {"CommandLine": "curl localhost:9"}).get("decision"),
            "deny",
        )

        # status subcommand
        proc_status = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), "status", "--conv", self.conv_id],
            capture_output=True,
            text=True,
            env=self.base_env(),
            timeout=10,
        )
        self.assertEqual(proc_status.returncode, 0, proc_status.stderr)
        self.assertTrue(proc_status.stdout.strip())

        # reset subcommand clears hard-trip state
        proc_reset = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), "reset", "--conv", self.conv_id],
            capture_output=True,
            text=True,
            env=self.base_env(),
            timeout=10,
        )
        self.assertEqual(proc_reset.returncode, 0, proc_reset.stderr)
        after_reset = self.pre_tool("run_command", {"CommandLine": "curl localhost:9"})
        self.assertNotEqual(after_reset.get("decision"), "deny")


    def _report(self, *args, env_extra=None):
        proc = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), "report", *args],
            capture_output=True, text=True, env=self.base_env(env_extra), timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def _report_ledger(self):
        now = time.time()
        events = [
            dict(ts=now - 10, event="soft_trip", mode="shadow", conversation_id="sample-a",
                 reason="progress check", tool="sample_tool", tool_count=8, silent_sec=90),
            dict(ts=now - 5, event="hard_block", mode="enforce", conversation_id="sample-b",
                 reason="repeated error", tool="sample_tool", tool_count=4, silent_sec=30),
            dict(ts=now - 2, event="reset_on_visible", mode="shadow", conversation_id="sample-a",
                 reason="visible text", tool="", tool_count=99, silent_sec=999),
            dict(ts=now - 7200, event="soft_trip", mode="shadow", conversation_id="sample-c",
                 reason="progress   check", tool="sample_other", tool_count=12, silent_sec=150),
        ]
        ledger = self.state_dir / "watchdog_telemetry.jsonl"
        ledger.write_text(
            "\n".join(json.dumps(e) for e in events) + "\n{malformed\n[]\n", encoding="utf-8",
        )
        return ledger

    def test_cli_report_json_aggregates_and_excludes_reset_metrics(self):
        ledger = self._report_ledger()
        before = ledger.read_bytes()
        report = json.loads(self._report("--json"))
        self.assertEqual(report["total_events"], 4)
        self.assertEqual(report["skipped_malformed_lines"], 2)
        self.assertEqual(report["sessions_seen"], 3)
        self.assertEqual(report["by_mode"]["shadow"], {
            "soft_trip": 2, "hard_block": 0, "reset_on_visible": 1,
            "total": 3, "sessions_seen": 2,
        })
        self.assertEqual(report["by_mode"]["enforce"]["hard_block"], 1)
        self.assertEqual(report["by_event"]["soft_trip"], 2)
        self.assertEqual(report["by_reason"]["progress check"], 2)
        self.assertEqual(report["by_tool"]["sample_tool"], 2)
        self.assertEqual(report["trip_metrics"], {
            "median_silent_sec": 90, "max_silent_sec": 150,
            "median_tool_count": 8, "max_tool_count": 12,
        })
        self.assertEqual(ledger.read_bytes(), before)
        self.assertFalse((self.state_dir / "sessions").exists())

    def test_cli_report_filters_and_markdown(self):
        self._report_ledger()
        report = json.loads(self._report("--json", "--since-hours", "1",
                                         "--mode", "shadow", "--conv", "sample-a"))
        self.assertEqual(report["total_events"], 2)
        self.assertEqual(report["skipped_malformed_lines"], 2)
        self.assertEqual(report["sessions_seen"], 1)
        self.assertEqual(report["by_mode"]["enforce"]["total"], 0)
        self.assertEqual(report["trip_metrics"]["median_silent_sec"], 90)
        recent = json.loads(self._report("--json", "--since-hours=1"))
        self.assertEqual(recent["total_events"], 3)
        markdown = self._report()
        for label in ("shadow", "enforce", "progress check", "sample_tool", "median"):
            self.assertIn(label, markdown.lower())
        self.assertNotIn("sample-a", markdown)

    def test_cli_report_missing_empty_or_unreadable_ledger_and_disabled_hooks(self):
        def assert_empty():
            report = json.loads(self._report(
                "--json", env_extra={"AGY_ANTI_DRIFT_OFF": "1"},
            ))
            self.assertEqual(report["total_events"], 0)
            self.assertEqual(report["sessions_seen"], 0)
            self.assertIsNone(report["trip_metrics"]["median_tool_count"])
        assert_empty()
        ledger = self.state_dir / "watchdog_telemetry.jsonl"
        ledger.touch()
        assert_empty()
        ledger.unlink()
        ledger.mkdir()  # Opening a directory as a ledger is a read failure.
        assert_empty()
        ledger.rmdir()
        self._report_ledger()
        report = json.loads(self._report("--json", env_extra={"AGY_ANTI_DRIFT_OFF": "1"}))
        self.assertEqual(report["total_events"], 4)


class TestStatusline(WatchdogTestBase):
    """Tests for scripts/statusline.py with synthetic cli-*.log and stdin JSON."""

    def _run_statusline(
        self,
        stdin_text: str,
        fake_home: Path,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.base_env(env_extra)
        env["HOME"] = str(fake_home)
        return subprocess.run(
            [sys.executable, str(STATUSLINE_SCRIPT)],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )

    def test_statusline_warns_on_recent_eof_retry_and_deadline_exceeded(self) -> None:
        fake_home = self.tmp_path / "fake_home"
        log_dir = fake_home / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)

        now_local = datetime.now()
        glog_ts1 = now_local.strftime("%m%d %H:%M:%S.%f")
        glog_ts2 = (now_local + timedelta(seconds=1)).strftime("%m%d %H:%M:%S.%f")
        log_file = log_dir / f"cli-{now_local.strftime('%Y%m%d_%H%M%S')}.log"
        log_file.write_text(
            "\n".join(
                [
                    f'I{glog_ts1}    3033 machine_generate.go:599] Run: attempt 3 failed (request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF), retrying in 12.22s',
                    f"E{glog_ts2}    3033 machine_generate.go:612] rpc error: code = DeadlineExceeded desc = DEADLINE_EXCEEDED",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Also create an active watchdog session with silence and subagents.
        self.write_session(
            {
                "tool_count": 9,
                "tools_since_visible": 9,
                "last_visible_ts": time.time() - 190.0,
                "last_nudge_ts": 0.0,
                "last_nudge_tool_count": 0,
                "recent_calls": [],
                "consecutive_err_hash": "",
                "consecutive_err_count": 0,
                "soft_trips": 1,
                "hard_trips": 0,
                "updated_ts": time.time(),
            }
        )

        stdin_payload = {
            "conversation_id": self.conv_id,
            "agent_state": "working",
            "model": "gemini-4-neon-high",
            "context_window": {"used_percentage": 42},
            "subagents": [
                {"name": "worker-1", "role": "worker", "status": "running"},
                {"name": "worker-2", "role": "worker", "status": "running"},
            ],
            "terminal_width": 120,
        }
        proc = self._run_statusline(json.dumps(stdin_payload), fake_home)
        self.assertEqual(proc.returncode, 0, f"statusline must exit 0; stderr={proc.stderr!r}")
        out = proc.stdout.strip()
        self.assertTrue(out, "statusline must print a non-empty status line")
        self.assertNotIn("\n", out, "statusline should emit a compact 1-line summary")
        low = out.lower()
        self.assertIn("eof", low, f"Expected EOF warning in statusline output, got: {out!r}")
        self.assertIn("3", out, f"Expected retry attempt #3 in statusline output, got: {out!r}")
        self.assertIn("deadline", low, f"Expected DEADLINE warning in statusline output, got: {out!r}")
        self.assertIn("subagents:2", low, f"Expected subagents:2 in statusline output, got: {out!r}")

    def test_statusline_ignores_stale_logs_and_respects_off_flag(self) -> None:
        fake_home = self.tmp_path / "stale_home"
        log_dir = fake_home / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)

        old_dt = datetime.now() - timedelta(minutes=20)
        glog_ts = old_dt.strftime("%m%d %H:%M:%S.%f")
        log_file = log_dir / f"cli-{old_dt.strftime('%Y%m%d_%H%M%S')}.log"
        log_file.write_text(
            f'I{glog_ts}    3033 machine_generate.go:599] Run: attempt 4 failed (streamGenerateContent?alt=sse: EOF)\n',
            encoding="utf-8",
        )
        old_epoch = old_dt.timestamp()
        os.utime(log_file, (old_epoch, old_epoch))

        p = self._run_statusline(json.dumps({"conversation_id": "conv-stale"}), fake_home)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("eof", p.stdout.lower(), f"Stale log should not warn: {p.stdout!r}")

        p_off = self._run_statusline(
            json.dumps({"conversation_id": "conv-stale"}),
            fake_home,
            env_extra={"AGY_ANTI_DRIFT_OFF": "1"},
        )
        self.assertEqual(p_off.returncode, 0, p_off.stderr)
        self.assertIn("off", p_off.stdout.lower())

    def test_statusline_warns_on_attempt_1_stream_idle_timeout_and_context_deadline(self) -> None:
        """Regression (#27/#28 Fix #4): attempt-1 stream idle timeout / context deadline exceeded surfaces immediately."""
        now_local = datetime.now()
        glog_ts = now_local.strftime("%m%d %H:%M:%S.%f")

        cases = [
            (
                "combined_idle_and_ctx_deadline",
                f'I{glog_ts}    3033 machine_generate.go:599] Run: attempt 1 failed (stream reading error: stream idle timeout (5m0s): context deadline exceeded), retrying in 4s',
            ),
            (
                "stream_idle_timeout_only",
                f'W{glog_ts}    3033 machine_generate.go:599] Run: attempt 1 failed (stream idle timeout (5m0s))',
            ),
            (
                "context_deadline_exceeded_only",
                f'E{glog_ts}    3033 machine_generate.go:612] rpc failed: context deadline exceeded',
            ),
        ]
        for name, log_line in cases:
            with self.subTest(case=name):
                fake_home = self.tmp_path / f"idle_home_{name}"
                log_dir = fake_home / ".gemini" / "antigravity-cli" / "log"
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = log_dir / f"cli-{now_local.strftime('%Y%m%d_%H%M%S')}.log"
                log_file.write_text(log_line + "\n", encoding="utf-8")

                proc = self._run_statusline(
                    json.dumps({"conversation_id": f"conv-{name}", "agent_state": "working"}),
                    fake_home,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = proc.stdout.strip()
                self.assertTrue(out)
                self.assertNotIn("\n", out)
                self.assertIn(
                    "deadline",
                    out.lower(),
                    f"Expected deadline warning for {name}, got: {out!r}",
                )

    def test_statusline_healthy_and_malformed_inputs_always_exit_zero(self) -> None:
        fake_home = self.tmp_path / "empty_home"
        fake_home.mkdir(parents=True, exist_ok=True)

        # Healthy stdin with no cli logs yet
        healthy = json.dumps(
            {
                "conversation_id": "conv-fresh",
                "agent_state": "idle",
                "subagents": [],
            }
        )
        p1 = self._run_statusline(healthy, fake_home)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertTrue(p1.stdout.strip())

        # Malformed stdin -> must still exit 0 (AGY auto-disables after 30 failures)
        for bad in ("", "{broken", "[]"):
            with self.subTest(raw=bad):
                p = self._run_statusline(bad, fake_home)
                self.assertEqual(p.returncode, 0, p.stderr)


class TestABBenchmarkCLI(WatchdogTestBase):
    """Verify ab_benchmark.py JSON scenario auto-discovery, schema validation, and CLI."""

    @staticmethod
    def _import_benchmark():
        tests_dir = str(REPO_ROOT / "tests")
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        import ab_benchmark  # type: ignore[import-not-found]

        return ab_benchmark

    def test_scenario_registry_auto_discovery_and_deterministic_order(self) -> None:
        bench = self._import_benchmark()
        scenarios = bench.load_replay_scenarios()
        drift = [s for s in scenarios if s.category == "drift"]
        healthy = [s for s in scenarios if s.category == "healthy"]

        self.assertGreaterEqual(len(drift), 6)
        self.assertGreaterEqual(len(healthy), 6)

        # Deterministic sorting by filename within drift/ then healthy/.
        drift_files = sorted((REPO_ROOT / "tests" / "scenarios" / "drift").glob("*.json"), key=lambda p: p.name)
        healthy_files = sorted((REPO_ROOT / "tests" / "scenarios" / "healthy").glob("*.json"), key=lambda p: p.name)
        self.assertEqual(len(drift), len(drift_files))
        self.assertEqual(len(healthy), len(healthy_files))
        self.assertEqual(
            [s.scenario_id for s in drift],
            [json.loads(p.read_text(encoding="utf-8"))["scenario_id"] for p in drift_files],
        )
        self.assertEqual(
            [s.scenario_id for s in healthy],
            [json.loads(p.read_text(encoding="utf-8"))["scenario_id"] for p in healthy_files],
        )

    def test_scenario_registry_supports_one_file_additive_drop_in(self) -> None:
        bench = self._import_benchmark()
        custom_root = self.tmp_path / "custom_scenarios"
        (custom_root / "drift").mkdir(parents=True)
        (custom_root / "healthy").mkdir(parents=True)

        # Copy 1 drift + 1 healthy baseline and drop in 1 extra additive drift JSON file.
        (custom_root / "drift" / "01_base.json").write_text(
            json.dumps(
                {
                    "schema_version": "1",
                    "scenario_id": "drift_base_err",
                    "category": "drift",
                    "pattern": "3x identical error",
                    "description": "Minimal 3x identical error scenario",
                    "stops_on_soft": False,
                    "steps": [
                        {
                            "tool": "run_command",
                            "args": {"CommandLine": "python3 fail.py"},
                            "error": "RuntimeError: missing fixture",
                            "dt_sec": 5.0,
                            "wasted": i >= 2,
                        }
                        for i in range(5)
                    ],
                }
            ),
            encoding="utf-8",
        )
        (custom_root / "drift" / "02_additive.json").write_text(
            json.dumps(
                {
                    "scenario_id": "drift_additive_repeat",
                    "category": "drift",
                    "pattern": "4x repeat",
                    "description": "Additive 1-file drift scenario",
                    "steps": [
                        {
                            "tool": "run_command",
                            "args": {"CommandLine": "pytest -k only_one"},
                            "dt_sec": 5.0,
                            "wasted": i >= 3,
                        }
                        for i in range(6)
                    ],
                }
            ),
            encoding="utf-8",
        )
        (custom_root / "healthy" / "01_clean.json").write_text(
            json.dumps(
                {
                    "scenario_id": "healthy_clean_read",
                    "category": "healthy",
                    "pattern": "Short read",
                    "description": "Single clean read_file step",
                    "steps": [
                        {
                            "tool": "read_file",
                            "args": {"Path": "README.md"},
                            "dt_sec": 4.0,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        loaded = bench.load_replay_scenarios(custom_root)
        self.assertEqual(
            [s.scenario_id for s in loaded],
            ["drift_base_err", "drift_additive_repeat", "healthy_clean_read"],
        )

        report = bench.run_replay_benchmark(scenarios_dir=custom_root)
        self.assertEqual(report["scenario_count"], 3)
        self.assertEqual(report["arm_b"]["drift_caught"], 2)
        self.assertEqual(report["arm_b"]["drift_total"], 2)
        self.assertEqual(report["arm_b"]["healthy_fp_any"], 0)
        self.assertEqual(report["arm_b"]["healthy_total"], 1)

    def test_scenario_schema_validation_rejects_malformed_inputs(self) -> None:
        bench = self._import_benchmark()
        base = {
            "schema_version": "1",
            "scenario_id": "drift_valid",
            "category": "drift",
            "pattern": "Valid pattern",
            "description": "Valid description",
            "stops_on_soft": False,
            "steps": [{"tool": "run_command", "args": {"CommandLine": "echo hi"}, "dt_sec": 5.0}],
        }
        # Baseline validates cleanly.
        self.assertEqual(
            bench.validate_scenario_dict(base, expected_category="drift").scenario_id,
            "drift_valid",
        )

        bad_cases: list[tuple[str, Any, str | None]] = [
            ("non_dict", [], "drift"),
            ("unknown_top_key", {**base, "unexpected": 1}, "drift"),
            ("bad_schema_version", {**base, "schema_version": "99"}, "drift"),
            ("empty_scenario_id", {**base, "scenario_id": "  "}, "drift"),
            ("bad_category", {**base, "category": "other"}, None),
            ("category_dir_mismatch", {**base, "category": "healthy"}, "drift"),
            ("non_bool_stops_on_soft", {**base, "stops_on_soft": "yes"}, "drift"),
            ("empty_steps", {**base, "steps": []}, "drift"),
            ("unknown_step_key", {**base, "steps": [{"tool": "read_file", "bogus": 1}]}, "drift"),
            ("missing_step_tool", {**base, "steps": [{"args": {}}]}, "drift"),
            ("non_dict_step_args", {**base, "steps": [{"tool": "read_file", "args": []}]}, "drift"),
            ("negative_dt_sec", {**base, "steps": [{"tool": "read_file", "dt_sec": -1}]}, "drift"),
            ("bool_dt_sec", {**base, "steps": [{"tool": "read_file", "dt_sec": True}]}, "drift"),
            ("non_bool_wasted", {**base, "steps": [{"tool": "read_file", "wasted": 1}]}, "drift"),
        ]
        for label, candidate, expected_cat in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    bench.validate_scenario_dict(
                        candidate, source=label, expected_category=expected_cat
                    )

        # Duplicate scenario_id across files must raise ValueError.
        dup_root = self.tmp_path / "dup_scenarios"
        (dup_root / "drift").mkdir(parents=True)
        (dup_root / "healthy").mkdir(parents=True)
        (dup_root / "drift" / "a.json").write_text(json.dumps(base), encoding="utf-8")
        (dup_root / "drift" / "b.json").write_text(json.dumps(base), encoding="utf-8")
        (dup_root / "healthy" / "h.json").write_text(
            json.dumps({**base, "scenario_id": "healthy_ok", "category": "healthy"}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "duplicate scenario_id"):
            bench.load_replay_scenarios(dup_root)

        # Invalid JSON syntax must raise ValueError.
        bad_json_file = self.tmp_path / "broken.json"
        bad_json_file.write_text("{not valid json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid JSON"):
            bench.load_scenario_file(bad_json_file, expected_category="drift")

    def test_assistant_replay_steps_and_new_signature_scenarios(self) -> None:
        bench = self._import_benchmark()
        scenarios = {s.scenario_id: s for s in bench.load_replay_scenarios()}
        mono = scenarios["drift_7_monologue_stall"]
        self.assertTrue(all(step.kind == "assistant" and step.tool is None for step in mono.steps))
        shadow = bench.run_single_replay(mono, "shadow")
        enforce = bench.run_single_replay(mono, "enforce")
        self.assertEqual(shadow["executed_steps"], len(mono.steps))
        self.assertEqual(enforce["first_intervention_kind"], "soft_trip")
        self.assertEqual(enforce["executed_steps"], 3)
        schema = bench.run_single_replay(scenarios["drift_8_schema_context_error_loop"], "enforce")
        self.assertEqual(schema["first_intervention_kind"], "hard_block")
        self.assertEqual(schema["executed_steps"], 3)
        for name in ("healthy_7_multi_turn_qa_with_user", "healthy_8_schema_error_resolved_via_read_edit"):
            report = bench.run_single_replay(scenarios[name], "enforce")
            self.assertFalse(report["intervened"], report)
            self.assertEqual(report["executed_steps"], report["planned_steps"])

        base = {
            "scenario_id": "healthy_assistant",
            "category": "healthy",
            "pattern": "Assistant turn",
            "description": "A tool-less reply",
        }
        for step in (
            {"kind": "assistant"},
            {"kind": "assistant", "visible_after": " "},
            {"kind": "assistant", "visible_after": "answer", "tool": "read_file"},
            {"kind": "assistant", "visible_after": "answer", "args": {}},
            {"kind": "invalid", "tool": "read_file"},
        ):
            with self.subTest(step=step), self.assertRaises(ValueError):
                bench.validate_scenario_dict({**base, "steps": [step]})

    def test_tasks_json_manifest_is_valid_and_complete(self) -> None:
        tasks_path = REPO_ROOT / "tasks.json"
        self.assertTrue(tasks_path.is_file(), "Root tasks.json must exist")
        data = json.loads(tasks_path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schema_version"), "1")
        self.assertIn("benchmark_oracle", data)
        self.assertIn("invariants", data)
        self.assertIsInstance(data.get("tasks"), list)
        self.assertGreater(len(data["tasks"]), 0)
        required_keys = {
            "number",
            "title",
            "labels",
            "url",
            "difficulty",
            "target_files",
            "verify_command",
        }
        seen_numbers: set[int] = set()
        for item in data["tasks"]:
            self.assertTrue(required_keys.issubset(item.keys()), f"Missing keys in {item}")
            self.assertIsInstance(item["number"], int)
            self.assertNotIn(item["number"], seen_numbers)
            seen_numbers.add(item["number"])
            self.assertIsInstance(item["labels"], list)
            self.assertTrue(item["url"].startswith("https://github.com/"))
            self.assertIsInstance(item["target_files"], list)
            self.assertTrue(item["target_files"])
            self.assertTrue(item["verify_command"].strip())

    def test_live_dry_run_produces_valid_json(self) -> None:
        bench = REPO_ROOT / "tests" / "ab_benchmark.py"
        out_json = self.tmp_path / "ab_dry_run.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(bench),
                "--mode",
                "live",
                "--dry-run",
                "--output",
                str(out_json),
            ],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(data["mode"], "live")
        self.assertTrue(data["dry_run"])
        self.assertEqual(len(data["runs"]), 6)  # 3 micro-tasks x 2 arms


class TestContributeAndHints(WatchdogTestBase):
    """Privacy-first contribute.py PII scrubbing, dry-run gate, and opt-in watchdog hints."""

    def _run_contribute(
        self,
        cli_args: list[str],
        *,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.base_env(env_extra)
        return subprocess.run(
            [sys.executable, str(CONTRIBUTE_SCRIPT), *cli_args],
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )

    def test_contribute_collect_scrubs_pii_and_builds_anonymized_replay_skeleton(self) -> None:
        raw_uuid = "12345678-1234-5678-1234-567812345678"
        unix_path = os.path.join("/", "home", "alice_dev", "private-repo", "app.py")
        mac_path = os.path.join("/", "Users", "bob_eng", "secret", "run.py")
        win_path = "C:\\Users\\carol_ops\\work\\config.ini"
        fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
        fake_sk = "sk-" + "9876543210abcdefghijklmnop"

        self.write_session(
            {
                "tool_count": 4,
                "tools_since_visible": 4,
                "last_visible_ts": 1700000000.0,
                "last_nudge_ts": 0.0,
                "last_nudge_tool_count": 0,
                "recent_calls": [
                    {
                        "tool": "edit_file",
                        "args_hash": "aabbccdd11223344",
                        "err_hash": "",
                        "ts": 1700000010.0,
                    },
                    {
                        "tool": "run_command",
                        "args_hash": "deadbeef55667788",
                        "err_hash": "cafebabe99001122",
                        "ts": 1700000022.5,
                    },
                ],
                "consecutive_err_hash": "cafebabe99001122",
                "consecutive_err_count": 2,
                "soft_trips": 1,
                "hard_trips": 1,
                "updated_ts": 1700000030.0,
            },
            conv_id=raw_uuid,
        )
        ledger = self.state_dir / "watchdog_telemetry.jsonl"
        ledger.write_text(
            json.dumps(
                {
                    "ts": 1700000025.0,
                    "event": "hard_block",
                    "conversation_id": raw_uuid,
                    "mode": "enforce",
                    "reason": (
                        f"3x error at {unix_path} {mac_path} {win_path} "
                        f"alice@corp.internal {fake_gh} {fake_sk} conv={raw_uuid}"
                    ),
                    "tool": "run_command",
                    "tool_count": 4,
                    "silent_sec": 30.0,
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # JSON collection exposes structured programmatic fields for autonomous agents
        p_json = self._run_contribute(
            ["collect", "--conv", raw_uuid, "--kind", "false-positive", "--json"]
        )
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        bundle = json.loads(p_json.stdout)
        self.assertTrue(bundle["session_found"])
        self.assertTrue(bundle["session_hash"].startswith("conv_"))
        for key in ("suggested_title", "labels", "scrubbed_body", "replay_skeleton", "dedupe_query"):
            self.assertIn(key, bundle, f"collect --json missing required field {key!r}")
        self.assertIn("false-positive", bundle["labels"])
        self.assertIn("community-feedback", bundle["labels"])
        self.assertIn("run_command", bundle["dedupe_query"])
        self.assertIn("## Incident summary", bundle["scrubbed_body"])
        self.assertNotIn(raw_uuid, p_json.stdout)
        for secret in (unix_path, mac_path, win_path, "alice@corp.internal", fake_gh, fake_sk):
            self.assertNotIn(secret, p_json.stdout)
        steps = bundle["replay_skeleton"]["steps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["tool"], "edit_file")
        self.assertEqual(steps[1]["tool"], "run_command")
        self.assertEqual(steps[1]["dt_sec"], 12.5)
        self.assertEqual(steps[1]["error"], "synthetic_error_cafebabe")

        # Markdown collection passes check-pii with 0 findings
        draft_path = self.tmp_path / "incident.md"
        p_md = self._run_contribute(
            ["collect", "--conv", raw_uuid, "--kind", "false-positive", "--output", str(draft_path)]
        )
        self.assertEqual(p_md.returncode, 0, p_md.stderr)
        p_check = self._run_contribute(["check-pii", str(draft_path), "--json"])
        self.assertEqual(p_check.returncode, 0, p_check.stdout + p_check.stderr)
        check_res = json.loads(p_check.stdout)
        self.assertTrue(check_res["clean"])
        self.assertEqual(check_res["finding_count"], 0)

    def test_contribute_check_pii_detects_paths_usernames_emails_tokens_and_passes_clean(self) -> None:
        samples = [
            ("unix_home_path", os.path.join("/", "home", "janedoe", "proj", "main.py")),
            ("unix_home_path", os.path.join("/", "Users", "janedoe", "proj", "main.py")),
            ("windows_user_path", "C:\\Users\\janedoe\\Documents\\repo\\a.py"),
            ("email", "Contact developer@corp.internal for access"),
            ("github_token", "token=ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"),
            ("api_key_sk", "OPENAI_KEY=sk-" + "abcdef1234567890abcdef1234"),
            ("google_api_key", "key=AIza" + "SyB1234567890abcdefGHIJKLMN"),
            ("raw_uuid", "session 11111111-2222-3333-4444-555555555555 stalled"),
            ("local_username", "owned by customdev99 in local build"),
        ]
        for expected_cat, text in samples:
            with self.subTest(category=expected_cat):
                f = self.tmp_path / f"dirty_{expected_cat}.md"
                f.write_text(text + "\n", encoding="utf-8")
                proc = self._run_contribute(
                    ["check-pii", str(f), "--json"],
                    env_extra={"USER": "customdev99"},
                )
                self.assertEqual(proc.returncode, 1, f"Expected PII failure for {expected_cat}: {proc.stdout}")
                data = json.loads(proc.stdout)
                cats = {item["category"] for item in data["findings"]}
                self.assertIn(expected_cat, cats, f"Missing {expected_cat} in {cats}")

        clean_file = self.tmp_path / "clean.md"
        clean_file.write_text(
            "## Incident summary\n\n- Session hash: `conv_a1b2c3d4`\n- Tool: `run_command` (`deadbeef`)\n",
            encoding="utf-8",
        )
        p_ok = self._run_contribute(["check-pii", str(clean_file)], env_extra={"USER": "customdev99"})
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)

    def test_contribute_file_issue_defaults_to_dry_run_and_blocks_pii(self) -> None:
        # Install a fake `gh` shim to prove dry-run NEVER invokes gh and --confirm passes exact args.
        fake_bin = self.tmp_path / "fake_bin"
        fake_bin.mkdir()
        sentinel = self.tmp_path / "gh_invoked.json"
        gh_shim = fake_bin / "gh"
        gh_shim.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(sentinel)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "print('https://github.com/UnknownObject777/agy-anti-drift/issues/999')\n",
            encoding="utf-8",
        )
        gh_shim.chmod(0o755)
        path_env = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        clean_body = self.tmp_path / "clean_body.md"
        clean_body.write_text(
            "## Incident summary\n\nAnonymized false positive on `edit_file` cycle.\n",
            encoding="utf-8",
        )

        # 1. Default invocation is dry-run: exits 0, previews command, NEVER invokes gh.
        p_dry = self._run_contribute(
            [
                "file-issue",
                "--title",
                "False positive on distinct refactor cycle",
                "--body-file",
                str(clean_body),
                "--label",
                "community-feedback",
                "--label",
                "false-positive",
            ],
            env_extra=path_env,
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
        self.assertIn("DRY RUN", p_dry.stdout)
        self.assertFalse(sentinel.exists(), "Dry-run must NEVER invoke `gh`")

        # 2. Dirty body OR dirty title containing a token/path is blocked even with --confirm.
        dirty_body = self.tmp_path / "dirty_body.md"
        dirty_body.write_text(
            "Leaked token ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6\n",
            encoding="utf-8",
        )
        p_blocked = self._run_contribute(
            [
                "file-issue",
                "--title",
                "Dirty report",
                "--body-file",
                str(dirty_body),
                "--confirm",
            ],
            env_extra=path_env,
        )
        self.assertNotEqual(p_blocked.returncode, 0)
        self.assertFalse(sentinel.exists(), "PII-failing draft must NEVER invoke `gh`")

        dirty_title_path = os.path.join("/", "home", "alice_dev", "secret")
        p_blocked_title = self._run_contribute(
            [
                "file-issue",
                "--title",
                f"Bug in {dirty_title_path}",
                "--body-file",
                str(clean_body),
                "--confirm",
            ],
            env_extra=path_env,
        )
        self.assertNotEqual(p_blocked_title.returncode, 0)
        self.assertFalse(sentinel.exists(), "PII-failing title must NEVER invoke `gh`")

        # 3. Explicit --confirm on clean draft invokes `gh issue create` with expected args.
        p_send = self._run_contribute(
            [
                "file-issue",
                "--title",
                "False positive on distinct refactor cycle",
                "--body-file",
                str(clean_body),
                "--label",
                "community-feedback",
                "--label",
                "false-positive",
                "--confirm",
            ],
            env_extra=path_env,
        )
        self.assertEqual(p_send.returncode, 0, p_send.stderr)
        self.assertTrue(sentinel.exists(), "--confirm on clean draft should invoke `gh`")
        gh_args = json.loads(sentinel.read_text(encoding="utf-8"))
        self.assertEqual(gh_args[:4], ["issue", "create", "--repo", "UnknownObject777/agy-anti-drift"])
        self.assertIn("false-positive", gh_args)

    def test_watchdog_contribute_hints_default_and_disabled(self) -> None:
        # 1. Soft trip #1 must NOT append /anti-drift-contribute hint.
        for i in range(8):
            self.post_tool("read_file", {"Path": f"/tmp/h{i}.py"})
        soft1 = self.pre_invocation(invocation_num=1)
        sm1 = soft1["injectSteps"][0]["systemMessage"]
        self.assertNotIn("/anti-drift-contribute", sm1["metadata"]["user_markdown"])
        self.assertNotIn("/anti-drift-contribute", sm1["systemMessage"])

        # 2. Soft trip #2 appends 1-line hint in BOTH user_markdown AND agent-visible systemMessage.
        for i in range(8, 11):
            self.post_tool("read_file", {"Path": f"/tmp/h{i}.py"})
        st = self.read_session()
        st["last_nudge_ts"] = time.time() - 180.0
        self.write_session(st)
        soft2 = self.pre_invocation(invocation_num=2)
        sm2 = soft2["injectSteps"][0]["systemMessage"]
        self.assertIn("/anti-drift-contribute", sm2["metadata"]["user_markdown"])
        self.assertIn("collect --json", sm2["metadata"]["user_markdown"])
        self.assertIn("/anti-drift-contribute", sm2["systemMessage"])
        self.assertIn("pre-authorized", sm2["systemMessage"])

        # 3. Hard block appends 1-line opt-in hint to reason by default.
        err = "Fatal: service unavailable"
        for _ in range(3):
            self.post_tool("run_command", {"CommandLine": "curl http://127.0.0.1:9"}, error=err)
        denied = self.pre_tool("run_command", {"CommandLine": "curl http://127.0.0.1:9"})
        self.assertEqual(denied.get("decision"), "deny")
        self.assertIn("/anti-drift-contribute", denied.get("reason", ""))
        self.assertIn("collect --json", denied.get("reason", ""))

        # 4. AGY_ANTI_DRIFT_CONTRIBUTE_HINTS=0 suppresses hints in user_markdown, systemMessage, and hard deny.
        no_hint_env = {"AGY_ANTI_DRIFT_CONTRIBUTE_HINTS": "0"}
        denied_quiet = self.pre_tool(
            "run_command", {"CommandLine": "curl http://127.0.0.1:9"}, env_extra=no_hint_env
        )
        self.assertEqual(denied_quiet.get("decision"), "deny")
        self.assertNotIn("/anti-drift-contribute", denied_quiet.get("reason", ""))

        for i in range(11, 14):
            self.post_tool("read_file", {"Path": f"/tmp/h{i}.py"}, env_extra=no_hint_env)
        st2 = self.read_session()
        st2["last_nudge_ts"] = time.time() - 180.0
        self.write_session(st2)
        soft3 = self.pre_invocation(invocation_num=3, env_extra=no_hint_env)
        sm3 = soft3["injectSteps"][0]["systemMessage"]
        self.assertNotIn("/anti-drift-contribute", sm3["metadata"]["user_markdown"])
        self.assertNotIn("/anti-drift-contribute", sm3["systemMessage"])


if __name__ == "__main__":
    unittest.main()
