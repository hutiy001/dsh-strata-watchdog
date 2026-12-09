/**
 * dsh-strata-watchdog 离线自检。
 *
 * 不需要启动 DSH：用 mock ctx 提供 tools / commands / compaction 三个服务，
 * 加载真实插件模块，校验注册结果、用真实守夜人文件跑只读工具、并逐个验证拒绝路径。
 *
 * 含一条红线：代理的 /v1/models 对每个 id 都报 status.value="loaded"（merged_models 故意合成，
 * 否则 DSH 切模型前的探活会弹回），据它判就绪会把没加载的引擎报成在线。用户贴的实测 payload
 * 里 resident:false 而 value:"loaded" —— 这里用假 payload 钉住这个区别。
 *
 * 有意不触发 start / stop / set —— 那会真的改守夜人状态，自检不该有副作用。
 * 用法：node selftest.mjs
 */

import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const root = import.meta.dirname
const results = []
function record(name, ok, detail) {
  results.push({ name, ok, detail })
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ` — ${detail}` : ''}`)
}

function mockContext() {
  const tools = new Map()
  const commands = new Map()
  const effects = []
  return {
    tools,
    commands,
    effects,
    ctx: {
      tools: {
        register(definition) {
          if (tools.has(definition.name)) throw new Error(`tool ${definition.name} already registered`)
          tools.set(definition.name, definition)
          return () => tools.delete(definition.name)
        },
        get: (n) => tools.get(n),
      },
      commands: {
        register(definition) {
          if (commands.has(definition.name)) throw new Error(`command ${definition.name} already registered`)
          commands.set(definition.name, definition)
          return () => commands.delete(definition.name)
        },
      },
      compaction: {
        async compactNow() {
          return { shadowedSeqs: [1, 2, 3], shadowedTokenCount: 4242, summarySeq: 99 }
        },
      },
      effect(fn, label) {
        const dispose = fn()
        effects.push({ label, dispose })
        return dispose
      },
    },
  }
}

async function expectRejects(fn, pattern, label) {
  try {
    await fn()
  } catch (error) {
    const text = error instanceof Error ? error.message : String(error)
    assert.match(text, pattern, `${label} 的错误信息不含预期内容：${text}`)
    return text
  }
  throw new Error(`${label} 本应抛错但成功了`)
}

const mod = await import(pathToFileURL(resolve(root, 'index.js')).href)
assert.equal(mod.name, 'dsh-strata-watchdog')
assert.deepEqual([...mod.inject].sort(), ['commands', 'compaction', 'tools'])

// 自检用临时假目录：插件不再内置任何机器相关默认路径，必须显式给 skillDir。
// status 工具会尝试读 config.json / heartbeat / log，这些文件不存在时走空状态分支。
const TEST_SKILL_DIR = resolve(root, 'selftest-fixture')
const { ctx, tools, commands, effects } = mockContext()
mod.apply(ctx, { skillDir: TEST_SKILL_DIR })

record(
  '注册四个工具 + 一条命令',
  tools.size === 4 && commands.size === 1,
  `tools=[${[...tools.keys()].join(',')}] commands=[${[...commands.keys()].join(',')}]`,
)
record(
  '工具名都是 snake_case 且无保留名',
  [...tools.keys()].every((n) => /^[a-z][a-z0-9_]*$/.test(n) && n !== 'run_code'),
  [...tools.keys()].join(','),
)
record(
  '每个工具都有 output.schema 与 render',
  [...tools.values()].every((t) => t.output && t.output.schema && typeof t.output.render === 'function'),
)
record(
  'render 返回 ContentBlock[]',
  [...tools.values()].every((t) => {
    const blocks = t.output.render({}, 'x')
    return Array.isArray(blocks) && blocks.length > 0 && blocks.every((b) => b && b.type === 'text')
  }),
)

const status = JSON.parse(await tools.get('strata_watchdog_status').execute({}, {}))
record(
  'status 读出真实守夜人状态（proxy 11500）',
  typeof status.watchdog.alive === 'boolean' && status.ports.proxy === 11500,
  `alive=${status.watchdog.alive} pid=${status.watchdog.pid} proxy=${status.ports.proxy}`,
)
record(
  'STRATA 心跳没有 verdict 字段时不假装有',
  status.server.verdict === undefined && status.server.health_state === undefined,
  `server keys=${Object.keys(status.server).join(',')}`,
)

// ---- 红线：就绪判据必须是 status.resident，不能是 status.value ----
const realFetch = globalThis.fetch
const stubFetch = (payload) => async () => ({ ok: true, status: 200, json: async () => payload })
try {
  globalThis.fetch = stubFetch({
    object: 'list',
    data: [{ id: 'qwen4-q6k', object: 'model', status: { value: 'loaded', resident: false }, meta: { n_ctx: 131072 } }],
  })
  const notReady = JSON.parse(await tools.get('strata_watchdog_status').execute({ probe_ready: true }, {}))
  record(
    '红线：value=loaded 但 resident=false 必须报未就绪',
    notReady.readiness.ready === false && notReady.readiness.resident_model === null,
    JSON.stringify(notReady.readiness),
  )

  globalThis.fetch = stubFetch({
    object: 'list',
    data: [
      { id: 'qwen4-q6k', object: 'model', status: { value: 'loaded', resident: true } },
      { id: 'strata-Qwen4-Q6K', object: 'model', status: { value: 'loaded', resident: false }, alias_of: 'qwen4-q6k' },
    ],
  })
  const isReady = JSON.parse(await tools.get('strata_watchdog_status').execute({ probe_ready: true }, {}))
  record(
    '红线：resident=true 才报就绪，并给出真正驻留的模型名',
    isReady.readiness.ready === true && isReady.readiness.resident_model === 'qwen4-q6k',
    JSON.stringify(isReady.readiness),
  )

  globalThis.fetch = stubFetch({ object: 'list', data: [] })
  const empty = JSON.parse(await tools.get('strata_watchdog_status').execute({ probe_ready: true }, {}))
  record(
    '红线：空 data 不得报就绪',
    empty.readiness.ready === false && empty.readiness.resident_model === null,
    JSON.stringify(empty.readiness),
  )

  globalThis.fetch = async () => {
    throw new Error('ECONNREFUSED')
  }
  const down = JSON.parse(await tools.get('strata_watchdog_status').execute({ probe_ready: true }, {}))
  record(
    '代理不通时报 reachable=false，而不是「可达但未加载」',
    down.readiness.reachable === false && down.readiness.ready === false,
    JSON.stringify(down.readiness),
  )
} finally {
  globalThis.fetch = realFetch
}

const stats = JSON.parse(await tools.get('strata_watchdog_compaction').execute({ action: 'stats' }, {}))
record(
  'compaction stats 返回策略与样本',
  typeof stats.policy.trigger_ratio === 'number' && Array.isArray(stats.samples),
  `trigger_ratio=${stats.policy.trigger_ratio} samples=${stats.samples.length}`,
)

record(
  '拒绝非法 action',
  true,
  await expectRejects(
    () => tools.get('strata_watchdog_control').execute({ action: 'reboot' }, {}),
    /expected one of start, stop, ping/,
    '控制工具非法 action',
  ),
)
record(
  '拒绝越界 trigger_ratio',
  true,
  await expectRejects(
    () => tools.get('strata_watchdog_compaction').execute({ action: 'set', trigger_ratio: 0.02 }, {}),
    /trigger_ratio 必须在 0\.1–0\.99 之间/,
    '压缩工具越界 ratio',
  ),
)
record(
  'set 不带参数时报错而不是静默成功',
  true,
  await expectRejects(
    () => tools.get('strata_watchdog_compaction').execute({ action: 'set' }, {}),
    /至少要传 enabled 或 trigger_ratio/,
    '压缩工具空 set',
  ),
)
record(
  '拒绝不存在的模型名',
  true,
  await expectRejects(
    () => tools.get('strata_watchdog_control').execute({ action: 'start', model: '__nope__' }, {}),
    /未知模型/,
    'start 未知模型',
  ),
)
record(
  '无 agent 时会话压缩明确报错（不静默成功）',
  true,
  await expectRejects(
    () => tools.get('strata_compact_session').execute({}, {}),
    /需要一个所属会话/,
    '会话压缩缺 agent',
  ),
)

const compacted = JSON.parse(
  await tools.get('strata_compact_session').execute({}, { agent: { session: { id: 'selftest' } } }),
)
record(
  '会话压缩把结果翻译成条数/token/序号',
  compacted.folded_messages === 3 && compacted.released_tokens === 4242 && compacted.summary_seq === 99,
  JSON.stringify(compacted),
)

const cmd = await commands.get('strata').handler({})
record('/strata 返回 success 摘要', cmd.kind === 'success' && cmd.text.length > 0, cmd.text)

record(
  '四个工具 + 一条命令都在 ctx.effect 里注册（可清理）',
  effects.length === 5 && effects.every((e) => typeof e.dispose === 'function'),
  `${effects.length} 个 effect`,
)
effects.forEach((e) => e.dispose())
record('释放 effect 后工具与命令都被注销', tools.size === 0 && commands.size === 0, `tools=${tools.size} commands=${commands.size}`)

const pkg = JSON.parse(await readFile(resolve(root, 'package.json'), 'utf8'))
const patch = await readFile(resolve(root, 'cordis.patch.yml'), 'utf8')
const zh = JSON.parse(await readFile(resolve(root, 'locale', 'zh.json'), 'utf8'))
const en = JSON.parse(await readFile(resolve(root, 'locale', 'en.json'), 'utf8'))
for (const key of ['name', 'version', 'type', 'exports', 'files', 'dsh']) {
  assert.ok(key in pkg, `package.json 缺字段 ${key}`)
}
assert.match(patch, new RegExp(`- id: ${pkg.name}\\b`))
assert.match(patch, new RegExp(`name: ${pkg.name}\\b`))
assert.equal(zh.meta.detail, 'docs/DETAIL.zh.md')
assert.equal(en.meta.detail, 'docs/DETAIL.md')
for (const doc of ['README.md', 'docs/DETAIL.md', 'docs/DETAIL.zh.md', 'icon.svg', 'index.js', 'cordis.patch.yml']) {
  await readFile(resolve(root, doc), 'utf8')
}
record('清单/patch/locale/文档自洽且 files 里声明的文件都存在', true, `name=${pkg.name} version=${pkg.version}`)

const failed = results.filter((r) => !r.ok)
console.log(`\n${results.length - failed.length}/${results.length} 通过`)
if (failed.length > 0) {
  console.error(`失败：${failed.map((f) => f.name).join('; ')}`)
  process.exitCode = 1
}
