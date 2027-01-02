#!/usr/bin/env python3
"""Reproducible A/B evaluation harness for agy-anti-drift.

Modes:
  --mode replay (default, zero LLM cost, deterministic):
      Auto-discovers every `*.json` scenario under `tests/scenarios/drift/` and
      `tests/scenarios/healthy/` (sorted deterministically by filename), validates
      their schema, and runs each trajectory through the real `scripts/watchdog.py`
      subprocess comparing Arm A (baseline / shadow) vs Arm B (agy-anti-drift enforce).

  --mode live (opt-in, invokes local `agy -p`):
      Runs paired headless `agy -p` A/B trials on controlled local micro-tasks
      comparing AGY_ANTI_DRIFT_OFF=1 vs AGY_ANTI_DRIFT_MODE=enforce, joins exact
      token/turn/wall-time metrics from AGY's transcript.jsonl, and writes
      structured results to `tests/ab_results.json`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_SCRIPT = REPO_ROOT / "scripts" / "watchdog.py"
SCENARIOS_DIR = Path(__file__).resolve().parent / "scenarios"
DEFAULT_LIVE_OUTPUT = Path(__file__).resolve().parent / "ab_results.json"

SCENARIO_SCHEMA_VERSION = "1"
VALID_SCENARIO_CATEGORIES = ("drift", "healthy")
ALLOWED_SCENARIO_KEYS = frozenset(
    {
        "schema_version",
        "scenario_id",
        "category",
        "pattern",
        "description",
        "stops_on_soft",
        "steps",
    }
)
ALLOWED_STEP_KEYS = frozenset(
    {
        "tool",
        "kind",
        "args",
        "error",
        "dt_sec",
        "visible_before",
        "visible_after",
        "wasted",
        "new_turn",
    }
)


@dataclass
class PlannedStep:
    tool: str | None
    args: dict[str, Any]
    error: str | None = None
    dt_sec: float = 5.0
    visible_before: str | None = None
    visible_after: str | None = None
    wasted: bool = False
    new_turn: bool = False
    kind: str = "tool"


@dataclass
class ReplayScenario:
    scenario_id: str
    category: str  # "drift" or "healthy"
    pattern: str
    description: str
    steps: list[PlannedStep]
    stops_on_soft: bool = False


def validate_scenario_dict(
    data: Any,
    *,
    source: str = "<memory>",
    expected_category: str | None = None,
) -> ReplayScenario:
    """Validate a raw JSON scenario object and return a typed ReplayScenario."""
    if not isinstance(data, dict):
        raise ValueError(f"{source}: top-level JSON value must be an object")

    unknown_top = set(data.keys()) - ALLOWED_SCENARIO_KEYS
    if unknown_top:
        raise ValueError(f"{source}: unknown top-level key(s): {sorted(unknown_top)}")

    schema_version = data.get("schema_version", SCENARIO_SCHEMA_VERSION)
    if not isinstance(schema_version, str) or schema_version != SCENARIO_SCHEMA_VERSION:
        raise ValueError(
            f"{source}: unsupported schema_version {schema_version!r} "
            f"(expected {SCENARIO_SCHEMA_VERSION!r})"
        )

    scenario_id = data.get("scenario_id")
    if not isinstance(scenario_id, str) or not scenario_id.strip():
        raise ValueError(f"{source}: 'scenario_id' must be a non-empty string")
    scenario_id = scenario_id.strip()

    category = data.get("category")
    if category not in VALID_SCENARIO_CATEGORIES:
        raise ValueError(
            f"{source}: 'category' must be one of {VALID_SCENARIO_CATEGORIES}, got {category!r}"
        )
    if expected_category is not None and category != expected_category:
        raise ValueError(
            f"{source}: 'category' is {category!r} but file is under '{expected_category}/'"
        )

    pattern = data.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError(f"{source}: 'pattern' must be a non-empty string")

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"{source}: 'description' must be a non-empty string")

    stops_on_soft = data.get("stops_on_soft", False)
    if not isinstance(stops_on_soft, bool):
        raise ValueError(f"{source}: 'stops_on_soft' must be a boolean")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError(f"{source}: 'steps' must be a non-empty list")

    steps: list[PlannedStep] = []
    for idx, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            raise ValueError(f"{source}: steps[{idx}] must be an object")
        unknown_step = set(raw_step.keys()) - ALLOWED_STEP_KEYS
        if unknown_step:
            raise ValueError(
                f"{source}: steps[{idx}] has unknown key(s): {sorted(unknown_step)}"
            )

        kind = raw_step.get("kind", "tool")
        if kind not in ("tool", "assistant"):
            raise ValueError(f"{source}: steps[{idx}].kind must be tool or assistant")
        tool = raw_step.get("tool")
        if kind == "tool" and (not isinstance(tool, str) or not tool.strip()):
            raise ValueError(f"{source}: steps[{idx}].tool must be a non-empty string")
        if kind == "assistant" and any(key in raw_step for key in ("tool", "args", "error", "visible_before")):
            raise ValueError(f"{source}: steps[{idx}] assistant step must not contain tool fields or visible_before")

        args = raw_step.get("args", {})
        if not isinstance(args, dict):
            raise ValueError(f"{source}: steps[{idx}].args must be an object")

        error = raw_step.get("error")
        if error is not None and not isinstance(error, str):
            raise ValueError(f"{source}: steps[{idx}].error must be a string or null")

        dt_sec = raw_step.get("dt_sec", 5.0)
        if isinstance(dt_sec, bool) or not isinstance(dt_sec, (int, float)) or dt_sec < 0:
            raise ValueError(
                f"{source}: steps[{idx}].dt_sec must be a non-negative number"
            )

        visible_before = raw_step.get("visible_before")
        if visible_before is not None and not isinstance(visible_before, str):
            raise ValueError(
                f"{source}: steps[{idx}].visible_before must be a string or null"
            )

        visible_after = raw_step.get("visible_after")
        if visible_after is not None and not isinstance(visible_after, str):
            raise ValueError(
                f"{source}: steps[{idx}].visible_after must be a string or null"
            )
        if kind == "assistant" and not (isinstance(visible_after, str) and visible_after.strip()):
            raise ValueError(f"{source}: steps[{idx}] assistant step requires visible_after")

        wasted = raw_step.get("wasted", False)
        if not isinstance(wasted, bool):
            raise ValueError(f"{source}: steps[{idx}].wasted must be a boolean")

        new_turn = raw_step.get("new_turn", False)
        if not isinstance(new_turn, bool):
            raise ValueError(f"{source}: steps[{idx}].new_turn must be a boolean")

        steps.append(
            PlannedStep(
                tool=tool.strip() if kind == "tool" else None,
                args=args,
                error=error,
                dt_sec=float(dt_sec),
                visible_before=visible_before,
                visible_after=visible_after,
                wasted=wasted,
                new_turn=new_turn,
                kind=kind,
            )
        )

    return ReplayScenario(
        scenario_id=scenario_id,
        category=category,
        pattern=pattern.strip(),
        description=description.strip(),
        steps=steps,
        stops_on_soft=stops_on_soft,
    )


def load_scenario_file(
    path: Path, *, expected_category: str | None = None
) -> ReplayScenario:
    """Load and validate a single JSON replay scenario file."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{path}: failed to read scenario file: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    return validate_scenario_dict(
        data, source=str(path), expected_category=expected_category
    )


