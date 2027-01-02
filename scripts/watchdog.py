#!/usr/bin/env python3
"""Stateful Anti-Drift Watchdog for Antigravity (AGY) lifecycle hooks.

Hook subcommands (strict camelCase protojson on stdout, always exit 0):
  - post-tool       : PostToolUse (*) state recorder -> always outputs {}
  - pre-invocation  : PreInvocation debounced soft nudge -> {} or injectSteps
  - pre-tool        : PreToolUse (*) hard loop breaker -> {} or decision: deny

CLI helper subcommands:
  - status [--conv <id>]
  - reset [--conv <id>]
  - report [--json] [--since-hours <hours>] [--mode <shadow|enforce>] [--conv <id>]
"""

import json
import os
import sys
import time

# Fast path: exit immediately when watchdog is explicitly disabled.
if (
    len(sys.argv) > 1
    and sys.argv[1].strip().lower() not in {"status", "reset", "report"}
    and os.environ.get("AGY_ANTI_DRIFT_OFF", "").strip().lower() in {"1", "true", "yes"}
):
    sys.stdout.write("{}\n")
    raise SystemExit(0)

import hashlib
import re

DEFAULT_STATE_DIR = os.path.join(
    os.path.expanduser("~"), ".gemini", "config", "plugins", "agy-anti-drift", "data"
)
RECENT_CALLS_LIMIT = 20
DEBOUNCE_MIN_NEW_TOOLS = 3
TRANSCRIPT_TAIL_BYTES = 65536
CONTRIBUTE_HINT = (
    "If false-positive or novel drift, run /anti-drift-contribute or "
    "scripts/contribute.py collect --json to draft a scrubbed upstream issue/PR "
    "(ask operator unless autonomous GitHub contributions are pre-authorized)."
)

ESCAPE_HATCH_TOOLS = frozenset(
    {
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
    }
)

EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
        "mcp_agy-fast_fast_edit_file",
    }
)

ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{6,}")
DUR_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|us|ns|s)\b")
WS_RE = re.compile(r"\s+")
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
SCHEMA_CONTEXT_RE = re.compile(
    r"\b(?:KeyError|AttributeError|ImportError|ModuleNotFoundError|ValidationError|JSONDecodeError|"
    r"invalid arguments|unknown field|protojson|context length exceeded|maximum context length|"
    r"prompt is too long|RESOURCE_EXHAUSTED)\b",
    re.IGNORECASE,
)
ARGUMENT_TYPE_ERROR_RE = re.compile(
    r"\bTypeError\s*:[^\n]*(?:argument|keyword|signature|positional parameter)",
    re.IGNORECASE,
)


def _env_int(name, default, minimum=0):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name, default, minimum=0.0):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def get_mode():
    raw = os.environ.get("AGY_ANTI_DRIFT_MODE", "enforce").strip().lower()
    return "shadow" if raw == "shadow" else "enforce"


def is_disabled():
    return os.environ.get("AGY_ANTI_DRIFT_OFF", "").strip().lower() in {"1", "true", "yes"}


