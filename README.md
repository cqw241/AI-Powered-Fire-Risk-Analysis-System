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

## 分析模式

默认 `ANALYSIS_MODE=single_pass`，每张图最多请求一次。启用按需复核时，在 `.env` 中设置以下参数并重启服务。

```dotenv
ANALYSIS_MODE=agent
QWEN_PROVIDER=dashscope
QWEN_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
QWEN_MODEL=qwen4-35b-a3b
QWEN_RESPONSE_FORMAT=json_schema
```

该组合允许模型按需查看局部图像。每次分析最多两轮，共享超时和输出预算。其他端点组合按单轮运行，页面显示原因。

## 配置

| 环境变量 | 用途与默认值 |
|---|---|
| `HOST`、`PORT` | 页面监听地址 `127.0.0.1` 和端口 `7860` |
| `QWEN_PROVIDER` | 默认 `dashscope`，可选 `llamacpp`、`vllm` |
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