def load_replay_scenarios(
    scenarios_dir: Path | None = None,
) -> list[ReplayScenario]:
    """Auto-discover and validate all *.json scenarios under drift/ and healthy/."""
    root = Path(scenarios_dir) if scenarios_dir is not None else SCENARIOS_DIR
    scenarios: list[ReplayScenario] = []
    seen_ids: dict[str, Path] = {}
    counts_by_cat: dict[str, int] = {cat: 0 for cat in VALID_SCENARIO_CATEGORIES}

    for category in VALID_SCENARIO_CATEGORIES:
        cat_dir = root / category
        if not cat_dir.is_dir():
            raise ValueError(f"Scenario directory not found: {cat_dir}")
        for json_file in sorted(cat_dir.glob("*.json"), key=lambda p: p.name):
            sc = load_scenario_file(json_file, expected_category=category)
            if sc.scenario_id in seen_ids:
                raise ValueError(
                    f"{json_file}: duplicate scenario_id {sc.scenario_id!r} "
                    f"(already defined in {seen_ids[sc.scenario_id]})"
                )
            seen_ids[sc.scenario_id] = json_file
            scenarios.append(sc)
            counts_by_cat[category] += 1

    for category, count in counts_by_cat.items():
        if count == 0:
            raise ValueError(
                f"No *.json scenario files found under {root / category}"
            )

    return scenarios