def contribute_hints_enabled():
    return os.environ.get("AGY_ANTI_DRIFT_CONTRIBUTE_HINTS", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def get_state_dir():
    override = os.environ.get("AGY_ANTI_DRIFT_STATE_DIR", "").strip()
    if override:
        return os.path.expanduser(override)
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return os.path.expanduser(plugin_data)
    return DEFAULT_STATE_DIR


def get_thresholds():
    return {
        "soft_tools": _env_int("AGY_DRIFT_SOFT_TOOLS", 8, 1),
        "soft_silent_sec": _env_float("AGY_DRIFT_SOFT_SILENT_SEC", 150.0, 0.0),
        "debounce_sec": _env_float("AGY_DRIFT_DEBOUNCE_SEC", 120.0, 0.0),
        "hard_errs": _env_int("AGY_DRIFT_HARD_ERRS", 3, 2),
        "hard_repeats": _env_int("AGY_DRIFT_HARD_REPEATS", 4, 2),
        "hard_pingpong": _env_int("AGY_DRIFT_HARD_PINGPONG", 6, 4),
        "monologue_turns": _env_int("AGY_DRIFT_MONOLOGUE_TURNS", 3, 2),
        "hard_schema_errs": _env_int("AGY_DRIFT_HARD_SCHEMA_ERRS", 3, 2),
    }


def sanitize_conv_id(conv_id):
    text = str(conv_id or "").strip()
    if not text:
        return "default"
    cleaned = SAFE_ID_RE.sub("_", text).strip("._")
    return cleaned[:128] if cleaned else "default"


def session_path(state_dir, conv_id):
    return os.path.join(state_dir, "sessions", f"{sanitize_conv_id(conv_id)}.json")


def telemetry_path(state_dir):
    return os.path.join(state_dir, "watchdog_telemetry.jsonl")


def default_state(now):
    return {
        "tool_count": 0,
        "tools_since_visible": 0,
        "last_visible_ts": now,
        "last_nudge_ts": 0.0,
        "last_nudge_tool_count": 0,
        "recent_calls": [],
        # Byte position and file identity, not transcript contents or paths.
        "monologue_boundary": None,
        "schema_turn_start_count": 0,
        "consecutive_err_hash": "",
        "consecutive_err_count": 0,
        "soft_trips": 0,
        "hard_trips": 0,
        "updated_ts": now,
    }


def load_state(path, now):
    base = default_state(now)
    if not os.path.isfile(path):
        return base
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            return base
    except Exception:
        return base

    for key in base:
        if key in loaded:
            base[key] = loaded[key]
    if not isinstance(base.get("recent_calls"), list):
        base["recent_calls"] = []
    base["recent_calls"] = base["recent_calls"][-RECENT_CALLS_LIMIT:]
    return base


def save_state(path, state):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    payload = json.dumps(state, separators=(",", ":"), ensure_ascii=False)
    tmp_path = os.path.join(parent, f".wd_{os.getpid()}_{time.time_ns()}.tmp")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def append_telemetry(
    state_dir,
    *,
    event,
    conv_id,
    mode,
    reason,
    tool,
    tool_count,
    silent_sec,
    ts,
):
    try:
        tpath = telemetry_path(state_dir)
        os.makedirs(os.path.dirname(tpath), exist_ok=True)
        record = {
            "ts": round(ts, 3),
            "event": event,
            "conversation_id": conv_id,
            "mode": mode,
            "reason": reason,
            "tool": tool,
            "tool_count": int(tool_count),
            "silent_sec": round(max(0.0, silent_sec), 2),
        }
        with open(tpath, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")
    except Exception:
        pass


def normalize_tool_name(payload):
    tc = payload.get("toolCall")
    raw = ""
    if isinstance(tc, dict) and tc.get("name"):
        raw = str(tc["name"])
    else:
        for key in ("toolName", "tool_name", "stepType", "step_type"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                raw = val
                break
    raw = raw.strip()
    if raw.upper().startswith("CORTEX_STEP_TYPE_"):
        return raw[len("CORTEX_STEP_TYPE_") :].lower()
    if raw and raw == raw.upper() and "_" in raw:
        return raw.lower()
    return raw


def extract_tool_args(payload):
    tc = payload.get("toolCall")
    if isinstance(tc, dict):
        for key in ("args", "input", "arguments"):
            if key in tc and tc[key] is not None:
                return tc[key]
    for key in ("toolInput", "tool_input", "args", "arguments"):
        if key in payload and payload[key] is not None:
            return payload[key]
    return {}


def _canonicalize(obj):
    if isinstance(obj, dict):
        return {str(k): _canonicalize(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, list):
        return [_canonicalize(v) for v in obj]
    if isinstance(obj, str):
        s = obj.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, (dict, list)):
                    return _canonicalize(parsed)
            except Exception:
                pass
        return s
    return obj


def hash_args(args):
    canon = _canonicalize(args)
    raw = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def hash_error(err):
    if err is None or err is False:
        return ""
    if isinstance(err, str):
        text = err.strip()
    elif isinstance(err, (dict, list)):
        text = json.dumps(_canonicalize(err), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    else:
        text = str(err).strip()
    if not text:
        return ""
    norm = ISO_TS_RE.sub("<TS>", text)
    norm = HEX_ADDR_RE.sub("<HEX>", norm)
    norm = DUR_RE.sub("<DUR>", norm)
    norm = WS_RE.sub(" ", norm).strip()
    return hashlib.sha256(norm.encode("utf-8", errors="ignore")).hexdigest()[:16]


def classify_error(err):
    """Classify schema/symbol/context failures without storing raw error text."""
    if not err:
        return ""
    text = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
    if SCHEMA_CONTEXT_RE.search(text) or ARGUMENT_TYPE_ERROR_RE.search(text):
        return "schema_context"
    return ""


def _parse_timestamp(value):
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return ts if ts > 0 else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            num = float(s)
            if num > 1e12:
                num /= 1000.0
            return num if num > 0 else None
        except ValueError:
            pass
        try:
            import datetime

            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _extract_visible_text(obj):
    for key in ("content", "response", "text", "message"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict) and item.get("type") in (None, "text", "output_text"):
                    t = item.get("text") or item.get("content")
                    if isinstance(t, str) and t.strip():
                        parts.append(t.strip())
            if parts:
                return "\n".join(parts)
    return ""


def _is_visible_assistant_entry(obj):
    if str(obj.get("status", "")).upper() == "ERROR":
        return False
    entry_type = str(obj.get("type") or "").upper()
    role = str(obj.get("role") or "").lower()
    if entry_type:
        if entry_type not in {"PLANNER_RESPONSE", "ASSISTANT_MESSAGE", "ASSISTANT"}:
            return False
    elif role:
        if role not in {"assistant", "model"}:
            return False
    else:
        return False
    return bool(_extract_visible_text(obj))


def _is_user_input_entry(obj):
    entry_type = str(obj.get("type") or "").upper()
    source = str(obj.get("source") or "").upper()
    role = str(obj.get("role") or "").lower()
    return entry_type == "USER_INPUT" or source.startswith("USER") or role == "user"


def _transcript_marker(transcript_path):
    if not transcript_path:
        return None
    try:
        st = os.stat(os.path.expanduser(transcript_path))
        return [st.st_dev, st.st_ino, st.st_size]
    except OSError:
        return None


def _scan_monologue(transcript_path, boundary):
    """Count consecutive visible assistant turns after the last progress boundary.

    A tool/user event, unknown entry, malformed JSON, or incomplete tool call
    breaks the streak. The byte boundary also handles new turns and actual
    PostToolUse progress when a transcript has not recorded those events yet.
    """
    if not transcript_path:
        return 0, None, False
    try:
        if not os.path.isfile(os.path.expanduser(transcript_path)):
            return 0, None, False
        with open(os.path.expanduser(transcript_path), "rb") as fh:
            st = os.fstat(fh.fileno())
            marker = [st.st_dev, st.st_ino, st.st_size]
            start = max(0, st.st_size - TRANSCRIPT_TAIL_BYTES)
            if boundary is not None:
                if (
                    not isinstance(boundary, list) or len(boundary) != 3
                    or not all(isinstance(v, int) and v >= 0 for v in boundary)
                    or boundary[:2] != marker[:2] or boundary[2] > st.st_size
                ):
                    # New or truncated transcript: never infer a stall from
                    # text that may have belonged to a different user turn.
                    return 0, marker, True
                start = max(start, boundary[2])
            if start:
                fh.seek(start - 1)
                partial = fh.read(1) != b"\n"
            else:
                partial = False
            fh.seek(start)
            tail = fh.read(st.st_size - start)
        if partial:
            _, sep, tail = tail.partition(b"\n")
            if not sep:
                return 0, marker, False
        count = 0
        for line in tail.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except (ValueError, UnicodeError):
                count = 0
                continue
            if not isinstance(obj, dict) or _is_user_input_entry(obj):
                count = 0
                continue
            parts = obj.get("content")
            tool_parts = isinstance(parts, list) and any(
                isinstance(part, dict) and part.get("type") in {"tool_use", "tool_call", "function_call", "tool_result"}
                for part in parts
            )
            if (
                obj.get("tool_calls") or obj.get("toolCalls") or obj.get("toolCall")
                or obj.get("function_call") or tool_parts or not _is_visible_assistant_entry(obj)
            ):
                count = 0
                continue
            count += 1
        return count, marker, False
    except (OSError, ValueError, TypeError):
        return 0, None, False


def scan_transcript_timestamps(transcript_path):
    """Return (latest_visible_assistant_ts, latest_user_input_ts) from transcript tail."""
    if not transcript_path:
        return None, None
    p = os.path.expanduser(transcript_path)
    if not os.path.isfile(p):
        return None, None
    try:
        st = os.stat(p)
        size = st.st_size
        if size <= 0:
            return None, None
        with open(p, "rb") as fh:
            if size > TRANSCRIPT_TAIL_BYTES:
                fh.seek(size - TRANSCRIPT_TAIL_BYTES)
                chunk = fh.read().decode("utf-8", errors="ignore")
                nl = chunk.find("\n")
                if nl != -1:
                    chunk = chunk[nl + 1 :]
            else:
                chunk = fh.read().decode("utf-8", errors="ignore")
    except Exception:
        return None, None

    latest_visible = None
    latest_user = None
    lines = [ln.strip() for ln in chunk.splitlines() if ln.strip()]
    last_idx = len(lines) - 1
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        ts = None
        for key in ("created_at", "createdAt", "timestamp", "ts"):
            if key in obj:
                ts = _parse_timestamp(obj[key])
                if ts is not None:
                    break

        if _is_visible_assistant_entry(obj):
            if ts is None and idx == last_idx:
                ts = st.st_mtime
            if ts is not None and (latest_visible is None or ts > latest_visible):
                latest_visible = ts
        elif _is_user_input_entry(obj):
            if ts is not None and (latest_user is None or ts > latest_user):
                latest_user = ts

    return latest_visible, latest_user


def maybe_reset_on_visible(
    state,
    transcript_path,
    *,
    state_dir,
    conv_id,
    mode,
    now,
    tool="",
    allow_user_turn_reset=False,
):
    visible_ts, user_ts = scan_transcript_timestamps(transcript_path)
    last_vis = float(state.get("last_visible_ts") or 0.0)
    if visible_ts is not None and visible_ts > last_vis:
        silent_sec = max(0.0, now - last_vis) if last_vis > 0 else 0.0
        state["tools_since_visible"] = 0
        state["last_visible_ts"] = visible_ts
        state["updated_ts"] = now
        append_telemetry(
            state_dir,
            event="reset_on_visible",
            conv_id=conv_id,
            mode=mode,
            reason="newer_visible_assistant_text",
            tool=tool,
            tool_count=int(state.get("tool_count", 0)),
            silent_sec=silent_sec,
            ts=now,
        )
        return True

    if allow_user_turn_reset and user_ts is not None and user_ts > last_vis:
        recent = state.get("recent_calls") or []
        last_tool_ts = float(recent[-1].get("ts", 0.0)) if recent else 0.0
        if user_ts > last_tool_ts:
            state["tools_since_visible"] = 0
            state["last_visible_ts"] = user_ts
            state["updated_ts"] = now
            return True
    return False


def handle_post_tool(payload, state_dir, mode, now):
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "default")
    spath = session_path(state_dir, conv_id)
    state = load_state(spath, now)

    tool = normalize_tool_name(payload)
    args_h = hash_args(extract_tool_args(payload))
    err_val = payload.get("error")
    if not err_val and payload.get("errorMessage"):
        err_val = payload.get("errorMessage")
    err_h = hash_error(err_val)

    state["tool_count"] = int(state.get("tool_count", 0)) + 1
    state["tools_since_visible"] = int(state.get("tools_since_visible", 0)) + 1

    recent = list(state.get("recent_calls") or [])
    recent.append({
        "tool": tool, "args_hash": args_h, "err_hash": err_h,
        "err_class": classify_error(err_val), "ts": round(now, 3),
    })
    state["recent_calls"] = recent[-RECENT_CALLS_LIMIT:]

    if err_h:
        if state.get("consecutive_err_hash") == err_h:
            state["consecutive_err_count"] = int(state.get("consecutive_err_count", 0)) + 1
        else:
            state["consecutive_err_hash"] = err_h
            state["consecutive_err_count"] = 1
    else:
        state["consecutive_err_hash"] = ""
        state["consecutive_err_count"] = 0

    transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")
    # If the hook omitted the transcript path, establish a conservative
    # boundary the next time it is available instead of rereading old turns.
    state["monologue_boundary"] = _transcript_marker(transcript_path) if transcript_path else []
    if transcript_path:
        maybe_reset_on_visible(
            state,
            transcript_path,
            state_dir=state_dir,
            conv_id=conv_id,
            mode=mode,
            now=now,
            tool=tool,
        )

    state["updated_ts"] = now
    save_state(spath, state)
    return {}


def handle_pre_invocation(payload, state_dir, mode, now):
    raw_inv = payload.get("invocationNum")
    if raw_inv is None:
        raw_inv = payload.get("invocation_num", 0)
    try:
        invocation_num = int(raw_inv)
    except (TypeError, ValueError):
        invocation_num = 0

    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "default")
    spath = session_path(state_dir, conv_id)
    transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")

    # Never inject on turn 0 (avoids colliding with turn-0 hooks such as agy-fast / claude-note / unslop-zh).
    # Reset the silence timer and per-turn silent tool counter at the start of a brand-new user turn
    # so human AFK idle time between prompts never triggers a false silence nudge on the next turn.
    if invocation_num == 0:
        if os.path.isfile(spath) or transcript_path:
            state = load_state(spath, now)
            state["last_visible_ts"] = now
            state["tools_since_visible"] = 0
            state["monologue_boundary"] = _transcript_marker(transcript_path)
            state["schema_turn_start_count"] = int(state.get("tool_count", 0))
            state["updated_ts"] = now
            save_state(spath, state)
        return {}

    if not os.path.isfile(spath) and not transcript_path:
        return {}

    state = load_state(spath, now)
    boundary = state.get("monologue_boundary")
    if boundary is None and state.get("recent_calls"):
        # A pre-upgrade session has no reliable boundary for its old text.
        boundary = []
    monologue_turns, monologue_end, transcript_changed = _scan_monologue(transcript_path, boundary)
    if transcript_changed:
        state["monologue_boundary"] = monologue_end
        save_state(spath, state)
    if transcript_path:
        if maybe_reset_on_visible(
            state,
            transcript_path,
            state_dir=state_dir,
            conv_id=conv_id,
            mode=mode,
            now=now,
        ):
            save_state(spath, state)

    th = get_thresholds()
    tool_count = int(state.get("tool_count", 0))
    tools_since_visible = int(state.get("tools_since_visible", 0))
    last_visible_ts = float(state.get("last_visible_ts") or now)
    silent_sec = max(0.0, now - last_visible_ts)
    consec_errs = int(state.get("consecutive_err_count", 0))

    reasons = []
    monologue_stall = monologue_turns >= th["monologue_turns"]
    if monologue_stall:
        reasons.append(f"monologue_stall={monologue_turns}")
    if consec_errs >= 2:
        reasons.append(f"consecutive_errors={consec_errs}")
    if tools_since_visible >= th["soft_tools"]:
        reasons.append(f"tools_since_visible={tools_since_visible}>={th['soft_tools']}")
    if tools_since_visible >= 2 and silent_sec >= th["soft_silent_sec"]:
        reasons.append(f"silent={int(silent_sec)}s>={int(th['soft_silent_sec'])}s")

    if not reasons:
        return {}

    last_nudge_ts = float(state.get("last_nudge_ts") or 0.0)
    last_nudge_tools = int(state.get("last_nudge_tool_count", 0))
    if last_nudge_ts > 0:
        if (now - last_nudge_ts) < th["debounce_sec"]:
            return {}
        if not monologue_stall and (tool_count - last_nudge_tools) < DEBOUNCE_MIN_NEW_TOOLS:
            return {}

    reason_str = ", ".join(reasons)
    recent = state.get("recent_calls") or []
    last_tool = str(recent[-1].get("tool", "")) if recent else ""

    state["soft_trips"] = int(state.get("soft_trips", 0)) + 1
    state["last_nudge_ts"] = now
    state["last_nudge_tool_count"] = tool_count
    # A new monologue nudge requires fresh consecutive turns, not repeated
    # PreInvocation calls against the same transcript tail.
    if monologue_end is not None:
        state["monologue_boundary"] = monologue_end
    state["updated_ts"] = now
    save_state(spath, state)

    append_telemetry(
        state_dir,
        event="soft_trip",
        conv_id=conv_id,
        mode=mode,
        reason=reason_str,
        tool=last_tool,
        tool_count=tool_count,
        silent_sec=silent_sec,
        ts=now,
    )

    if mode == "shadow":
        return {}

    sys_msg = (
        f"[agy-anti-drift] Soft progress & falsification check ({reason_str}).\n"
        "1. Falsification: state your current hypothesis, any contradicting evidence, and whether to pivot.\n"
        "2. Visibility: emit a brief visible update (Confirmed / Open / Next) or update_steps before more tool calls.\n"
        "3. Impasse: if blocked after 2 failed hypotheses, report IMPASSE with evidence instead of retrying."
    )
    user_md = (
        f"**[agy-anti-drift]** Watchdog check ({reason_str}; "
        f"{tools_since_visible} silent tools, {int(silent_sec)}s since last update)."
    )
    if state["soft_trips"] >= 2 and contribute_hints_enabled():
        sys_msg += "\n" + CONTRIBUTE_HINT
        user_md += "\n" + CONTRIBUTE_HINT
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": sys_msg,
                    "metadata": {"user_markdown": user_md},
                }
            }
        ]
    }


