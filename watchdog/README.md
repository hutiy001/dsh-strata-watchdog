# STRATA 守夜人（可移植运行包）

本目录是 DSH 插件 `dsh-strata-watchdog` 配套的**守夜人完整运行副本**，解决「下载插件后没有守夜人脚本、STRATA 模型切不动」的问题。

## 目录内容

| 路径 | 作用 |
| --- | --- |
| `scripts/watchdog_service.py` | 常驻守夜人：HTTP 代理 `:11500`，按请求自动加载/卸载 STRATA 引擎（内部 `:11501`）、空闲 5 分钟卸载、自愈重启、与 llama 守夜人互斥、防循环、压缩等 |
| `scripts/strata_lifecycle.py` | AI 端生命周期客户端：插件调用的 `status / stop / ping` 命令 |
| `scripts/strata_tokenizer.py` | STRATA 自带的分词器加载器（标准 tokenizers 库解析不了它的 tokenizer.json） |
| `scripts/selftest_*.py` | 离线自检脚本（不加载模型即可验证判据） |
| `_local_guardrails/*.py` | 守夜人依赖的共享护栏模块（必须与 `scripts/` 的父目录同级部署） |
| `config.example.json` | 配置模板，安装脚本会替换其中的路径占位符 |
| `install-watchdog.ps1` | 一键安装/更新脚本 |
| `selftest-portable.ps1` | 可移植包自检脚本 |
| `references/` | 参数说明文档 |

脚本本身不含任何机器相关的绝对路径；`config.example.json` 中只有 `{{...}}` 占位符，由安装脚本按你机器的实际情况替换。

## 安装（Windows）

在 PowerShell 中运行（把路径替换成你自己的）：

```powershell
.\install-watchdog.ps1 `
  -SkillDir "C:/Users/<你>/.workbuddy/skills/strata-local-autopilot" `
  -ServerPy "F:/StrataData/components/control/0.1.75.2/serve/server.py" `
  -StrataHome "F:/StrataData" `
  -ModelConfig "F:/StrataData/home/strata-<你的模型>.json" `
  -TokenizerDir "F:/AI/models/<你的模型>/pack/tokenizer" `
  -PythonExe "C:\Users\<你>\AppData\Local\Programs\Python\Python312\python.exe"
```

参数说明：

- `-SkillDir`：守夜人安装目录，**必须和插件配置里的 `skillDir` 一致**。
- `-ServerPy`：STRATA 的 `serve/server.py` 绝对路径。
- `-StrataHome`：STRATA 数据根目录（含 components/home），脚本会自动派生 `STRATA_DATA_DIR` 等环境变量。
- `-ModelConfig`：STRATA 模型配置文件（home 目录下的 json）。
- `-TokenizerDir`：模型 `pack/tokenizer` 目录，用于精确 token 计数。
- `-ModelKey`：模型在 config.json 中的 key；默认 `qwen4-gsq-rco-official-iq3xs`，按需替换。
- `-PythonExe`：Python 解释器；必须能运行标准库（无第三方依赖）。
- `-TaskName`：计划任务名，默认 `StrataLocalWatchdog`；加 `-SkipTask` 只装文件不注册任务。

脚本会保留已有的 `config.json` 不覆盖，方便升级时保住你的调参；要重新生成就先手动删除它再跑。

## 插件配置

安装插件后在插件配置里填：

```json
{
  "skillDir": "C:\\Users\\<你>\\.workbuddy\\skills\\strata-local-autopilot"
}
```

`skillDir` 就是安装脚本的 `-SkillDir`。插件通过 `scripts/strata_lifecycle.py` 与守夜人通信，不需要知道端口；`config.json` 中的 `proxy.listen_port` 默认 11500，`server.port` 默认 11501。

## DSH 模型列表

守夜人启动后，在 DSH 设置 → 模型里添加 OpenAI 兼容 provider：

- Base URL：`http://127.0.0.1:11500/v1`
- 模型 ID：`qwen4-gsq-rco-official-iq3xs`（或 `config.json` 中 `models` 段你配置的别名）

首次推理请求会自动加载 STRATA 引擎，空闲 5 分钟自动卸载。用插件的 `strata_local_status / stop / start` 命令可以主动查看和控制。

## 验证

```powershell
# 1. 可移植包结构与语法自检（不加载模型）
.\selftest-portable.ps1 -PythonExe "C:\Users\<你>\AppData\Local\Programs\Python\Python312\python.exe"
python "$SkillDir\scripts\selftest_strata_blocks.py"

# 2. 守夜人是否活着
Get-ScheduledTask -TaskName StrataLocalWatchdog | Select-Object State
Get-Content "$SkillDir\logs\service.log" -Tail 30
```

## 注意事项

- 守夜人通过 `SKILL_DIR.parent / "_local_guardrails"` 定位护栏模块，所以 `_local_guardrails` 必须与技能目录**同级**；安装脚本会按这个布局复制。
- 模型文件与 STRATA 引擎不属于本仓库，请按参数指向你本机已有的文件；仓库不会复制或上传模型。
- STRATA 的 `/health` 在引擎没起来时也会回 200，就绪判据是 `GET /v1/models` 里 `data[0].status.value == 'loaded'`。
- 显存只有一张卡时，STRATA 守夜人与 llama/Unsloth 守夜人通过 `peer_autostop` 互斥；两边 `peer_dir` 要互相指到对方的技能目录。