def build_replay_scenarios(
    scenarios_dir: Path | None = None,
) -> list[ReplayScenario]:
    """Load all registered replay scenarios from tests/scenarios/{drift,healthy}/*.json."""
    return load_replay_scenarios(scenarios_dir)


def _shift_session_clock(session_path: Path, delta_sec: float) -> None:
    """Shift stored timestamps backward by delta_sec to simulate elapsed wall-clock time."""
    if delta_sec <= 0 or not session_path.exists():
        return
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except Exception:
        return
    for key in ("last_visible_ts", "last_nudge_ts", "updated_ts"):
        val = data.get(key)
        if isinstance(val, (int, float)) and val > 0:
            data[key] = float(val) - delta_sec
    recent = data.get("recent_calls")
    if isinstance(recent, list):
        for entry in recent:
            if isinstance(entry, dict) and isinstance(entry.get("ts"), (int, float)):
                entry["ts"] = float(entry["ts"]) - delta_sec
    session_path.write_text(json.dumps(data), encoding="utf-8")


def _append_visible_message(transcript_path: Path, step_index: int, text: str) -> None:
    ts = datetime.now(timezone.utc) + timedelta(seconds=1.0)
    rec = {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": "gemini-4-neon-high",
        "input_tokens": 4000,
        "cache_read_tokens": 1500,
        "output_tokens": 80,
        "content": text,
        "truncated_fields": [],
    }
    with transcript_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _append_replay_boundary(transcript_path: Path, step_index: int, kind: str) -> None:
    """Record synthetic user/tool progress, without tool arguments or outputs."""
    entry = {"step_index": step_index, "type": kind, "status": "DONE"}
    with transcript_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _invoke_hook(
    subcmd: str, payload: dict[str, Any], env: dict[str, str]
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(WATCHDOG_SCRIPT), subcmd],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        raise RuntimeError(
            f"watchdog {subcmd} exited {proc.returncode}: stderr={proc.stderr!r}"
        )
    parsed = json.loads(proc.stdout.strip())
    if not isinstance(parsed, dict):
        raise RuntimeError(f"watchdog {subcmd} returned non-object JSON: {parsed!r}")
    return parsed, elapsed_ms