def _has_tdd_progress(calls, matching_calls=None):
    """Return True if calls show an edit-test cycle where the error hash changed between runs."""
    has_edit = any(str(c.get("tool", "")).lower() in EDIT_TOOLS for c in calls)
    if not has_edit:
        return False
    source = matching_calls if matching_calls is not None else calls
    errs = [str(c.get("err_hash") or "") for c in source if c.get("err_hash")]
    return len(errs) >= 2 and len(set(errs)) >= 2 and errs[-1] != errs[-2]


def detect_hard_loop(state, tool, args_h, th):
    recent = list(state.get("recent_calls") or [])
    hard_errs = th["hard_errs"]
    hard_repeats = th["hard_repeats"]
    hard_pingpong = th["hard_pingpong"]

    # Signature 1: consecutive identical error hash when repeating a failing (tool, args_hash)
    # from the active error streak (allows pivoting to EDIT_TOOLS or a genuinely different command).
    consec_errs = int(state.get("consecutive_err_count", 0))
    consec_hash = str(state.get("consecutive_err_hash") or "")
    if consec_errs >= hard_errs and consec_hash:
        streak_len = min(len(recent), consec_errs)
        streak_pairs = {
            (c.get("tool"), c.get("args_hash")) for c in recent[-streak_len:]
        } if streak_len > 0 else set()
        if (tool, args_h) in streak_pairs:
            return f"{consec_errs}x consecutive identical error ({consec_hash[:8]})"

    if len(recent) >= hard_errs:
        tail_errs = recent[-hard_errs:]
        if all(
            c.get("tool") == tool and c.get("args_hash") == args_h and bool(c.get("err_hash"))
            for c in tail_errs
        ):
            return f"{hard_errs}x consecutive failing identical call ({tool})"

    # Signature 2: 4+ identical (tool, args_hash) in last 6 calls (including incoming call)
    window_prev = recent[-5:]
    matches = [c for c in window_prev if c.get("tool") == tool and c.get("args_hash") == args_h]
    if len(matches) + 1 >= hard_repeats:
        if not _has_tdd_progress(window_prev, matches):
            return f"{len(matches) + 1}x identical ({tool}, {args_h[:8]}) in last 6 calls"

    # Signature 3: 6+ alternating A-B ping-pong calls (A,B,A,B,A,B)
    if len(recent) >= hard_pingpong - 1:
        seq = recent[-(hard_pingpong - 1) :] + [{"tool": tool, "args_hash": args_h, "err_hash": ""}]
        pairs = [(str(c.get("tool", "")), str(c.get("args_hash", ""))) for c in seq]
        even_p = pairs[0::2]
        odd_p = pairs[1::2]
        if len(set(even_p)) == 1 and len(set(odd_p)) == 1 and even_p[0] != odd_p[0]:
            if not _has_tdd_progress(seq[:-1]):
                return f"{hard_pingpong}x alternating ping-pong ({even_p[0][0]} <-> {odd_p[0][0]})"

        # Tool-level ping-pong: block when test errors repeat unchanged, EXCEPT legitimate TDD
        # cycles where EDIT_TOOLS args_hash changes on every edit (even when AGY reports bare "exit status 1").
        tools_seq = [str(c.get("tool", "")) for c in seq]
        even_t = tools_seq[0::2]
        odd_t = tools_seq[1::2]
        if len(set(even_t)) == 1 and len(set(odd_t)) == 1 and even_t[0] != odd_t[0]:
            prior_errs = [str(c.get("err_hash") or "") for c in seq[:-1] if c.get("err_hash")]
            if len(prior_errs) >= 2 and len(set(prior_errs)) == 1:
                edit_args = [
                    str(c.get("args_hash", ""))
                    for c in seq
                    if str(c.get("tool", "")).lower() in EDIT_TOOLS
                ]
                distinct_tdd_edits = len(edit_args) >= 2 and len(set(edit_args)) == len(edit_args)
                if not distinct_tdd_edits:
                    return (
                        f"{hard_pingpong}x alternating ping-pong ({even_t[0]} <-> {odd_t[0]}) "
                        f"with unchanged error ({prior_errs[0][:8]})"
                    )

    # Signature 5: varying schema/context failures without grounded progress.
    # Allow the incoming edit to break the streak as well; existing detectors
    # still guard repeated/reverted edits, and escape hatches bypass all denies.
    hard_schema_errs = th["hard_schema_errs"]
    since_user_turn = int(state.get("tool_count", 0)) - int(state.get("schema_turn_start_count", 0))
    if tool.lower() not in EDIT_TOOLS and min(len(recent), since_user_turn) >= hard_schema_errs:
        tail = recent[-hard_schema_errs:]
        if (
            all(
                c.get("err_class") == "schema_context"
                and str(c.get("tool", "")).lower() not in ESCAPE_HATCH_TOOLS | EDIT_TOOLS
                for c in tail
            )
            # Identical errors/calls are already handled by Signatures 1–3.
            # In particular, preserve the existing genuine-pivot exemption
            # after an identical-error trip rather than locking every command.
            and len({c.get("err_hash") for c in tail}) > 1
            and len({(c.get("tool"), c.get("args_hash")) for c in tail}) > 1
        ):
            return f"{hard_schema_errs}x consecutive schema_context errors without inspection or edit"

    return None


