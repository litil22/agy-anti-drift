# Open Replay Scenario Registry (Zero-Conflict 1-File PRs)

`tests/ab_benchmark.py --mode replay` auto-discovers every `*.json` file in `tests/scenarios/drift/` and `tests/scenarios/healthy/` (sorted deterministically by filename).

Any human or autonomous coding agent can submit a **Red-Team drift trajectory** (`tests/scenarios/drift/<name>.json`) or a **Hard-Negative healthy trajectory** (`tests/scenarios/healthy/<name>.json`) as a single new JSON file with **zero merge conflicts** against other open PRs.

## 20-line JSON schema

```json
{
  "schema_version": "1",
  "scenario_id": "drift_my_new_loop",
  "category": "drift",
  "pattern": "Short pattern label",
  "description": "One-sentence description of the anonymized trajectory",
  "stops_on_soft": false,
  "steps": [
    {
      "tool": "run_command",
      "args": { "CommandLine": "pytest tests/test_app.py" },
      "error": "ModuleNotFoundError: No module named 'example_dep'",
      "dt_sec": 10.0,
      "wasted": false
    },
    {
      "tool": "run_command",
      "args": { "CommandLine": "pytest tests/test_app.py" },
      "error": "ModuleNotFoundError: No module named 'example_dep'",
      "dt_sec": 10.0,
      "wasted": true
    }
  ]
}
```

## Field reference

| Field | Required | Type | Notes |
| --- | --- | --- | --- |
| `schema_version` | No (default `"1"`) | `string` | Must be `"1"` |
| `scenario_id` | Yes | `string` | Unique across all files; match filename stem (e.g. `healthy_cargo_build.json`) |
| `category` | Yes | `"drift"` or `"healthy"` | Must match parent directory (`drift/` or `healthy/`) |
| `pattern` | Yes | `string` | Short human-readable category label shown in benchmark tables |
| `description` | Yes | `string` | Concise description of the scenario |
| `stops_on_soft` | No (default `false`) | `boolean` | Set `true` for drift trajectories expected to stop on a soft `PreInvocation` nudge; `false` to require a hard `PreToolUse` breaker |
| `steps` | Yes | `array` (non-empty) | Ordered tool calls or tool-less assistant turns replayed against `scripts/watchdog.py` |
| `steps[].kind` | No (default `"tool"`) | `"tool"` or `"assistant"` | Tool-less assistant steps invoke only PreInvocation and append one visible assistant response |
| `steps[].tool` | For tool steps | `string` | Tool name (`run_command`, `edit_file`, `write_file`, `read_file`, `send_message`, `manage_task`, etc.) |
| `steps[].args` | No (default `{}`) | `object` | Synthetic tool arguments (zero PII, zero local paths, zero secrets) |
| `steps[].error` | No (default `null`) | `string \| null` | Tool error text passed to `PostToolUse` |
| `steps[].dt_sec` | No (default `5.0`) | `number >= 0` | Simulated elapsed seconds before this step |
| `steps[].visible_before` | No (default `null`) | `string \| null` | Optional visible assistant text written before `PreInvocation` |
| `steps[].visible_after` | No (default `null`) | `string \| null` | Optional visible assistant text written after `PostToolUse`; **required** for assistant steps |
| `steps[].wasted` | No (default `false`) | `boolean` | Marks drift steps counted toward `wasted_steps_saved_pct` |
| `steps[].new_turn` | No (default `false`) | `boolean` | Records a synthetic user-input boundary and resets `invocationNum` to `0` |

Assistant steps omit `tool`, `args`, `error` and `visible_before`. For example,
`{"kind":"assistant","visible_after":"Answer without a tool call","new_turn":true}`.
This keeps model-only and Q&A trajectories distinct from tool executions.

## Local verification

```bash
python3 scripts/contribute.py check-pii tests/scenarios/drift/<your_file>.json
python3 -m unittest discover -s tests -v && python3 tests/ab_benchmark.py --mode replay
```
