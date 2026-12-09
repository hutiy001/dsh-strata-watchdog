# dsh-strata-watchdog

Supervise the STRATA local-model watchdog from inside DeepSeek Harness. This plugin never owns a process: the long-lived `watchdog_service.py` keeps doing that. It differs from the llama counterpart in ways that matter, and those differences are the whole reason it is a separate plugin.

## Tools

| Tool | What it does |
| --- | --- |
| `strata_watchdog_status` | Reads `runtime/heartbeat.json`, `runtime/request.json` and recent `logs/compaction.jsonl`: watchdog liveness, whether the STRATA engine runs, actual vs intended model, idle-unload countdown, model catalogue, compaction policy, last compaction records. Optional `probe_ready` confirms real readiness through `/v1/models`. |
| `strata_watchdog_control` | `start` / `stop` / `ping`. `start` only writes intent — STRATA's watchdog loop launches the engine itself. Waits up to 90 s (cold start runs 58–62 s) and then reports "still loading" rather than blocking forever. |
| `strata_watchdog_compaction` | `stats` reads `proxy.auto_compact`; `set` changes `enabled` / `trigger_ratio`. |
| `strata_compact_session` | Folds this conversation's older history through the host compaction engine. |

Command `/strata` prints a one-line summary.

## What differs from the llama plugin

- **Intent is enough.** STRATA's watchdog loop has both branches: `action != "start"` unloads, `action == "start"` runs `reap_orphans()` → port check → `wait_engines_gone(90)` → `launch()`. No knock on the proxy is needed, so this plugin does not send one.
- **The heartbeat is a different shape.** No `verdict`, `health_state` or `self_heal_restarts`; `model_id` alongside `model_key`. Code copied from the llama plugin would silently report `undefined`.
- **Readiness is not `/health` and not `status.value`.** STRATA's `/health` returns 200 with the engine stopped. And the proxy's `/v1/models` reports `status.value: "loaded"` for *every* configured id on purpose — `merged_models()` synthesises those entries so DSH's pre-switch model probe does not bounce. The only honest bit at the proxy is `status.resident`, which is `bool(names & active_names)`. Checking `status.value` there reports an unloaded engine as online and every later request ends in a timeout.
- **Stopping is slower.** Unloading frees roughly 40 GB of VRAM, so the stop window is 40 s rather than 30 s.
- **No `use` subcommand.** `strata_lifecycle.py` only has `stop`, `status`, `ping`.

## Why the compaction trigger ratio stays at 0.90

Measured: at 0.25, a 90 380-token request compacted down to 16 052 but the compaction took 540.5 s (two 180 s summarisation timeouts degrading to hard truncation) and the main request died at 900 s. Prefill here is 38–88 tok/s, so "lower the trigger to save prefill" is backwards. `set` allows the change; the default is defended by evidence.

## Install

From GitHub:

```
git clone https://github.com/hutiy001/dsh-strata-watchdog.git
```

Then `plugin_manager` → `install_bundle` with the absolute path of the cloned directory, or Plugins → Add plugin. The patch inserts one row. **You must set `skillDir` to your own STRATA watchdog install directory** — the plugin refuses to guess machine-specific paths.

**The bundle now includes the complete, portable watchdog runtime** in `watchdog/`: Python scripts, shared guardrail modules, a config template, a one-shot installer, and self-tests. No more downloading a plugin only to find there is no watchdog to drive.

Install the watchdog first (Windows PowerShell):

```
cd watchdog
.\install-watchdog.ps1 -SkillDir "C:\Users\<you>\.workbuddy\skills\strata-local-autopilot" `
  -ServerPy "F:\StrataData\components\control\<version>\serve\server.py" `
  -StrataHome "F:\StrataData" `
  -ModelConfig "F:\StrataData\home\strata-<your-model>.json" `
  -TokenizerDir "F:\AI\models\<your-model>\pack\tokenizer"
```

Then set the plugin's `skillDir` to the same `-SkillDir` you passed above. See `watchdog/README.md` for all parameters, DSH model-list setup, and verification steps.

Verify offline before installing: `node selftest.mjs` (plugin, 21 checks) and `.\watchdog\selftest-portable.ps1` (watchdog bundle, no model load, no DSH needed).

## Requirements

Windows + Python 3 (standard library only) + a local STRATA installation. The watchdog must be installed and registered as the `StrataLocalWatchdog` scheduled task by `install-watchdog.ps1`; all paths come from your install parameters, not from this repository.