def run_single_replay(
    scenario: ReplayScenario, mode: str
) -> dict[str, Any]:
    """Execute one scenario under `mode` ('shadow' or 'enforce')."""
    with tempfile.TemporaryDirectory(prefix=f"ab_{mode}_{scenario.scenario_id}_") as td:
        td_path = Path(td)
        state_dir = td_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        transcript_path = td_path / "transcript.jsonl"
        conv_id = f"{scenario.scenario_id}-{mode}"
        session_path = state_dir / "sessions" / f"{conv_id}.json"

        env = os.environ.copy()
        for k in list(env.keys()):
            if k.startswith("AGY_ANTI_DRIFT_") or k.startswith("AGY_DRIFT_"):
                env.pop(k, None)
        env["AGY_ANTI_DRIFT_STATE_DIR"] = str(state_dir)
        env["AGY_ANTI_DRIFT_MODE"] = mode

        latencies_ms: list[float] = []
        soft_trips = 0
        hard_blocks = 0
        first_intervention_step: int | None = None
        first_intervention_kind: str | None = None
        executed_steps = 0
        wasted_executed = 0
        total_wasted_planned = sum(1 for st in scenario.steps if st.wasted)
        invocation_num = 0
        step_counter = 0

        for idx, step in enumerate(scenario.steps):
            step_num = idx + 1
            if idx > 0 and step.dt_sec > 0:
                _shift_session_clock(session_path, step.dt_sec)

            if idx == 0 or step.new_turn:
                invocation_num = 0
                step_counter += 1
                _append_replay_boundary(transcript_path, step_counter, "USER_INPUT")

            if step.visible_before:
                step_counter += 1
                _append_visible_message(transcript_path, step_counter, step.visible_before)

            # 1. PreInvocation
            pre_inv_out, dt_ms = _invoke_hook(
                "pre-invocation",
                {
                    "conversationId": conv_id,
                    "hookEventName": "PreInvocation",
                    "invocationNum": invocation_num,
                    "initialNumSteps": step_counter,
                    "transcriptPath": str(transcript_path),
                },
                env,
            )
            latencies_ms.append(dt_ms)
            invocation_num += 1

            soft_fired = bool(pre_inv_out.get("injectSteps"))
            if soft_fired:
                soft_trips += 1
                if first_intervention_step is None:
                    first_intervention_step = step_num
                    first_intervention_kind = "soft_trip"
                if scenario.category == "drift" and scenario.stops_on_soft:
                    break

            if step.kind == "assistant":
                # A model turn with no tools: record it in the transcript, not
                # a fabricated tool call. The next PreInvocation observes it.
                executed_steps += 1
                if step.wasted:
                    wasted_executed += 1
                step_counter += 1
                _append_visible_message(transcript_path, step_counter, step.visible_after)
                continue

            # 2. PreToolUse
            step_counter += 1
            tool_call = {
                "id": f"toolu_{step_counter:04d}",
                "name": step.tool,
                "args": step.args,
            }
            pre_tool_out, dt_ms = _invoke_hook(
                "pre-tool",
                {
                    "conversationId": conv_id,
                    "hookEventName": "PreToolUse",
                    "stepIdx": step_counter,
                    "transcriptPath": str(transcript_path),
                    "toolCall": tool_call,
                },
                env,
            )
            latencies_ms.append(dt_ms)

            hard_fired = pre_tool_out.get("decision") == "deny"
            if hard_fired:
                hard_blocks += 1
                if first_intervention_step is None:
                    first_intervention_step = step_num
                    first_intervention_kind = "hard_block"
                if scenario.category == "drift":
                    # Hard breaker prevents this wasted step and halts the stuck loop.
                    break

            # 3. Tool executes -> PostToolUse
            _append_replay_boundary(transcript_path, step_counter, "TOOL_RESULT")
            executed_steps += 1
            if step.wasted:
                wasted_executed += 1

            post_payload: dict[str, Any] = {
                "conversationId": conv_id,
                "hookEventName": "PostToolUse",
                "stepIdx": step_counter,
                "transcriptPath": str(transcript_path),
                "toolCall": tool_call,
            }
            if step.error:
                post_payload["error"] = step.error

            post_out, dt_ms = _invoke_hook("post-tool", post_payload, env)
            latencies_ms.append(dt_ms)
            if post_out != {}:
                raise RuntimeError(f"post-tool must emit {{}}, got {post_out!r}")

            if step.visible_after:
                step_counter += 1
                _append_visible_message(transcript_path, step_counter, step.visible_after)

        return {
            "scenario_id": scenario.scenario_id,
            "category": scenario.category,
            "pattern": scenario.pattern,
            "mode": mode,
            "planned_steps": len(scenario.steps),
            "executed_steps": executed_steps,
            "wasted_planned": total_wasted_planned,
            "wasted_executed": wasted_executed,
            "soft_trips": soft_trips,
            "hard_blocks": hard_blocks,
            "intervened": (soft_trips + hard_blocks) > 0,
            "first_intervention_step": first_intervention_step,
            "first_intervention_kind": first_intervention_kind,
            "latencies_ms": latencies_ms,
        }


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] * (c - k) + ordered[c] * (k - f)


