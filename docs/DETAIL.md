# dsh-strata-watchdog — detail

## Boundary

The watchdog owns the STRATA engine process, the proxy port (11500), the internal engine port (11501) and the idle-unload policy. This plugin reads the watchdog's state files and writes its intent file. It never kills or launches anything, which is why `stop` is a request rather than a taskkill.

## State files

- `runtime/heartbeat.json` — keys used: `watchdog_pid`, `watchdog_alive`, `heartbeat_at`, `running`, `healthy`, `server_pid`, `model_id`, `model_key`, `internal_port`, `proxy_port`, `base_url`, `uptime_sec`, `idle_sec`, `idle_remaining_sec`, `idle_timeout_sec`, `auto_unload_on_idle`, `log_path`. Note the absence of `verdict` / `health_state` / `self_heal_restarts` and the presence of both `model_id` and `model_key`.
- `runtime/request.json` — intent channel: `{model_id, last_use, model_key, action}`. `action: "start"` plus `model_key` asks the loop to launch; anything else asks for unload.
- `logs/compaction.jsonl` — one JSON object per compaction. STRATA compacts rarely here: the file holds only a handful of records.

Reads tolerate a UTF-8 BOM. Writes go to a `.tmp` sibling and are renamed.

## Liveness and readiness

Alive means `watchdog_alive` true and a heartbeat under 20 s old; a stale flag is reported as offline. Readiness is a separate question answered by `GET /v1/models` → some entry with `status.resident === true`. `/health` is useless for this (STRATA answers 200 with the engine stopped), and `status.value` is worse than useless: the proxy's `merged_models()` synthesises `{value: "loaded"}` for every configured id so DSH's pre-switch model probe does not bounce, so `status.value` is `"loaded"` even when nothing is resident. `resident` is the only honest bit at the proxy; on the internal engine port the engine's own payload is truthful, but the proxy rewrites it.

## Model selection

`start` resolves the target from `models.default` when no `model` argument is given, and rejects keys absent from the catalogue with the list of valid keys. The catalogue skips non-object entries so scalar keys (`default`, `*_note`) do not appear as models.

## Start and stop windows

`start` waits up to 90 s, capped by `lifecycle.startup_timeout_sec` from the config. Cold start is 58–62 s for Qwen4-35B-A3B-Q6_K, so a shorter window would report failure on a healthy load. `stop` waits 40 s because unloading releases roughly 40 GB of VRAM; when the window expires the tool reports `running: true` and points at the heartbeat instead of claiming success.

## Compaction policy

`proxy.auto_compact` is written back verbatim, preserving every key the plugin does not own (`reserve_for_reply`, `keep_recent_messages`, `block_min_tokens`, `summary_max_tokens`, `summary_timeout_sec`, `max_rounds`, `summary_gate_enabled`, `block_distill_enabled`, `block_summary_cap_ratio`, `cache_summaries`, `summary_input_max_tokens`, `huge_message`) — the watchdog treats the file as a whole-config replace, so dropping keys would reset them to defaults. `trigger_ratio` is bounded to 0.1–0.99 to catch typos only; the shipped 0.90 is the measured-good value and the README explains why lowering it backfired.

## Session compaction

`strata_compact_session` calls `ctx.compaction.compactNow(agent, signal)`. It injects the abstract `compaction` service, so it works with any engine. `ManualCompactionError` codes map to distinct messages (`busy`, `cancelled`, `changed`, `summary`, `commit`, `persistence`), and a `null` result is reported as "nothing compactable" rather than as success.

## Known limits

- No queue: concurrent `start` calls both write intent.
- The catalogue is truncated to 12 entries in status output; full listings come from the config file.
- `probe_ready` costs one HTTP round trip and reports `reachable: false` when the proxy itself is down, which is distinct from "reachable but not loaded".