def handle_pre_tool(payload, state_dir, mode, now):
    tool = normalize_tool_name(payload)
    if not tool or tool.lower() in ESCAPE_HATCH_TOOLS:
        return {}

    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "default")
    spath = session_path(state_dir, conv_id)
    if not os.path.isfile(spath):
        return {}

    state = load_state(spath, now)
    args_h = hash_args(extract_tool_args(payload))
    th = get_thresholds()

    trip_reason = detect_hard_loop(state, tool, args_h, th)
    if not trip_reason:
        return {}

    last_visible_ts = float(state.get("last_visible_ts") or now)
    silent_sec = max(0.0, now - last_visible_ts)
    tool_count = int(state.get("tool_count", 0))

    state["hard_trips"] = int(state.get("hard_trips", 0)) + 1
    state["updated_ts"] = now
    save_state(spath, state)

    append_telemetry(
        state_dir,
        event="hard_block",
        conv_id=conv_id,
        mode=mode,
        reason=trip_reason,
        tool=tool,
        tool_count=tool_count,
        silent_sec=silent_sec,
        ts=now,
    )

    if mode == "shadow":
        return {}

    reason = (
        f"[agy-anti-drift] Hard loop breaker triggered ({trip_reason}). "
        "Stop repeating this call, report partial findings or IMPASSE, and change approach."
    )
    if contribute_hints_enabled():
        reason += " " + CONTRIBUTE_HINT
    return {
        "decision": "deny",
        "reason": reason,
    }


