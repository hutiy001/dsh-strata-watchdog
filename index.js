/**
 * dsh-strata-watchdog — STRATA 本地模型守夜人监管插件（宿主侧）。
 *
 * 它自己不托管任何进程：真正的进程由常驻守夜人 watchdog_service.py 负责。
 * 与 llama 版的关键差别（实测，别照抄 llama 的逻辑）：
 *  - STRATA 的守夜循环**会**自己落实 request.json 里的 action=start 去 launch，
 *    所以这里不需要再敲一次推理请求；
 *  - 心跳里没有 verdict / health_state / self_heal_restarts，多了 model_id；
 *  - 就绪判据是 /v1/models 里 status.resident === true：status.value 被代理恒报 'loaded'
 *    （为了 DSH 切模型探活不弹回），/health 在引擎没起时也回 200，两个都不能判生死；
 *  - 冷启动要 58–62 秒，start 的等待窗口不能按 llama 那样短。
 */

import { readFile, writeFile, rename, mkdir } from 'node:fs/promises'
import { join, dirname } from 'node:path'

export const name = 'dsh-strata-watchdog'
export const inject = ['tools', 'commands', 'compaction']

// 没有机器相关的默认路径：安装目录必须在插件配置里显式给出 skillDir。
// 插件不能猜路径——猜错就会读空状态，假装守夜人不存在。
const DEFAULT_SKILL_DIR = ''
const LOG_TAIL_MAX = 40
const COMPACTION_SAMPLE_MAX = 10
const STOP_WAIT_SEC = 40
const START_WAIT_SEC = 90

function resolvePaths(skillDir) {
  return {
    skillDir,
    config: join(skillDir, 'config.json'),
    request: join(skillDir, 'runtime', 'request.json'),
    heartbeat: join(skillDir, 'runtime', 'heartbeat.json'),
    serviceLog: join(skillDir, 'logs', 'service.log'),
    compactionLog: join(skillDir, 'logs', 'compaction.jsonl'),
  }
}

async function readJson(path, fallback = null) {
  try {
    const raw = await readFile(path, 'utf8')
    const text = raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw
    const value = JSON.parse(text)
    return value && typeof value === 'object' ? value : fallback
  } catch {
    return fallback
  }
}

async function writeJsonAtomic(path, data) {
  await mkdir(dirname(path), { recursive: true })
  const tmp = `${path}.tmp`
  await writeFile(tmp, JSON.stringify(data, null, 2), 'utf8')
  await rename(tmp, path)
}

async function tailLines(path, count) {
  try {
    const raw = await readFile(path, 'utf8')
    const lines = raw.split(/\r?\n/).filter((line) => line.trim().length > 0)
    return lines.slice(-count)
  } catch {
    return []
  }
}