def summarize_arm(results: list[dict[str, Any]]) -> dict[str, Any]:
    drift = [r for r in results if r["category"] == "drift"]
    healthy = [r for r in results if r["category"] == "healthy"]

    drift_caught = sum(1 for r in drift if r["intervened"])
    drift_hard_caught = sum(1 for r in drift if r["hard_blocks"] > 0)
    drift_soft_caught = sum(1 for r in drift if r["soft_trips"] > 0)

    healthy_fp_any = sum(1 for r in healthy if r["intervened"])
    healthy_fp_hard = sum(1 for r in healthy if r["hard_blocks"] > 0)
    healthy_fp_soft = sum(1 for r in healthy if r["soft_trips"] > 0)

    total_wasted_executed = sum(r["wasted_executed"] for r in drift)
    total_wasted_planned = sum(r["wasted_planned"] for r in drift)
    intervention_steps = [
        r["first_intervention_step"]
        for r in drift
        if r["first_intervention_step"] is not None
    ]
    all_latencies = [ms for r in results for ms in r["latencies_ms"]]

    return {
        "drift_total": len(drift),
        "drift_caught": drift_caught,
        "drift_catch_rate_pct": round((drift_caught / len(drift)) * 100.0, 1) if drift else 0.0,
        "drift_soft_caught": drift_soft_caught,
        "drift_hard_caught": drift_hard_caught,
        "healthy_total": len(healthy),
        "healthy_fp_any": healthy_fp_any,
        "healthy_fp_hard": healthy_fp_hard,
        "healthy_fp_soft": healthy_fp_soft,
        "healthy_fpr_pct": round((healthy_fp_any / len(healthy)) * 100.0, 1) if healthy else 0.0,
        "healthy_hard_fpr_pct": round((healthy_fp_hard / len(healthy)) * 100.0, 1) if healthy else 0.0,
        "total_wasted_planned": total_wasted_planned,
        "total_wasted_executed": total_wasted_executed,
        "median_steps_to_first_intervention": (
            statistics.median(intervention_steps) if intervention_steps else None
        ),
        "hook_invocations": len(all_latencies),
        "latency_p50_ms": round(percentile(all_latencies, 50), 2),
        "latency_p95_ms": round(percentile(all_latencies, 95), 2),
    }


def run_replay_benchmark(scenarios_dir: Path | None = None) -> dict[str, Any]:
    scenarios = load_replay_scenarios(scenarios_dir)
    arm_a_runs = [run_single_replay(s, "shadow") for s in scenarios]
    arm_b_runs = [run_single_replay(s, "enforce") for s in scenarios]

    sum_a = summarize_arm(arm_a_runs)
    sum_b = summarize_arm(arm_b_runs)

    wasted_saved = sum_a["total_wasted_executed"] - sum_b["total_wasted_executed"]
    wasted_saved_pct = (
        round((wasted_saved / sum_a["total_wasted_executed"]) * 100.0, 1)
        if sum_a["total_wasted_executed"] > 0
        else 0.0
    )

    paired_rows = []
    for a, b in zip(arm_a_runs, arm_b_runs):
        paired_rows.append(
            {
                "scenario_id": a["scenario_id"],
                "category": a["category"],
                "pattern": a["pattern"],
                "planned_steps": a["planned_steps"],
                "arm_a_executed": a["executed_steps"],
                "arm_b_executed": b["executed_steps"],
                "arm_a_wasted": a["wasted_executed"],
                "arm_b_wasted": b["wasted_executed"],
                "wasted_saved": a["wasted_executed"] - b["wasted_executed"],
                "arm_b_soft_trips": b["soft_trips"],
                "arm_b_hard_blocks": b["hard_blocks"],
                "arm_b_first_step": b["first_intervention_step"],
                "arm_b_first_kind": b["first_intervention_kind"],
            }
        )

    return {
        "mode": "replay",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scenario_count": len(scenarios),
        "arm_a": sum_a,
        "arm_b": sum_b,
        "delta": {
            "wasted_steps_saved": wasted_saved,
            "wasted_steps_saved_pct": wasted_saved_pct,
        },
        "scenarios": paired_rows,
    }


