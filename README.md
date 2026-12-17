# 消防与电气安全风险分析系统

上传一张现场照片，查看风险位置、可见证据、关联法规、待核实条件和整改建议。支持 JPEG、PNG、WEBP。

## 本地启动

在项目根目录使用 Python 3.13 和 uv。Linux / WSL 使用独立的 `.venv-linux`，与 Windows 共用工作区时保留原来的 `.venv`。

**Linux / WSL** 每个新终端先设置 `UV_PROJECT_ENVIRONMENT`。

```bash
export UV_PROJECT_ENVIRONMENT="$PWD/.venv-linux"
uv sync --frozen
test -e .env || cp .env.example .env
```

**Windows PowerShell** 使用 `.venv`。

```powershell
uv sync --frozen
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在 `.env` 中填写 `QWEN_BASE_URL`、`QWEN_API_KEY`，按服务端设置 `QWEN_PROVIDER` 和 `QWEN_MODEL`。在同一终端运行 `uv run --frozen python app.py`，打开[本地页面](http://127.0.0.1:7860)，上传图片后点击「开始分析」。

报告 4.0 保留模型结论、判断依据和未知条件。接入方按 `findings[].status == "risk"` 统计可报告的风险，字段变化见[契约迁移说明](docs/设计文档.md#从-30-迁移到-40)。

## 按需复核

模型可以直接提交报告，也可以要求放大原图中的一个或多个区域，看过局部后再决定是否继续。默认 `AGENT_PROTOCOL=auto` 读取本机的协议验证记录。未验证时仅分析原图，应用不会自动发起探测请求。

启用自动复核时，移除旧配置 `ANALYSIS_MODE=single_pass`，按[端点探针](docs/开发规范.md#端点探针)验证所选协议。探针使用合成图，可能产生费用。已确认端点能力时也可直接在 `.env` 中选择 `AGENT_PROTOCOL=native`（原生工具调用）或 `structured`（多图和结构化响应）。更改配置后重启服务。

当端点无法同时处理原生工具和服务端 JSON 约束时，可设置 `AGENT_PROTOCOL=native` 和 `AGENT_NATIVE_FORMAT=prompt`。提供工具的轮次会省略 `response_format`，通过提示词传入 Schema，仍在本地严格校验结果。仅分析原图、结构化复核和预算耗尽后的报告轮继续使用 `QWEN_RESPONSE_FORMAT`。

每次分析默认最多请求 4 次，共裁剪 4 张局部图，所有请求共享 120 秒和 8192 个输出 token。每轮会重发原图及已有局部图，输入 token 和费用随之增加。

## 配置

| 环境变量 | 用途与默认值 |
|---|---|
| `HOST`、`PORT` | 页面监听地址 `127.0.0.1` 和端口 `7860` |
| `QWEN_PROVIDER` | 默认 `dashscope`，可选 `llamacpp`、`vllm`、`openai`（通用 OpenAI 兼容端点） |
| `AGENT_PROTOCOL` | 默认 `auto`，可指定 `native`、`structured` 或 `off`（仅原图） |
| `AGENT_NATIVE_FORMAT` | 可选 `prompt`、`json_object` 或 `json_schema`。未设置时，自动模式读取已验证的格式，显式原生模式沿用 `QWEN_RESPONSE_FORMAT` |
| `AGENT_MAX_REQUESTS`、`AGENT_MAX_CROPS` | 每图请求上限（含提交报告）与累计裁剪上限，默认各 4。设为 1 次请求或 0 张裁剪时关闭复核 |
| `AGENT_CAPABILITY_DIR` | 协议验证记录默认存放在项目根目录的 `.agent-capabilities/` |
| `QWEN_MODEL` | 默认 `Qwen3.8-27B`，填写端点提供的模型 ID |
| `QWEN_RESPONSE_FORMAT` | 默认 `json_schema`。使用 `json_object` 时，通过提示词传入 Schema 并在本地校验 |
| `QWEN_TIMEOUT_SECONDS`、`QWEN_MAX_TOKENS` | 默认 120 秒、8192 个输出 token |
| `QWEN_MAX_PIXELS` | 默认 8388608，适用于 DashScope 和 vLLM |
| `QWEN_REASONING_EFFORT` | 可选 `none`、`low`、`medium`、`xhigh`，留空由服务端决定 |
| `QWEN_TEMPERATURE` | 取值 0–2，留空由服务端决定 |
| `CALL_LOG_PATH` | 页面调用记录默认写入项目根目录的 `model_calls.jsonl` |

## 项目文档

- [系统设计](docs/设计文档.md) · 调用接口、调查流程、证据校验和结果状态
- [页面说明](docs/ui-design.md) · 查看标注、法规、补拍建议和模型原文
- [规则包](docs/规则包.md) · 条款、处罚路径和维护方法
- [开发与验收](docs/开发规范.md) · 测试、协议探针和场景评估