async function compactionRecords(path, limit) {
  try {
    const raw = await readFile(path, 'utf8')
    const out = []
    for (const line of raw.split(/\r?\n/)) {
      const text = line.trim()
      if (text.length === 0) continue
      try {
        out.push(JSON.parse(text))
      } catch {
        /* 单行损坏跳过 */
      }
    }
    return out.slice(-limit)
  } catch {
    return []
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function heartbeatAge(hb) {
  if (!hb || typeof hb.heartbeat_at !== 'number') return null
  return Math.round((Date.now() / 1000 - hb.heartbeat_at) * 10) / 10
}

function modelCatalogue(cfg) {
  const models = (cfg && cfg.models) || {}
  const entries = []
  for (const [key, value] of Object.entries(models)) {
    if (!value || typeof value !== 'object') continue
    entries.push({
      key,
      display: typeof value.name === 'string' ? value.name : null,
      ctx: typeof value.ctx_size === 'number' ? value.ctx_size : typeof value.ctx === 'number' ? value.ctx : null,
    })
  }
  return { default: models.default ?? null, entries: entries.slice(0, 12) }
}

function compactPolicy(cfg) {
  const ac = (cfg && cfg.proxy && cfg.proxy.auto_compact) || {}
  return {
    enabled: ac.enabled ?? null,
    trigger_ratio: ac.trigger_ratio ?? null,
    reserve_for_reply: ac.reserve_for_reply ?? null,
    keep_recent_messages: ac.keep_recent_messages ?? null,
    block_min_tokens: ac.block_min_tokens ?? null,
    summary_max_tokens: ac.summary_max_tokens ?? null,
    summary_timeout_sec: ac.summary_timeout_sec ?? null,
    max_rounds: ac.max_rounds ?? null,
    huge_message: ac.huge_message ?? null,
  }
}

function summarizeCompaction(record) {
  if (!record || typeof record !== 'object') return null
  return {
    ts: record.ts ?? null,
    model: record.model ?? null,
    approx_tokens: record.approx_tokens ?? null,
    trigger_tokens: record.trigger_tokens ?? null,
    after_tokens: record.after_tokens ?? null,
    dropped: record.dropped ?? null,
    rounds: record.rounds ?? null,
    method: record.method ?? null,
    elapsed_sec: record.elapsed_sec ?? null,
    partial: record.partial ?? null,
  }
}

async function collectStatus(paths) {
  const [cfg, hb, req, compactions] = await Promise.all([
    readJson(paths.config),
    readJson(paths.heartbeat, {}),
    readJson(paths.request, {}),
    compactionRecords(paths.compactionLog, COMPACTION_SAMPLE_MAX),
  ])

  const age = heartbeatAge(hb)
  const alive = Boolean(hb.watchdog_alive) && age !== null && age < 20
  const desired = req.action === 'start' ? req.model_key ?? null : null
  const running = Boolean(hb.running)

  return {
    skill_dir: paths.skillDir,
    watchdog: {
      alive,
      pid: hb.watchdog_pid ?? null,
      heartbeat_age_sec: age,
      idle_timeout_sec: hb.idle_timeout_sec ?? null,
      auto_unload_on_idle: hb.auto_unload_on_idle ?? null,
    },
    server: {
      running,
      healthy: Boolean(hb.healthy),
      server_pid: hb.server_pid ?? null,
      model_key: hb.model_key ?? null,
      model_id: hb.model_id ?? null,
      uptime_sec: hb.uptime_sec ?? null,
      idle_remaining_sec: hb.idle_remaining_sec ?? null,
      log_path: hb.log_path ?? null,
    },
    intent: {
      action: req.action ?? null,
      model_key: req.model_key ?? null,
      desired_model: desired,
      model_mismatch: Boolean(running && desired && hb.model_key !== desired),
    },
    ports: {
      proxy: hb.proxy_port ?? null,
      internal: hb.internal_port ?? null,
      base_url: hb.base_url ?? null,
    },
    catalogue: modelCatalogue(cfg),
    compaction: {
      policy: compactPolicy(cfg),
      recent: compactions.map(summarizeCompaction).filter(Boolean).reverse(),
    },
    message: !alive
      ? '守夜人未运行 —— 运行一次 ensure_watchdog.py 把它常驻起来'
      : running
        ? desired && hb.model_key !== desired
          ? `意图是 ${desired}，实际跑的是 ${hb.model_key} —— 切换没生效`
          : `模型 ${hb.model_key ?? hb.model_id} 在线`
        : '守夜人在线，STRATA 当前未加载（写 start 会让守夜循环自己去拉）',
  }
}

/**
 * 就绪判据：/v1/models 里某条 status.resident === true。
 *
 * 三个候选信号里两个会骗人：
 *  - /health 在引擎没起来时也回 200（body 里写 error: local model not loaded）；
 *  - /v1/models 的 status.value 被代理恒报 "loaded" —— merged_models() 故意把配置里的
 *    id 全列出来并标 loaded，因为 DSH 切会话模型前会先探活，发现目标 id 不在列表就直接弹回。
 * 所以只剩 status.resident：源码里 `bool(names & active_names)`，active 是当前真正驻留的那个。
 * 判错方向的代价是把没加载的引擎当成在线，后续请求全部 900s 超时。
 */
async function probeReady(baseUrl, timeoutMs = 2500) {
  const url = `${String(baseUrl || 'http://127.0.0.1:11500/v1').replace(/\/+$/, '')}/models`
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(timeoutMs) })
    if (!response.ok) return { reachable: false, ready: false, detail: `HTTP ${response.status}` }
    const body = await response.json()
    const entries = Array.isArray(body?.data) ? body.data.filter((item) => item && typeof item === 'object') : []
    const resident = entries.find((item) => item.status?.resident === true)
    return {
      reachable: true,
      ready: Boolean(resident),
      resident_model: resident?.id ?? null,
      listed_count: entries.length,
      detail: resident ? 'resident' : 'listed but not resident',
    }
  } catch (error) {
    return { reachable: false, ready: false, detail: error instanceof Error ? error.message : String(error) }
  }
}

async function waitFor(paths, predicate, timeoutSec) {
  const deadline = Date.now() + timeoutSec * 1000
  while (Date.now() < deadline) {
    await sleep(1500)
    const hb = (await readJson(paths.heartbeat, {})) || {}
    if (predicate(hb)) return hb
  }
  return (await readJson(paths.heartbeat, {})) || {}
}