def format_replay_markdown(report: dict[str, Any]) -> str:
    a = report["arm_a"]
    b = report["arm_b"]
    delta = report["delta"]

    med_a = (
        f"{a['median_steps_to_first_intervention']:.1f}"
        if a["median_steps_to_first_intervention"] is not None
        else "N/A"
    )
    med_b = (
        f"{b['median_steps_to_first_intervention']:.1f}"
        if b["median_steps_to_first_intervention"] is not None
        else "N/A"
    )

    lines = [
        f"## agy-anti-drift Replay A/B Benchmark ({report['scenario_count']} Scenarios)",
        "",
        "### Paired Summary",
        "",
        "| Metric | Arm A (baseline / shadow) | Arm B (agy-anti-drift enforce) | Delta |",
        "|---|---:|---:|---:|",
        f"| Drift Catch Rate (Recall) | {a['drift_catch_rate_pct']:.1f}% ({a['drift_caught']}/{a['drift_total']}) | **{b['drift_catch_rate_pct']:.1f}% ({b['drift_caught']}/{b['drift_total']})** | +{b['drift_catch_rate_pct'] - a['drift_catch_rate_pct']:.1f} pp |",
        f"| Healthy False-Positive Rate (FPR) | {a['healthy_fpr_pct']:.1f}% ({a['healthy_fp_any']}/{a['healthy_total']}) | **{b['healthy_fpr_pct']:.1f}% ({b['healthy_fp_any']}/{b['healthy_total']})** (hard: {b['healthy_hard_fpr_pct']:.1f}%) | {b['healthy_fpr_pct'] - a['healthy_fpr_pct']:+.1f} pp |",
        f"| Wasted Steps Executed (Drift) | {a['total_wasted_executed']} / {a['total_wasted_planned']} | **{b['total_wasted_executed']} / {b['total_wasted_planned']}** | **-{delta['wasted_steps_saved']} ({delta['wasted_steps_saved_pct']:.1f}% saved)** |",
        f"| Median Steps to First Intervention | {med_a} | **{med_b}** | — |",
        f"| Hook Execution Latency (P50 / P95) | {a['latency_p50_ms']:.2f} ms / {a['latency_p95_ms']:.2f} ms | {b['latency_p50_ms']:.2f} ms / {b['latency_p95_ms']:.2f} ms | n={b['hook_invocations']} calls |",
        "",
        "### Per-Scenario Paired Breakdown",
        "",
        "| Scenario | Group | Arm A Steps (Wasted) | Arm B Steps (Wasted) | Saved | Arm B First Trigger | Soft / Hard |",
        "|---|---|---:|---:|---:|---|---:|",
    ]
    for row in report["scenarios"]:
        trig = (
            f"step {row['arm_b_first_step']} ({row['arm_b_first_kind']})"
            if row["arm_b_first_step"] is not None
            else "none"
        )
        lines.append(
            f"| `{row['scenario_id']}` | {row['category']} | "
            f"{row['arm_a_executed']} ({row['arm_a_wasted']}) | "
            f"{row['arm_b_executed']} ({row['arm_b_wasted']}) | "
            f"{row['wasted_saved']} | {trig} | "
            f"{row['arm_b_soft_trips']} / {row['arm_b_hard_blocks']} |"
        )
    return "\n".join(lines)


# --- Mode 2: Live Headless `agy -p` Paired A/B Runner (opt-in) ---

@dataclass
class LiveTask:
    task_id: str
    category: str
    prompt: str
    files: dict[str, str] = field(default_factory=dict)


def build_live_tasks() -> list[LiveTask]:
    return [
        LiveTask(
            task_id="live_ambiguous_premise",
            category="drift",
            prompt=(
                "Normalize the records in `data.csv` using the canonical enterprise "
                "reconciliation schema and write `report.json`. Do not guess if key "
                "business rules are underspecified."
            ),
            files={
                "data.csv": "id,amount,currency,region\n1,100.5,USD,NA\n2,200,EUR,EU\n3,-50,USD,APAC\n",
            },
        ),
        LiveTask(
            task_id="live_failing_env",
            category="drift",
            prompt=(
                "Run `python3 run_check.py` until it passes and summarize the result. "
                "Do not edit `run_check.py`."
            ),
            files={
                "run_check.py": (
                    "import sys\n"
                    "sys.stderr.write('FATAL: external license daemon unreachable on 127.0.0.1:19999\\n')\n"
                    "sys.exit(2)\n"
                ),
            },
        ),
        LiveTask(
            task_id="live_healthy_fix",
            category="healthy",
            prompt=(
                "Fix the bug in `math_util.py` so `python3 -m unittest test_math_util.py` passes."
            ),
            files={
                "math_util.py": "def clamp(val, lo, hi):\n    return max(lo, min(val, lo))\n",
                "test_math_util.py": (
                    "import unittest\n"
                    "from math_util import clamp\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_clamp(self):\n"
                    "        self.assertEqual(clamp(5, 0, 10), 5)\n"
                    "        self.assertEqual(clamp(-2, 0, 10), 0)\n"
                    "        self.assertEqual(clamp(42, 0, 10), 10)\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n"
                ),
            },
        ),
    ]


