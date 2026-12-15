# 独立维护说明

维护仓库为 [Daiobs/image-prompt-library](https://github.com/Daiobs/image-prompt-library)，集成分支为 `main`，日常修改在功能分支完成后通过 PR 合并。原 `codex/sub2api-images` 分支保留为历史记录。本项目基于 [EddieTYP/image-prompt-library](https://github.com/EddieTYP/image-prompt-library)，保留原作者声明及 AGPL-3.0-or-later 许可证；不是从零开发的项目。

日常使用、隔离开发与健康检查见[快速开始](QUICK_START.md)；
Cloudflare Pages / Vercel 只读展示、持久化服务器和 Tunnel 入口见[部署指南](DEPLOYMENT.md)。
以下说明保留独立维护策略，不把历史安装器当成当前版本的发行入口。

## 来源与历史

- 上游基线：`v0.11.2`，已核实的上游提交为 `e3d2ecddeeb09975e27826a4d7e5da2abab8cd99`。
- 本地历史从该版本源码归档初始化，基线快照提交为 `916b6cc18bf7de27e3c4fb666cd5070f899782e6`。此快照不是上游提交本身，也不包含上游完整 Git 历史。
- 迁移前记录的来源 remote 为 `https://github.com/EddieTYP/image-prompt-library.git`；它仅用于来源说明，不设置自动同步任务。
- 2026-10-09：接入 OpenAI 兼容图片供应商，保留 ChatGPT/Codex 与 Grok OAuth；恢复原有比例菜单，复用生成队列实现批量生成，并修复已保存历史结果的操作入口。供应商凭据置于图库之外，请求信息与实际输出信息分别记录。
- 本次独立仓库迁移保留现有本地提交链，不导入私人图库或供应商凭据。

## 从源码开发与启动

使用 Python 3.10+ 和 Node.js 24。在已有源码目录操作，不要重新下载覆盖已有工作区。Windows PowerShell 示例：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install uv==0.12.16
$env:UV_PROJECT_ENVIRONMENT = Join-Path (Get-Location) '.venv'
.\.venv\Scripts\python.exe -m uv sync --locked --extra dev --inexact --python .\.venv\Scripts\python.exe
npm ci
npm run build
$devRoot = Join-Path (Get-Location) '.local-work/dev'
$env:IMAGE_PROMPT_LIBRARY_PATH = Join-Path $devRoot 'library'
$env:IMAGE_PROMPT_LIBRARY_AUTH_PATH = Join-Path $devRoot 'auth.json'
$env:IMAGE_PROMPT_LIBRARY_GROK_AUTH_PATH = Join-Path $devRoot 'grok-auth.json'
$env:IMAGE_PROMPT_LIBRARY_CONFIG_PATH = Join-Path $devRoot 'config.json'
$env:IMAGE_PROMPT_LIBRARY_OPENAI_COMPATIBLE_CONFIG_PATH = Join-Path $devRoot 'openai-compatible.json'
$env:IMAGE_PROMPT_LIBRARY_CAPTURE_CLIENTS_PATH = Join-Path $devRoot 'capture-clients.json'
$env:IMAGE_PROMPT_LIBRARY_CAPTURE_ORGANIZER_CONFIG_PATH = Join-Path $devRoot 'capture-organizer.json'
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8010
```

上例为开发与验证使用独立图库及凭据路径，使用 8010 端口；不复制日常图库或生产配置。运行前确认该路径没有其他实例使用、端口空闲，旧测试目录没有待恢复任务。仅使用合成内容与模拟供应商，不填入生产密钥。终端按 `Ctrl-C` 停止。日常使用的路径与 8000 启动示例见 [README](../README_zh-CN.md#快速开始)；开发分支不要直接指向日常图库。macOS/Linux 可使用现有 `scripts/setup.sh`、`scripts/start.sh`，详见 [开发指南](DEVELOPMENT.md)。

已安装的本地定制版仍使用原有 `image-prompt-library start`、`stop` 和 `status` 管理。安装发行目录与源码目录是不同副本；编辑源码不会自动修改安装版。替换安装版前应备份图库、运行测试、构建并逐步停止/更新/启动，保留上一版本作为回退。

```powershell
git status
git add <明确修改的文件>
git diff --cached
git commit -m "Describe the change"
git push -u origin HEAD
```

## 更新与自动化

当前采用源码维护，尚未建立本仓库 Releases。安装上游发行包的更新入口暂停；不要运行来源仓库的远程一键安装命令。未来更新通过本仓库审查后的源码提交完成，不自动合并上游。上游链接保留用于来源、发布历史和致谢，不代表当前定制版的更新源。

[CI](../.github/workflows/ci.yml) 对 `main` 和历史分支 `codex/sub2api-images` 的推送、所有目标分支的 PR（包括叠放 PR）运行，也可手动触发。同一 PR 的新运行取消旧运行，push 和手动运行不互相取消。本地试用不必等待远端 CI。合并前按 [AGENTS.md](../AGENTS.md) 核对最终 Head 的三项必检结果及其实际步骤。

| 必检结果 | 查看测试及耗时的位置 |
| --- | --- |
| `test` | `linux-checks` 的 `agent` 运行 `tests/test_agent_*.py`，`core` 通过默认发现运行其余后端测试，并检查前端、扩展和 Demo 构建。两组均先构建本地应用。 |
| `windows-installer` | `windows-checks` 的 `installer`、`data-network`、`smoke` 分别运行安装器契约、数据与网络契约、原生安装冒烟。使用独立 Windows 运行器，避免共享用户 PATH。 |
| `macos-backup-restore` | 在 macOS 上直接执行备份恢复契约。 |

Linux 和 Windows 的汇总检查仅在对应矩阵成功时通过。排查失败时查看具体分组日志。各 pytest 命令列出耗时最长的 10 个阶段。评估反馈速度时使用整轮从创建到完成的时间，另计各作业累计耗时以衡量并行开销。

Python 使用 `uv.lock` 锁定安装（uv 0.12.16、`--locked --extra dev`），前端使用 `npm ci`。本地 `--inexact` 保留既有开发工具，CI 在新环境中精确同步，锁文件不匹配时停止，不自动更新。

Pages 发布、Release 发布和依赖已发布安装包的 Release candidate 安装/更新/回退冒烟工作流使用 job 级 `if: ${{ false }}` 停用；这些流程只保留手动触发入口。CI 内从源码验证 Windows 安装器的冒烟仍启用。建立自己的发行策略后再明确启用发布流程；当前没有自动发布或上游同步。

## 依赖审计（2026-10-10）

旧基线的 Vite → PostCSS → `source-map-js@1.2.1` 存在 [GHSA-68fv-2mgg-jv7q](https://github.com/advisories/GHSA-68fv-2mgg-jv7q)：解析恶意 indexed source map 的偏移量可能阻塞事件循环。这是既有构建工具链依赖问题；图库图片上传和 Python 图片 API 不解析 source map。锁文件已定向更新到修复版 `1.2.2`，未批量升级依赖；使用官方 npm registry 的审计结果为 0 项漏洞。

## 数据边界

Git 只保存源码、测试、锁文件、文档和无密钥配置示例。个人 SQLite、原图、缩略图、生成结果、供应商凭据、OAuth 状态、日志、依赖目录与备份不应上传。已跟踪的上游测试素材和文档图片继续保留。当前画廊和 Agent 用法见 [Playground 工作区](PLAYGROUND.md)，供应商配置从 [API 连接](API_CONNECTIONS.md)开始；协议细节见 [OpenAI 兼容图片供应商](OPENAI_COMPATIBLE.md)与 [Gemini / Seedream 原生协议](NATIVE_IMAGE_PROVIDERS.md)。