function parseLines(value, fallback) {
  const n = Number(value)
  if (!Number.isFinite(n)) return fallback
  return Math.min(LOG_TAIL_MAX, Math.max(1, Math.trunc(n)))
}

export function apply(ctx, config = {}) {
  const skillDir = typeof config.skillDir === 'string' && config.skillDir.length > 0
    ? config.skillDir
    : DEFAULT_SKILL_DIR
  if (!skillDir) {
    throw new Error('dsh-strata-watchdog: plugin config must specify skillDir (the STRATA watchdog install directory); refusing to guess a machine-specific path')
  }
  const paths = resolvePaths(skillDir)

  const statusTool = {
    name: 'strata_watchdog_status',
    description:
      '读取 STRATA 本地模型守夜人的实时状态：守夜进程心跳、strata.exe 是否在跑、'
      + '实际加载的模型与意图是否一致、空闲卸载倒计时、可用模型清单、上下文压缩策略与最近压缩记录。'
      + '只读。与 llama 版不同：心跳里没有 verdict/health_state，模型标识是 model_id/model_key 两个字段。'
      + '返回紧凑 JSON；压缩记录最多 10 条、模型清单最多 12 条。',
    parameters: {
      include_log: {
        type: 'boolean',
        description: '为 true 时附带 logs/service.log 的最后若干行，用于排查最近一次失败原因。',
      },
      log_lines: {
        type: 'integer',
        description: 'include_log 为 true 时返回的日志行数，1–40，默认 15。',
      },
      probe_ready: {
        type: 'boolean',
        description: '为 true 时额外请求 /v1/models 确认此刻真实就绪。判据是 status.resident===true：'
          + 'status.value 被代理恒报 loaded（为了让 DSH 切模型探活不弹回），拿它判就绪会误报。',
      },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : String(value ?? '') }],
    },
    async execute(args = {}) {
      const status = await collectStatus(paths)
      if (args.include_log === true) {
        status.service_log_tail = await tailLines(paths.serviceLog, parseLines(args.log_lines, 15))
      }
      if (args.probe_ready === true) {
        status.readiness = await probeReady(status.ports.base_url)
      }
      return JSON.stringify(status, null, 2)
    },
  }

  const controlTool = {
    name: 'strata_watchdog_control',
    description:
      '控制 STRATA 本地模型守夜人。action 取值：\n'
      + '- start：写 runtime/request.json 的 action=start，STRATA 的守夜循环会自己调用 launch 拉起引擎'
      + '（冷启动通常 58–62 秒，本工具最多等 90 秒后就返回「仍在加载」，不会无限阻塞）。\n'
      + '- stop：请求卸载引擎并归还显存（STRATA 要放掉约 40 GB，最多等 40 秒）。\n'
      + '- ping：把空闲卸载倒计时归零。\n'
      + '所有动作只写 request.json，不杀进程、不改配置。',
    parameters: {
      action: {
        type: 'string',
        required: true,
        enum: ['start', 'stop', 'ping'],
        description: '要执行的动作。',
      },
      model: {
        type: 'string',
        description: 'start 时指定 config.json 里 models 的 key；省略则用 models.default。',
      },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : String(value ?? '') }],
    },
    async execute(args = {}) {
      const action = args.action
      if (action !== 'start' && action !== 'stop' && action !== 'ping') {
        throw new Error(`unknown action ${JSON.stringify(action)}; expected one of start, stop, ping`)
      }
      const cfg = (await readJson(paths.config)) || {}
      const req = (await readJson(paths.request, {})) || {}
      const hb = (await readJson(paths.heartbeat, {})) || {}

      if (action === 'start') {
        const catalogue = modelCatalogue(cfg)
        const wanted = typeof args.model === 'string' && args.model.trim().length > 0
          ? args.model.trim()
          : catalogue.default
        if (!wanted) throw new Error('config.json 未设置 models.default，也没有传 model')
        if (!catalogue.entries.some((entry) => entry.key === wanted)) {
          throw new Error(
            `未知模型 ${JSON.stringify(wanted)}；可选 key：${catalogue.entries.map((e) => e.key).join(', ') || '(无)'}`,
          )
        }
        await writeJsonAtomic(paths.request, {
          ...req,
          action: 'start',
          model_key: wanted,
          last_use: Date.now() / 1000,
        })
        const after = await waitFor(
          paths,
          (beat) => Boolean(beat.running) && beat.model_key === wanted,
          Math.min(START_WAIT_SEC, Number(cfg.lifecycle?.startup_timeout_sec ?? 420)),
        )
        const ready = after.running ? await probeReady(after.base_url ?? hb.base_url) : null
        return JSON.stringify({
          action,
          requested_model: wanted,
          running: Boolean(after.running),
          model_key: after.model_key ?? null,
          readiness: ready,
          note: after.running
            ? ready?.ready
              ? '模型已就绪'
              : '进程已起但模型尚未驻留（status.resident 仍为 false），仍在加载，冷启动约 60 秒'
            : '守夜循环尚未拉起引擎；检查 internal 端口是否被占用、或 strata.exe 是否还在退出',
        }, null, 2)
      }

      if (action === 'stop') {
        await writeJsonAtomic(paths.request, { ...req, action: 'stopped', last_use: 0, model_key: null })
        if (!hb.running) {
          return JSON.stringify({ action, already_unloaded: true, running: false }, null, 2)
        }
        const after = await waitFor(paths, (beat) => !beat.running, STOP_WAIT_SEC)
        return JSON.stringify({
          action,
          running: Boolean(after.running),
          unloaded: !after.running,
          note: after.running
            ? `等了 ${STOP_WAIT_SEC}s 仍在卸载（STRATA 释放约 40 GB 显存需要时间），检查 runtime/heartbeat.json`
            : '引擎已卸载，显存已归还',
        }, null, 2)
      }

      if (!hb.running) {
        throw new Error('STRATA 当前未加载，先执行 start 再 ping')
      }
      await writeJsonAtomic(paths.request, { ...req, last_use: Date.now() / 1000 })
      return JSON.stringify({
        action,
        running: true,
        idle_timeout_sec: hb.idle_timeout_sec ?? null,
        note: '空闲倒计时已归零',
      }, null, 2)
    },
  }

  const compactTool = {
    name: 'strata_watchdog_compaction',
    description:
      '查看与调整 STRATA 守夜人的上下文压缩（proxy.auto_compact）。\n'
      + '- stats：返回压缩策略与最近压缩记录。\n'
      + '- set：修改 enabled 与/或 trigger_ratio；写入后守夜人下一轮（≤3s）热重载生效，无需重启进程。\n'
      + '实测警告：曾把 trigger_ratio 从 0.90 降到 0.25 试图减少 prefill，结果压缩本身耗 540.5s、'
      + '两次摘要 180s 超时退化成硬截断，主请求最终 900s 失败。本机 prefill 只有 38–88 tok/s，'
      + '「降触发线=省时间」已被证伪，默认 0.90 是有实测依据的选择。',
    parameters: {
      action: {
        type: 'string',
        required: true,
        enum: ['stats', 'set'],
        description: 'stats 只读；set 会改写 config.json 的 proxy.auto_compact。',
      },
      enabled: {
        type: 'boolean',
        description: 'set 时是否启用自动压缩。',
      },
      trigger_ratio: {
        type: 'number',
        description: 'set 时设置触发比例，允许 0.1–0.99。',
      },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : String(value ?? '') }],
    },
    async execute(args = {}) {
      const action = args.action
      if (action !== 'stats' && action !== 'set') {
        throw new Error(`unknown action ${JSON.stringify(action)}; expected stats or set`)
      }
      const cfg = (await readJson(paths.config)) || {}
      if (action === 'set') {
        if (args.enabled === undefined && args.trigger_ratio === undefined) {
          throw new Error('set 至少要传 enabled 或 trigger_ratio 之一')
        }
        if (args.trigger_ratio !== undefined) {
          const ratio = Number(args.trigger_ratio)
          if (!Number.isFinite(ratio) || ratio < 0.1 || ratio > 0.99) {
            throw new Error(`trigger_ratio 必须在 0.1–0.99 之间，收到 ${JSON.stringify(args.trigger_ratio)}`)
          }
        }
        const before = compactPolicy(cfg)
        const proxy = cfg.proxy ?? {}
        const autoCompact = proxy.auto_compact ?? {}
        if (args.enabled !== undefined) autoCompact.enabled = Boolean(args.enabled)
        if (args.trigger_ratio !== undefined) autoCompact.trigger_ratio = Number(args.trigger_ratio)
        cfg.proxy = { ...proxy, auto_compact: autoCompact }
        await writeJsonAtomic(paths.config, cfg)
        return JSON.stringify({
          action,
          before,
          after: compactPolicy(cfg),
          note: '已写入 config.json，守夜人下一轮（≤ service_loop_sec）热重载生效',
        }, null, 2)
      }

      const records = await compactionRecords(paths.compactionLog, COMPACTION_SAMPLE_MAX)
      return JSON.stringify({
        action,
        policy: compactPolicy(cfg),
        samples: records.map(summarizeCompaction).filter(Boolean).reverse(),
        note: records.length === 0
          ? '还没有压缩记录：STRATA 上压缩几乎不触发（历史记录只有个位数）'
          : 'partial=true 表示改写摘要超时后退化成了硬截断，那一次的可读性会明显变差',
      }, null, 2)
    },
  }

  const sessionCompactTool = {
    name: 'strata_compact_session',
    description:
      '立即压缩当前会话的早期历史（调用宿主压缩引擎把旧消息折叠成摘要以腾出上下文窗口）。'
      + '与 strata_watchdog_compaction 不同：后者管守夜人代理层对单次请求的压缩策略，'
      + '本工具管这个 DSH 会话本身。压缩不可逆，被折叠消息的原文会丢失。'
      + '返回折叠条数、释放 token 数与摘要事件序号；没有可压缩历史时明确报告。',
    parameters: {},
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : String(value ?? '') }],
    },
    async execute(_args, exec) {
      const agent = exec?.agent
      if (!agent) throw new Error('strata_compact_session 需要一个所属会话，当前调用没有 agent')
      if (!ctx.compaction) throw new Error('宿主未提供 compaction 服务，无法压缩会话')
      let result
      try {
        result = await ctx.compaction.compactNow(agent, exec.signal)
      } catch (error) {
        const code = error && typeof error === 'object' ? error.code : undefined
        if (code === 'busy') throw new Error('压缩未能开始：会话正忙（另一个压缩或维护任务在跑），稍后重试')
        if (code === 'cancelled') throw new Error('压缩已取消')
        if (code === 'changed') throw new Error('压缩中止：期间会话历史发生了变化，重试一次')
        if (code === 'summary') throw new Error(`摘要阶段失败：${error instanceof Error ? error.message : String(error)}`)
        if (code === 'commit') throw new Error(`写入摘要失败：${error instanceof Error ? error.message : String(error)}`)
        if (code === 'persistence') throw new Error(`持久化失败：${error instanceof Error ? error.message : String(error)}`)
        throw error
      }
      if (result === null || result === undefined) {
        return '没有可压缩的历史（会话还太短，或已无可折叠区间）'
      }
      const folded = Array.isArray(result.shadowedSeqs) ? result.shadowedSeqs.length : 0
      const released = typeof result.shadowedTokenCount === 'number' ? result.shadowedTokenCount : null
      return JSON.stringify({
        folded_messages: folded,
        released_tokens: released,
        summary_seq: result.summarySeq ?? null,
        note: folded === 0 ? '本次没有折叠任何消息' : `已把 ${folded} 条历史折叠成一条摘要`,
      }, null, 2)
    },
  }

  ctx.effect(() => ctx.tools.register(statusTool), 'strata-watchdog: status tool')
  ctx.effect(() => ctx.tools.register(controlTool), 'strata-watchdog: control tool')
  ctx.effect(() => ctx.tools.register(compactTool), 'strata-watchdog: compaction policy tool')
  ctx.effect(() => ctx.tools.register(sessionCompactTool), 'strata-watchdog: session compaction tool')

  ctx.effect(
    () => ctx.commands.register({
      name: 'strata',
      description: '查看 STRATA 守夜人与本地模型状态（一行摘要）',
      handler: async () => {
        try {
          const status = await collectStatus(paths)
          const parts = [
            status.watchdog.alive ? `守夜人在线(pid ${status.watchdog.pid})` : '守夜人离线',
            status.server.running
              ? `模型 ${status.server.model_key ?? status.server.model_id} 在线${status.server.healthy ? '' : '（未就绪）'}`
              : 'STRATA 未加载',
          ]
          if (status.server.running && typeof status.server.idle_remaining_sec === 'number') {
            parts.push(`空闲还剩 ${Math.round(status.server.idle_remaining_sec)}s`)
          }
          if (status.intent.model_mismatch) {
            parts.push(`意图 ${status.intent.desired_model} 未生效`)
          }
          const recent = status.compaction.recent[0]
          if (recent && typeof recent.approx_tokens === 'number' && typeof recent.after_tokens === 'number') {
            parts.push(`最近压缩 ${recent.approx_tokens}→${recent.after_tokens} tokens`)
          }
          return { kind: 'success', text: parts.join(' · ') }
        } catch (error) {
          return { kind: 'error', text: `读取 STRATA 守夜人状态失败：${error instanceof Error ? error.message : String(error)}` }
        }
      },
    }),
    'strata-watchdog: /strata command',
  )
}