def _parse_conv_flag(argv):
    for i, arg in enumerate(argv):
        if arg == "--conv" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--conv="):
            return arg.split("=", 1)[1]
    return None


def cmd_status(argv, state_dir, mode, now):
    conv = _parse_conv_flag(argv)
    tpath = telemetry_path(state_dir)
    telemetry_count = 0
    if os.path.isfile(tpath):
        try:
            with open(tpath, "r", encoding="utf-8") as fh:
                telemetry_count = sum(1 for _ in fh)
        except Exception:
            telemetry_count = 0

    if conv:
        spath = session_path(state_dir, conv)
        exists = os.path.isfile(spath)
        data = load_state(spath, now) if exists else None
        return {
            "mode": mode,
            "disabled": is_disabled(),
            "state_dir": state_dir,
            "conversation_id": conv,
            "found": exists,
            "session": data,
            "telemetry_events": telemetry_count,
        }

    sessions_dir = os.path.join(state_dir, "sessions")
    summaries = []
    if os.path.isdir(sessions_dir):
        entries = []
        for name in os.listdir(sessions_dir):
            if name.endswith(".json"):
                fp = os.path.join(sessions_dir, name)
                try:
                    entries.append((os.stat(fp).st_mtime, name[:-5], fp))
                except OSError:
                    continue
        entries.sort(reverse=True)
        for _, stem, fp in entries:
            try:
                with open(fp, "r", encoding="utf-8") as fh:
                    st = json.load(fh)
                if not isinstance(st, dict):
                    continue
                last_vis = float(st.get("last_visible_ts") or now)
                summaries.append(
                    {
                        "conversation_id": stem,
                        "tool_count": int(st.get("tool_count", 0)),
                        "tools_since_visible": int(st.get("tools_since_visible", 0)),
                        "silent_sec": round(max(0.0, now - last_vis), 1),
                        "consecutive_err_count": int(st.get("consecutive_err_count", 0)),
                        "soft_trips": int(st.get("soft_trips", 0)),
                        "hard_trips": int(st.get("hard_trips", 0)),
                        "updated_ts": st.get("updated_ts", 0),
                    }
                )
            except Exception:
                continue

    return {
        "mode": mode,
        "disabled": is_disabled(),
        "state_dir": state_dir,
        "sessions": summaries,
        "telemetry_events": telemetry_count,
    }