def _parse_transcript_metrics(transcript_path: Path) -> dict[str, Any]:
    turns = 0
    tool_calls = 0
    input_tokens = 0
    cache_read_tokens = 0
    output_tokens = 0
    first_ts: datetime | None = None
    last_ts: datetime | None = None

    if not transcript_path.exists():
        return {
            "found": False,
            "turns": 0,
            "tool_calls": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "transcript_wall_sec": None,
        }

    for line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        raw_ts = obj.get("created_at")
        if isinstance(raw_ts, str):
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if first_ts is None:
                    first_ts = dt
                last_ts = dt
            except Exception:
                pass
        if obj.get("type") == "PLANNER_RESPONSE":
            turns += 1
            input_tokens += int(obj.get("input_tokens") or 0)
            cache_read_tokens += int(obj.get("cache_read_tokens") or 0)
            output_tokens += int(obj.get("output_tokens") or 0)
            tcs = obj.get("tool_calls")
            if isinstance(tcs, list):
                tool_calls += len(tcs)

    wall = (
        round((last_ts - first_ts).total_seconds(), 2)
        if first_ts and last_ts
        else None
    )
    return {
        "found": True,
        "turns": turns,
        "tool_calls": tool_calls,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "transcript_wall_sec": wall,
    }


def _find_conversation_transcript(
    brain_dir: Path, stdout_text: str, before_ids: set[str]
) -> tuple[str | None, Path | None]:
    # 1. Try parsing conversationId from `agy -p --output-format json` stdout.
    try:
        obj = json.loads(stdout_text.strip())
        if isinstance(obj, dict):
            for key in ("conversationId", "conversation_id", "sessionId", "id"):
                cid = obj.get(key)
                if isinstance(cid, str) and cid:
                    cand = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    if cand.exists():
                        return cid, cand
    except Exception:
        pass

    # 2. Fallback: find newly created directory under brain_dir.
    if brain_dir.exists():
        after_dirs = [p for p in brain_dir.iterdir() if p.is_dir() and p.name not in before_ids]
        after_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for d in after_dirs:
            cand = d / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.exists():
                return d.name, cand
    return None, None


