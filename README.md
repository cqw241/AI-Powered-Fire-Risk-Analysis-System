# 智消慧检 · 消防、电气与机械安全风险分析系统

上传一张现场照片，系统会标出可见风险，说明判断依据，列出相关法规、适用条件和整改建议。支持 JPEG、PNG 和 WEBP。

例如，走廊里的一堆纸箱既可能妨碍通行，也可能挡住消火栓箱门。照片可以显示通行空间变窄，走廊是否属于法定疏散通道则需要现场确认。报告把可见事实、风险判断和条款适用条件分别列出。

每张图统一调查消防、电气与机械伤害风险，无需选择场景。内置目录共 45 项，覆盖酒店客房、公共区域、后厨和工业、维修、仓储、后勤设备等场景。规则以 **2027-04-01** 为适用基准，含已发布、届时实施的标准。详见[版本和适用范围](docs/规则包.md#版本和适用范围)。

[酒店后厨调查](examples/hotel_kitchen.single_pass.example.json)和[对应报告](examples/hotel_kitchen.analysis_result.example.json)演示同图中的排烟罩积油、插座破损与切片机刀刃外露。示例使用模拟观察，真实照片评估安排见[专项验收](docs/开发规范.md#酒店和机械专项验收)。

## 从一份报告开始

无需配置模型即可对照阅读[模型调查结果](examples/single_pass.example.json)和[应用生成的报告](examples/analysis_result.example.json)。

1. 找到发现 `F1`。证据 `E1` 说明纸箱占道，`E2` 说明箱门开启受阻，`E3` 记录走廊用途尚待确认。
2. 查看 `F1` 的 `status` 和 `rationale`。这是一项风险，关联两个问题代码。按发现统计时只计一次。
3. 展开《消防法》第二十八条对应的 `paths`。两条路径各自引用证据，并列出适用条件和相关处罚条款。

[页面说明](docs/ui-design.md)介绍怎样看标注和卡片。[系统设计](docs/设计文档.md)解释模型如何调查、程序如何校验证据。[规则包](docs/规则包.md)说明法规和整改建议的来源。

## 本地启动

在项目根目录使用 Python 3.13 和 uv。以下命令会安装锁文件指定的依赖，已有的 `.env` 会保留。

**Linux / WSL** 使用 `.venv-linux`。每个新终端先执行第一行。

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

在 `.env` 中按[配置示例](.env.example)填写模型服务地址 `QWEN_BASE_URL`、密钥 `QWEN_API_KEY`、服务类型 `QWEN_PROVIDER` 和模型 ID `QWEN_MODEL`。选择支持图片输入和流式 Chat Completions 的端点。

在同一终端运行 `uv run --frozen python app.py`，打开[本地页面](http://127.0.0.1:7860)，上传照片后点击「开始分析」。分析会将图片发送到配置的模型端点。修改 `.env` 后重启服务。

## 按需复核

原图足够时，模型可以直接提交调查结果。箱门附近的细节看不清时，模型可以请求裁剪局部，查看后决定继续调查、提交结果或建议补拍。

默认 `AGENT_PROTOCOL=auto` 读取本机验证记录。没有匹配记录时只分析原图。要启用复核，可按[端点探针](docs/开发规范.md#端点探针)验证一种协议和输出格式组合。探针使用合成图，可能产生费用。

已了解端点能力时也可以直接在 `.env` 中指定组合。例如，以下配置在提供原生工具时通过提示词传入报告格式，由应用严格校验返回的 JSON。

```dotenv
AGENT_PROTOCOL=native
AGENT_NATIVE_FORMAT=prompt
```

每次分析默认最多请求 4 次、累计裁剪 4 张，所有请求共享 120 秒和 8192 个输出 token。每轮会重新发送原图和已有局部图，输入用量随之增加。

## 配置参考

| 环境变量 | 用途与默认值 |
|---|---|
| `HOST`、`PORT` | 页面监听地址 `127.0.0.1` 和端口 `7860` |
| `QWEN_PROVIDER` | 默认 `dashscope`，可选 `llamacpp`、`vllm`、`openai`（通用 OpenAI 兼容端点） |
| `QWEN_MODEL` | 默认 `Qwen3.8-27B`，填写端点提供的模型 ID |
| `QWEN_RESPONSE_FORMAT` | 基础输出格式，默认 `json_schema`，可选 `json_object` |
| `AGENT_PROTOCOL` | 默认 `auto`，可选 `native`（原生工具）、`structured`（结构化裁剪请求）或 `off`（仅原图） |
| `AGENT_NATIVE_FORMAT` | 仅用于提供原生工具的轮次。可选 `prompt`、`json_object` 或 `json_schema`。未设置时，自动模式读取已验证的格式，显式原生模式使用基础格式 |
| `AGENT_MAX_REQUESTS`、`AGENT_MAX_CROPS` | 每图请求上限（含提交报告）与累计裁剪上限，默认各 4。设为 1 次请求或 0 张裁剪时关闭复核 |
| `AGENT_CAPABILITY_DIR` | 协议验证记录默认存放在项目根目录的 `.agent-capabilities/` |
| `QWEN_TIMEOUT_SECONDS`、`QWEN_MAX_TOKENS` | 默认 120 秒、8192 个输出 token |
| `QWEN_MAX_PIXELS` | 默认 8388608，适用于 DashScope 和 vLLM |
| `QWEN_REASONING_EFFORT` | 可选 `none`、`low`、`medium`、`xhigh`，未设置时由服务端决定 |
| `QWEN_TEMPERATURE` | 取值 0–2，未设置时由服务端决定 |
| `CALL_LOG_PATH` | 页面调用记录默认写入项目根目录的 `model_calls.jsonl` |

程序接入见[调用接口](docs/设计文档.md#调用接口)。本地检查、端点验证和场景评估见[开发与验收](docs/开发规范.md)。

## 后续规划（未实现）

- **PR3 · 多模态现场调查**　联合分析多张照片、音频和视频，按设施与时间关联证据，收到补拍材料后继续调查。
- **PR4 · 持续安全巡检**　按场所和设施跟踪隐患，对比整改前后的证据，识别反复出现的问题并安排复查。
