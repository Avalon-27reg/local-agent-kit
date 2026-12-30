[English](./README.md) | [Русский](./README.ru.md) | **简体中文** | [Español](./README.es.md)

# Local-Agent-Kit - 零依赖本地 vLLM/Qwen 桥接套件与移动端 Telegram 智能体遥控器

**Local-Agent-Kit**（`local-agent-kit`）是一套基于 Node.js `>= 20` 与 Python `>= 3.10` 标准库构建的零依赖（`"dependencies": {}`）MIT 开源 POSIX（`Linux` / `macOS`，Windows 下通过 `WSL2`）基础设施桥接套件：包含面向 `vLLM` 的 HTTP/1.1 规范请求头与模型别名代理、面向 Claude Code Router v3（`@musistudio/claude-code-router >= 3.0`）的多模态 `tool_result` 图像恢复与限流插件，以及默认只读的移动端 Telegram 本地编码智能体遥控器。

[核心价值](#为什么选择-local-agent-kit) · [快速开始](#快速开始) · [模块架构](#三大桥接模块架构) · [CLI 与退出码](#cli-参考与退出码) · [安全边界](#安全边界与默认只读设计) · [生态系统](#shipsense-生态系统) · [致谢与许可证](#致谢与许可证)

---

## 为什么选择 Local-Agent-Kit

在将编码智能体（通过 CCR v3 运行的 Claude Code、Antigravity `agy`、Codex、OpenCode）接入本地 GPU 推理服务（`vLLM`、`llama-proxy`、`Qwen3-Coder`、`Qwen-VL`）时，工程团队经常遇到三类导致上下文膨胀或会话崩溃的基础设施断层：

- **小写 HTTP 请求头报错与模型名称频繁变更（`vllm-bridge`）：** Node.js `undici` 发送的小写请求头（如 `content-length`）会被严格的 C++ 代理以 `HTTP 400` 拒绝，同时原生 `vLLM` 缺少 `llama.cpp` 风格的 `GET /slots` 队列探针。`vllm-bridge` 在无竞态的顺序 HTTP/1.1 循环中规范化请求头，拦截请求走私，基于 Prometheus `/metrics` 在 keep-alive 连接上提供 `/slots`，默认采用零侵入透传策略并附带 `Qwen3-Coder` 防循环预设。
- **`tool_result` 图像丢失与 `--limit-mm-per-prompt` 会话崩溃（`ccr-image-cap`）：** 从 Anthropic `tool_result` 转换到 OpenAI 聊天协议时，截图会被序列化为巨量纯文本 base64；而在多轮对话中查看第 5 张图片会触发 `vLLM` 的 `HTTP 400` 上限错误。`ccr-image-cap` 校验 `PNG`/`JPEG`/`WebP`/`GIF` 魔数签名，在 CCR v3（`@the-next-ai/ai-gateway`）中恢复 `image_url` 视觉块，并按滑动窗口仅保留最新的 `CCR_MAX_IMAGES` 张图片。
- **权限过宽或阻塞轮询的移动端 Telegram 机器人（`telegram-agent-bridge`）：** 临时编写的 Telegram 脚本往往默认开放完整 shell 权限，或在调用本地模型时阻塞轮询循环。`telegram-agent-bridge` 默认强制真只读 `plan` 模式（`agy --mode plan`，严禁 `command(*)` 与 `write_file`），在首次 `getUpdates` 前获取 `poller.lock`，通过后台 `runner.py` 异步执行 `openai_local` 请求以保证 `/stop` 随时响应，并将 `/get` 与 `SEND_FILE:` 严格限制在 `ALLOWED_WORKSPACES` 沙箱内。
- **零运行时 npm 与 pip 依赖：** HTTP 代理、CCR v3 插件、独立 Telegram 长轮询（`urllib.request`）、`fcntl` 文件锁与 `systemd --user` 服务模板开箱即用（`faster-whisper` 仅在需要本地语音转写时按需选装）。

---

## 快速开始

运行环境要求：**Linux 或 macOS**（Windows 请在 **WSL2** 内运行）、**Node.js >= 20** 以及 **Python >= 3.10**。

```bash
# 1. 运行涵盖全部 3 个模块的 >= 50 项离线单元与回环测试（无需 GPU、.git 或外网）：
npx --yes github:Avalon-27reg/local-agent-kit selftest

# 2. 检查 Node/Python 版本并校验配置文件的 0600 权限（绝不读取或打印密钥值）：
npx --yes github:Avalon-27reg/local-agent-kit doctor --env-path ~/.config/local-agent-kit/agent-kit.env

# 3. 输出适用于 Claude Code Router v3 (@musistudio/claude-code-router >= 3.0) 的插件配置 JSON：
npx --yes github:Avalon-27reg/local-agent-kit print-ccr-config

# 4. 启动本地回环 HTTP/1.1 vLLM 桥接代理 (127.0.0.1:8096 -> 127.0.0.1:8000)：
npx --yes github:Avalon-27reg/local-agent-kit vllm-bridge --host 127.0.0.1 --port 8096 --upstream-host 127.0.0.1 --upstream-port 8000

# 5. 启动默认只读的独立 Telegram 智能体遥控器或预览 systemd --user 服务单元：
npx --yes github:Avalon-27reg/local-agent-kit telegram-bridge --transport standalone
npx --yes github:Avalon-27reg/local-agent-kit install-systemd --dry-run
```

---

## 三大桥接模块架构

完整的英俄双语模块技术文档位于 [`docs/en/`](./docs/en/) 与 [`docs/ru/`](./docs/ru/)（[`vllm-bridge.md`](./docs/en/vllm-bridge.md)、[`ccr-image-cap.md`](./docs/en/ccr-image-cap.md)、[`telegram-agent-bridge.md`](./docs/en/telegram-agent-bridge.md)、[`security.md`](./docs/en/security.md)）：

| 模块 | 运行时 | 核心职责与安全保证 |
|---|---|---|
| [`packages/vllm-bridge`](./docs/en/vllm-bridge.md) | Python `>= 3.10` (`asyncio`) | 规范化 `Title-Case` 请求头、重写 `Host`、无侵入透传默认值、CL/TE 请求走私 `400` 与 `413` 体积防护、SSE 流式转发、keep-alive `/slots`（`<= 4 MiB` `/metrics`） |
| [`packages/ccr-image-cap`](./docs/en/ccr-image-cap.md) | Node.js `>= 20` ESM (CCR v3) | 校验 `PNG`/`JPEG`/`WebP`/`GIF` 魔数字节，将 Anthropic `tool_result` 图片恢复为 OpenAI `image_url`，并按 `CCR_MAX_IMAGES` 滑动窗口裁剪旧图片 |
| [`packages/telegram-agent-bridge`](./docs/en/telegram-agent-bridge.md) | Python `>= 3.10` (`urllib` + `fcntl`) | 支持 `standalone` 与 `hermes` 传输层；支持 `agy`、异步 `openai_local` 与 `custom_argv` 后端；真只读 `plan` 默认值、话题隔离、滑动回复续接、`killpg` 进程组终止与可选 `faster-whisper` 语音 |

---

## CLI 参考与退出码

```bash
# 安装 systemd --user 服务单元（内置 Restart=on-failure 与 RestartPreventExitStatus=78；
# 从临时 npx 缓存运行时会自动将运行时文件同步至 ~/.local/share/local-agent-kit 或 --install-dir）：
npx --yes github:Avalon-27reg/local-agent-kit install-systemd \
  --target-dir ~/.config/systemd/user \
  --install-dir ~/.local/share/local-agent-kit \
  --env-path ~/.config/local-agent-kit/agent-kit.env
```

| 退出码 | 含义 | 触发场景 |
|---|---|---|
| `0` | 执行成功 | `selftest` 全部通过、`doctor` 校验通过（`0600`）、配置成功输出或服务正常退出 |
| `1` | 运行时或锁冲突 | `poller.lock` 已被运行中的轮询器占用（在 `getUpdates` 前本地退出），或 `--env-path` 权限宽于 `0600` |
| `2` | 参数或平台不支持 | 在 `WSL2` 之外的原生 `win32` 运行、Node `< 20`、Python `< 3.10` 或未知子命令/参数 |
| `78` | 致命配置或冲突（`EX_CONFIG`） | 未设置 `VLLM_BRIDGE_ALLOW_REMOTE=1` 绑定非回环地址、`OWNER_TELEGRAM_ID` 无效、`ALLOWED_WORKSPACES` 不安全或 Telegram 返回 `HTTP 409 Conflict` |

---

## 安全边界与默认只读设计

- **真只读 `plan` 默认边界（`AGENT_ALLOW_WRITE=0`）：** 未显式开启 `AGENT_ALLOW_WRITE=1` 时，`bridge.py` 与 `runner.py` 双重拦截 `work` 指令、`/mode work` 及历史 `work` 会话续接；在 `plan` 模式下，`agy` 以 `--mode plan` 启动且仅允许在 `[cwd, inbox_dir, out_dir]` 内执行 `read_file`（**严格剔除 `command(*)` 与 `write_file`**）。开启 `AGENT_ALLOW_WRITE=1` 时，请务必在隔离容器或专用非特权系统账户内运行（详见 [`docs/en/security.md`](./docs/en/security.md)）。
- **严格工作区文件沙箱：** `/get` 与 `SEND_FILE:` 校验 `realpath`，仅允许访问 `ALLOWED_WORKSPACES` 与 `job_dir/out` 内部文件（对 `/`、`$HOME` 与 `/tmp` 其余路径保持 `0` 访问，拦截越界符号链接以及 `.env*`、`.ssh`、`.aws`、`.gnupg`、`.kube`、`.docker`、`.config/gh`、`.npmrc`、`*.pem`、`*.key`、`*secret*`、`*token*`、`*credential*`）。
- **本地回环与单实例锁保护：** `vllm-bridge` 默认拒绝绑定 `0.0.0.0`（返回 `exit 78`）；`poller.py` 在发起网络请求前锁定 `poller.lock`，全程将令牌脱敏为 `<bot_id>:[REDACTED]`，且 `systemd` 模板统一声明 `RestartPreventExitStatus=78`。

---

## ShipSense 生态系统

Local-Agent-Kit 是围绕严谨 AI 辅助工程构建的开源产品线成员：

| 产品 | 定位 | 状态 |
|---|---|---|
| **[ShipSense](https://github.com/Avalon-27reg/shipsense)** | 零依赖 CLI 工具集、66 条生产工程规则、机械化代码守卫与 19 个可移植智能体技能 | 已发布 (MIT) |
| **[ShipQueue](https://github.com/Avalon-27reg/shipqueue)** | 自主多模型交付编排框架与发布队列，按阶段执行经审计的 ShipSense 技术计划 | 已发布 (MIT) |
| **[ShipBench](https://github.com/Avalon-27reg/ship-bench)** | 结合隐藏测试、离线 Playwright 校验与 Before/After 评分卡的双层 TypeScript 编码智能体基准 | 已发布 (MIT) |
| **[Founder-Mastery](https://github.com/Avalon-27reg/founder-mastery)** | 面向创始人的非代码顾问委员会（文案、GEO 搜索可见性、管理、HR、服务运营、财务）与 `.docx` 交付包 | 已发布 (MIT) |
| **[ShipGraphic](https://github.com/Avalon-27reg/shipgraphic)** | 基于紧凑文本 DSL 的零依赖离线矢量 SVG、HTML 与 PNG 信息图生成器 | 已发布 (MIT) |
| **Local-Agent-Kit** | 本地 vLLM/Qwen 编码智能体基础设施桥接套件（多模态图片限流、请求头代理与移动端语音 Telegram 遥控器） | 本仓库 (MIT) |

---

## 致谢与许可证

- **许可证：** 本项目采用 [MIT License](./LICENSE) 开源发布。
- **第三方声明：** `Local-Agent-Kit` 保持零运行时 npm 依赖（`"dependencies": {}`），仅使用 Node.js `>= 20` 与 Python `>= 3.10` 标准库。仓库质量与隐私守卫衍生自 `ShipSense` 与 `addyosmani/agent-skills`（`MIT`）。可选外部集成（`@musistudio/claude-code-router >= 3.0` 与 `faster-whisper`）由用户独立安装。完整声明见 [CREDITS.md](./CREDITS.md)。