def cmd_reset(argv, state_dir):
    conv = _parse_conv_flag(argv)
    removed = 0
    if conv:
        spath = session_path(state_dir, conv)
        if os.path.isfile(spath):
            try:
                os.unlink(spath)
                removed = 1
            except OSError:
                pass
        return {"reset": True, "conversation_id": conv, "removed": removed}

    sessions_dir = os.path.join(state_dir, "sessions")
    if os.path.isdir(sessions_dir):
        for name in os.listdir(sessions_dir):
            if name.endswith(".json"):
                try:
                    os.unlink(os.path.join(sessions_dir, name))
                    removed += 1
                except OSError:
                    pass
    return {"reset": True, "removed": removed}



def cmd_report(argv, state_dir, now):
    """Summarize the existing ledger without modifying state or recording data."""
    import argparse
    import html
    import math
    import statistics
    from collections import Counter

    parser = argparse.ArgumentParser(prog="watchdog.py report", exit_on_error=False)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--since-hours", type=float)
    parser.add_argument("--mode", choices=("shadow", "enforce"))
    parser.add_argument("--conv")
    try:
        args = parser.parse_args(argv)
    except (argparse.ArgumentError, SystemExit):
        return 0
    if args.since_hours is not None and (
        not math.isfinite(args.since_hours) or args.since_hours < 0
    ):
        sys.stderr.write("--since-hours must be a finite, non-negative number\n")
        return 0

    modes = ("shadow", "enforce")
    events = ("soft_trip", "hard_block", "reset_on_visible")
    trips = events[:2]
    by_mode = {
        mode: dict.fromkeys((*events, "total", "sessions_seen"), 0) for mode in modes
    }
    by_event = Counter()
    by_reason = Counter()
    by_tool = Counter()
    sessions = {mode: set() for mode in modes}
    silent_samples = []
    tool_samples = []
    skipped = 0
    cutoff = None if args.since_hours is None else now - args.since_hours * 3600

    def label(value):
        # Keep local report labels single-line; never reproduce control characters.
        return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", value).split()) or "(none)"

    def finite_number(value):
        return (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value)
        )

    try:
        with open(telemetry_path(state_dir), "rb") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw.decode("utf-8"))
                    if not isinstance(row, dict):
                        raise ValueError("expected an object")
                    ts, event, mode, conv = (row.get(k) for k in (
                        "ts", "event", "mode", "conversation_id",
                    ))
                    reason, tool = (row.get(k) for k in ("reason", "tool"))
                    silent, count = (row.get(k) for k in ("silent_sec", "tool_count"))
                    if (
                        not finite_number(ts) or event not in events or mode not in modes
                        or not isinstance(conv, str) or not conv
                        or not isinstance(reason, str) or not isinstance(tool, str)
                        or not finite_number(silent) or silent < 0
                        or type(count) is not int or count < 0
                    ):
                        raise ValueError("invalid telemetry fields")
                except (ValueError, UnicodeError, OverflowError):
                    skipped += 1
                    continue

                if cutoff is not None and ts < cutoff:
                    continue
                if args.mode is not None and mode != args.mode:
                    continue
                if args.conv is not None and conv != args.conv:
                    continue

                by_mode[mode][event] += 1
                by_mode[mode]["total"] += 1
                sessions[mode].add(conv)
                by_event[event] += 1
                by_reason[label(reason)] += 1
                by_tool[label(tool)] += 1
                if event in trips:
                    silent_samples.append(silent)
                    tool_samples.append(count)
    except OSError:
        # Missing or unreadable ledgers are valid empty (or partial) reports.
        pass

    for mode in modes:
        by_mode[mode]["sessions_seen"] = len(sessions[mode])
    report = {
        "state_dir": state_dir,
        "total_events": sum(by_event.values()),
        "skipped_malformed_lines": skipped,
        "sessions_seen": len(set().union(*sessions.values())),
        "by_mode": by_mode,
        "by_event": dict(by_event),
        "by_reason": dict(by_reason),
        "by_tool": dict(by_tool),
        "trip_metrics": {
            "median_silent_sec": statistics.median(silent_samples) if silent_samples else None,
            "max_silent_sec": max(silent_samples, default=None),
            "median_tool_count": statistics.median(tool_samples) if tool_samples else None,
            "max_tool_count": max(tool_samples, default=None),
        },
    }
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        return 0

    def markdown_label(value):
        return html.escape(label(value)).replace("|", r"\|").replace("`", r"\`")

    lines = [
        "# Watchdog telemetry report",
        "",
        f"Events: {report['total_events']} | Sessions: {report['sessions_seen']} | "
        f"Malformed lines skipped: {skipped}",
        "",
        "| Mode | Soft trips | Hard blocks | Visible resets | Total | Sessions |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode in modes:
        values = by_mode[mode]
        lines.append(
            f"| {mode} | {values['soft_trip']} | {values['hard_block']} | "
            f"{values['reset_on_visible']} | {values['total']} | {values['sessions_seen']} |"
        )
    for heading, counts in (("Reasons", by_reason), ("Tools", by_tool)):
        lines.extend(("", f"## {heading}", "", "| Name | Events |", "| --- | ---: |"))
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"| {markdown_label(name)} | {count} |")
        if not counts:
            lines.append("| (none) | 0 |")
    lines.extend(("", "## Trip metrics", "", "| Metric | Value |", "| --- | ---: |"))
    for name, value in report["trip_metrics"].items():
        lines.append(f"| {name} | {value if value is not None else 'n/a'} |")
    sys.stdout.write("\n".join(lines) + "\n")
    return 0

def _read_stdin_json():
    raw = sys.stdin.read()
    if not raw or not raw.strip():
        return {}
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def main():
    try:
        subcmd = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
        state_dir = get_state_dir()
        mode = get_mode()
        now = time.time()

        if subcmd == "status":
            result = cmd_status(sys.argv[2:], state_dir, mode, now)
            sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
            return 0
        if subcmd == "reset":
            result = cmd_reset(sys.argv[2:], state_dir)
            sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
            return 0

        if subcmd == "report":
            return cmd_report(sys.argv[2:], state_dir, now)

        if is_disabled():
            sys.stdout.write("{}\n")
            return 0

        payload = _read_stdin_json()
        if subcmd == "post-tool":
            out = handle_post_tool(payload, state_dir, mode, now)
        elif subcmd == "pre-invocation":
            out = handle_pre_invocation(payload, state_dir, mode, now)
        elif subcmd == "pre-tool":
            out = handle_pre_tool(payload, state_dir, mode, now)
        else:
            out = {}

        sys.stdout.write(json.dumps(out, separators=(",", ":"), ensure_ascii=False) + "\n")
        return 0
    except Exception:
        sys.stdout.write("{}\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