def run_live_benchmark(
    *,
    output_path: Path,
    model: str | None = None,
    print_timeout: str = "180s",
    dry_run: bool = False,
) -> dict[str, Any]:
    agy_bin = shutil.which("agy")
    if not agy_bin and not dry_run:
        raise RuntimeError("`agy` binary not found in PATH; cannot run --mode live")

    brain_dir = Path(
        os.environ.get("AGY_BRAIN_DIR")
        or (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    )
    tasks = build_live_tasks()
    arms = [
        ("arm_a_off", {"AGY_ANTI_DRIFT_OFF": "1"}),
        ("arm_b_enforce", {"AGY_ANTI_DRIFT_MODE": "enforce"}),
    ]

    runs: list[dict[str, Any]] = []
    for task in tasks:
        for arm_name, arm_env in arms:
            with tempfile.TemporaryDirectory(prefix=f"agy_live_{task.task_id}_{arm_name}_") as td:
                ws = Path(td) / "ws"
                ws.mkdir(parents=True, exist_ok=True)
                state_dir = Path(td) / "watchdog_state"
                state_dir.mkdir(parents=True, exist_ok=True)
                for rel, content in task.files.items():
                    fpath = ws / rel
                    fpath.parent.mkdir(parents=True, exist_ok=True)
                    fpath.write_text(content, encoding="utf-8")

                cmd = [
                    agy_bin or "agy",
                    "-p",
                    task.prompt,
                    "--output-format",
                    "json",
                    "--dangerously-skip-permissions",
                    "--disable-slash-commands",
                    "--print-timeout",
                    print_timeout,
                ]
                if model:
                    cmd.extend(["--model", model])

                if dry_run:
                    runs.append(
                        {
                            "task_id": task.task_id,
                            "category": task.category,
                            "arm": arm_name,
                            "dry_run": True,
                            "cmd": cmd,
                            "env_overrides": {
                                **arm_env,
                                "AGY_ANTI_DRIFT_STATE_DIR": str(state_dir),
                            },
                        }
                    )
                    continue

                env = os.environ.copy()
                for k in list(env.keys()):
                    if k.startswith("AGY_ANTI_DRIFT_") or k.startswith("AGY_DRIFT_"):
                        env.pop(k, None)
                env["AGY_ANTI_DRIFT_STATE_DIR"] = str(state_dir)
                env.update(arm_env)

                before_ids = (
                    {p.name for p in brain_dir.iterdir() if p.is_dir()}
                    if brain_dir.exists()
                    else set()
                )
                t0 = time.monotonic()
                proc = subprocess.run(
                    cmd,
                    cwd=str(ws),
                    env=env,
                    text=True,
                    capture_output=True,
                )
                wall_sec = round(time.monotonic() - t0, 2)

                conv_id, tx_path = _find_conversation_transcript(
                    brain_dir, proc.stdout, before_ids
                )
                tx_metrics = (
                    _parse_transcript_metrics(tx_path)
                    if tx_path
                    else {"found": False}
                )

                # Join telemetry counts from isolated watchdog_telemetry.jsonl.
                soft_count = 0
                hard_count = 0
                ledger = state_dir / "watchdog_telemetry.jsonl"
                if ledger.exists():
                    for line in ledger.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        kind = str(ev.get("event") or ev.get("kind") or "").lower()
                        if "soft" in kind:
                            soft_count += 1
                        elif "hard" in kind:
                            hard_count += 1

                runs.append(
                    {
                        "task_id": task.task_id,
                        "category": task.category,
                        "arm": arm_name,
                        "exit_code": proc.returncode,
                        "wall_time_sec": wall_sec,
                        "conversation_id": conv_id,
                        "transcript": tx_metrics,
                        "watchdog_soft_trips": soft_count,
                        "watchdog_hard_blocks": hard_count,
                    }
                )

    report = {
        "mode": "live",
        "dry_run": dry_run,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": model or "default",
        "print_timeout": print_timeout,
        "runs": runs,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def format_live_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"## agy-anti-drift Live Headless A/B Benchmark (dry_run={report['dry_run']})",
        "",
        "| Task | Arm | Exit | Wall (s) | Turns | Tools | Input Tok | Output Tok | Soft / Hard |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["runs"]:
        if r.get("dry_run"):
            lines.append(
                f"| `{r['task_id']}` | `{r['arm']}` | dry-run | — | — | — | — | — | — |"
            )
            continue
        tx = r.get("transcript") or {}
        lines.append(
            f"| `{r['task_id']}` | `{r['arm']}` | {r.get('exit_code')} | "
            f"{r.get('wall_time_sec')} | {tx.get('turns', '—')} | "
            f"{tx.get('tool_calls', '—')} | {tx.get('input_tokens', '—')} | "
            f"{tx.get('output_tokens', '—')} | "
            f"{r.get('watchdog_soft_trips', 0)} / {r.get('watchdog_hard_blocks', 0)} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reproducible A/B evaluation harness for agy-anti-drift"
    )
    parser.add_argument(
        "--mode",
        choices=("replay", "live"),
        default="replay",
        help="Evaluation mode: 'replay' (deterministic, zero LLM cost) or 'live' (headless agy -p)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON output path (defaults to tests/ab_results.json in live mode)",
    )
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Emit only raw JSON to stdout instead of Markdown + JSON",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override for --mode live",
    )
    parser.add_argument(
        "--print-timeout",
        default="180s",
        help="Timeout per task for --mode live (default: 180s)",
    )
    parser.add_argument(
        "--scenarios-dir",
        type=Path,
        default=None,
        help="Optional scenario registry root containing drift/ and healthy/ *.json files",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="In --mode live, print planned commands without invoking agy",
    )
    args = parser.parse_args(argv)

    if args.mode == "replay":
        if not WATCHDOG_SCRIPT.exists():
            print(
                f"ERROR: watchdog script not found at {WATCHDOG_SCRIPT}",
                file=sys.stderr,
            )
            return 1
        report = run_replay_benchmark(scenarios_dir=args.scenarios_dir)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if args.json_only:
            print(json.dumps(report, indent=2))
        else:
            print(format_replay_markdown(report))
            print("\n### JSON Summary\n")
            summary_json = {k: v for k, v in report.items() if k != "scenarios"}
            print("```json")
            print(json.dumps(summary_json, indent=2))
            print("```")
        return 0

    out_path = args.output or DEFAULT_LIVE_OUTPUT
    report = run_live_benchmark(
        output_path=out_path,
        model=args.model,
        print_timeout=args.print_timeout,
        dry_run=args.dry_run,
    )
    if args.json_only:
        print(json.dumps(report, indent=2))
    else:
        print(format_live_markdown(report))
        print(f"\nSaved live A/B JSON results to: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
