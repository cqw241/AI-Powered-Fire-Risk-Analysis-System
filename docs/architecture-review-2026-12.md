# 消防与电气风险分析系统架构审查

2026-12-17 · 基线 `main@1188b43` · 决策建议

> 下文诊断和数据均为重构前基线。当前行为见[系统设计](设计文档.md)，PR 1 的回放脚本已改为逐路径验收，同时统计 v1 摘要和 v2 完整结果。

**保留 Python 模块化单体，重写证据与规则之间的接口。** 先修复可重复的条件丢失和整改漂移，再用单个多模态 Agent 处理值得复看的局部。法规文本、条件组合、处罚路径、版本和最终报告由可回放的程序控制。当前没有证据支持全量重写、固定多 Agent 会审，或用向量检索替换规则包。

现状是 Gradio 上传单图，经 Pillow 修正后发起一次流式模型请求。模型同时产生观察、机理、优先级和候选代码。本地按代码查表，按条款合并、截取三条，再渲染报告。三个包合计 33 个代码、70 条实体绑定、13 条处罚绑定、49 个条款。63/70 条实体绑定是条件关联。**条件如何保留，比检索速度更重要。** [现行设计](设计文档.md) · [规则包装载](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/risk_packs.py#L150) · [入口](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/pipeline.py#L69)

## 1　现有架构诊断

### 实际下游波动

将[十轮档案](../data/image_test_runs_1_to_10.md)的 500 条记录按图名和轮次分组。352 条报告风险、146 条未发现、1 条请求失败、1 条原文不完整。498 个对象进入当前 `analyze`，共 640 条 Finding。每轮把同一张图的各 Finding 合成 ID 集合，忽略顺序和重复，不按易变化的 F1/F2 跨轮对齐。下表统计十轮中至少一次变化的图片数。

| 比较字段 | 完整十轮的 48 张 | 其中十轮均报告风险的 33 张 |
|---|---:|---:|
| 有无风险 | 2 | 0 |
| 建议代码集合 | 24 | 22 |
| 返回的实体条款集合 | 21 | 19 |
| 返回的处罚条款集合 | 16 | 14 |
| 全图最高风险等级 | 9 | 7 |

完整组中仅 25 张曾返回处罚条款，其中 16 张变化。即使只看始终报告风险的图，仍有 14 张的处罚引用变过。**46/48 的二元一致率无法衡量报告可靠性。** 同一原始输出通过相同规则可复现，跨轮差异包含模型输出变化及后续规则的放大效应。历史输出仅覆盖 25/33 个代码，不能据此计算召回率、误报率或当前模型质量。

### P0　同一条款下不同事实路径串在一起，报告会丢掉关键核实条件

[走廊档案第 1 轮](../data/image_test_runs_1_to_10.md#L31541)与本地同名图片 `route_blocked.png` 显示室内走廊、堆物、安全出口及“消防通道”标牌。前九轮一个 Finding 同时选了人员通道和消防车通道。后者的[代码定义](../data/legal/risk_packs/cn-mainland-fire-safety/issue_codes.json#L25)要求消防车通道标识或明显车辆通行特征。仅凭上述文字不足以支持这个代码。

- **模型误选被放大。** [规则解析 95–122 行](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/rules.py#L95)按关系和优先级排序，同一 `clause_id` 只取首条条件，随后用全部有效代码找处罚。两个代码同为 `conditional`、优先级 1，文件顺序决定保留人员通道条件。九轮都返回 `XFF-60-1-3` 和 `XFF-60-1-5`，却丢掉[消防车通道属性的核实条件](../data/legal/risk_packs/cn-mainland-fire-safety/rule_bindings.json#L154)。两项对应的行为确有区别，见[消防法第六十条](https://zj.119.gov.cn/art/2023/12/15/art_1229747154_2444.html)。
- **与模型无关的复现。** 同时输入 `PASSAGE_OBSTRUCTED` 与 `HYDRANT_OBSTRUCTED`，`XFF-28` 变成 `direct` 且条件为空，两项处罚共用它。另一个合并步骤对处罚条件取字符串交集，无法表达多条可替代的路径。[实现](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/rules.py#L138)和[既有测试](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/tests/test_penalty_associations.py#L72)都明确采用该行为。
- **规模。** 79 条多代码 Finding 里，45 条至少有一条已显示的父条款无法表达某个来源绑定的关系或条件，包括 24 条通道与出口、9 条人员与车辆通道、12 条电气组合。这是路径信息损失计数，不能当作 45 次法律误判。

**修复**　保留 `finding → evidence → code → binding → clause → penalty_binding` 每条路径，同一路径内部的条件一起显示，替代路径分开呈现。原文可按条款 ID 共用，关联强度、前提、依据和处罚始终属于来源路径。短期旧界面无法无损表达时，将冲突列为待复核，暂缓有歧义的处罚引用，保留风险及证据。

### P1　展示上限和数组顺序改变业务结果

- [装载器](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/risk_packs.py#L192)、[解析器](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/rules.py#L122)及[公开 Schema](../schemas/analysis_result.schema.json#L198)都限制三条。230/640 条 Finding 有有效绑定未进入报告，符合现行设计，但消费者无法区分“未命中”和“排在第四”。逐个枚举 33 个代码，`GLGD-31-1-3` 从未单独返回。
- 单传 `ELECTRICAL_WIRING_VISIBLE_HAZARD` 会返回 `XFF-27-2 → XFF-66`。加上 `ELECTRICAL_WIRING_VISIBLE_DAMAGE` 后，其他条款占满三个位置，这条路径消失。档案中复现四次，包括 `Exposed live wires.png` 第 10 轮 F2。**完整候选集先落盘，前三条只作摘要。** v1 继续投影三条，v2 提供完整路径、排序依据和折叠数量。
- [整改选择](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/rules.py#L198)按代码默认等级，平局由模型数组顺序决定。固定其他输入，反转 79 条多代码数组，65 条整改文字改变。模型输出的风险级别又来自另一套规则。应按证据对应的行为合并去重，使用明确业务优先级及稳定 ID 排序，允许多项建议。若要区分主次，新增有证据的主行为字段。禁止把数组位置当主次。

**穷举控制实验**　33 个代码组成 528 个不同的无序双码对。312 组反转顺序后改变整改建议，35 组存在来源条件或关联类型无法完整表达，21 组至少有一条处罚绑定的实体父条款未返回。三类可重叠，包含未必会在同一场景共现的组合，只衡量解析器行为。以走廊首轮为例，原顺序建议恢复车辆通行，反序则建议恢复人员通行，图像与可见证据完全相同。

### P1　合法代码可以绕过证据，空结果也缺乏可判读性

[提示词](../prompts/visual_investigator.md#L33)要求证据支撑机理。[模型契约](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/schemas.py#L56)只校验字符串、数组和形状，[清理步骤](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/pipeline.py#L138)静默删掉无效引用，[关联步骤](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/pipeline.py#L183)只看代码。以下为合成反例，未计入档案统计。

| 输入 | 当前实测 | 目标 |
|---|---|---|
| 保留配电箱开启的证据，替换为消火栓受阻代码，引用不存在的区域 | `completed / matched`，无框、无规则警告，返回 `XFF-60-1-4` | 记录引用损坏，保留观察，阻止无关代码自动进入引用 |
| 场景摘要写“模糊且遮挡，无法辨认现场”，区域和风险为空 | `no_findings`，摘要消失 | 记录画面可判读性，区分未见异常、局部不可判、需要补拍 |
| 候选代码重复一次 | 提供给模型的 Schema 通过，本地 Pydantic 整单拒绝 | 可修复列表去重并留下记录，身份冲突或响应截断仍明确失败 |

合法场景级证据可以不带框，不能用“无框即拒绝”替代语义检查。把区域引用分成场景级、有效定位、引用损坏三类。优先为易混的少数代码增加可见前提和反例。保留开放发现能力，17 条 `POWER_STRIP_DAISY_CHAIN` 有代码无绑定，另 3 条没有有效代码；这两类都应保留。见[开发规范](开发规范.md#L21)。

### P1　模型接入的能力假设与运行配置脱节

[默认配置](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/settings.py#L25)是 Qwen3.8-27B。审查时的对照配置为 DashScope 和 `qwen4-35b-a3b`。历史日志全部标为 Llama.cpp / Qwen3.8-27B。这三者不能混作一次实验。

[客户端](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/qwen.py#L124)只对像素等少数参数分支，统一发送图片、严格 `json_schema`、流式和 usage。[百炼模型页](https://help.aliyun.com/zh/model-studio/qwen4-35b-a3b)列出视觉、深度思考、工具和结构化输出能力，但[结构化输出细表](https://help.aliyun.com/zh/model-studio/qwen-structured-output)的图像 JSON Schema 支持名单列出 `qwen4-max` 和特定模式的 `qwen3-vl-plus`，未列出对照型号。**这是一项未验证的协议兼容风险。** [测试](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/tests/test_f03_qwen.py#L162)检查构造的请求，不能证明端点接受组合。未向外部端点发送现场图片或发起付费推理。

上线前用非业务合成图按端点、模型、思考模式分别探测图像结构化输出、工具回传、流式结束和用量。分别验证，避免默认它们能同时启用。优先原生严格输出；能力不足时，显式选择已实测的 JSON 模式加本地验证，或换用已验证端点。工具循环和最终结构化输出可分轮。禁止无记录地降级。

### P1　评估、版本与故障归因不足

- [调用日志](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/call_log.py#L27)只有状态、模型、时间与 token。[结果](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/schemas.py#L142)没有原始代码、来源绑定或规则版本。模型原文由[上下文变量](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/model_output.py#L20)保留最后一次，无法记录多轮工具轨迹。两套档案缺少稳定关联键，不能逐条配对。增加 `run_id / attempt_id`、输入摘要、模型与采样配置、提示词和 Schema 哈希、包内容哈希、工具输入输出索引、结束原因及证据变更。运行日志只记录引用，复现用的输入及结构化返回单独管理。
- [Pipeline](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/pipeline.py#L93)接受注入目录，但[真实模型调用](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/qwen.py#L129)重新从全局目录构造提示。默认路径通常读取同一缓存，注入新包做影子评估时会错配。一次运行只创建一个不可变目录快照，提示和解析共同使用。49 条均标为有效，其中 25 条来源仅为 `business_review`。补齐可定位原文、版本、生效区间与复核记录，先审有处罚路径的条款。本次未逐条鉴定条款时效。
- 规则目录错误、模型请求失败、UI 绘图异常都可能写成 `model_failed`。[UI 兜底](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/ui.py#L985)甚至会把已完成的结果替换为空。将 `stage / reason / retryable` 与业务状态分开；标注失败仍展示文本。规则快照不可用时先阻止付费请求，已有视觉记录可独立重跑关联。

### P2　性能与工程复杂度

| 证据 | 决策 |
|---|---|
| 本机 668 条历史记录，596 次成功含未见风险。成功请求内总耗时中位数 10.11 秒、P95 18.44 秒。模型阶段分别 9.64、17.64 秒，累计占 94.96%。后处理含绘制和报告渲染中位数 3.90 毫秒。71 条 `model_failed` 中 68 条集中在同一天，另有 1 条输出无效 | 这是历史事件处理耗时，未含浏览器上传、排队和页面绘制。模型阶段含建连、编码、网络与推理。优先复用客户端、设置总时限和输出预算、分开记录排队与流终止，按失败原因决定是否重试。当前不拆规则微服务、不引入向量库 |
| [流重组](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/qwen.py#L239)只拼文本与统计用量，未读结束原因。档案 `wires1.png` 第 4 轮原文在 R72 中途断开，无法归因。首帧至首文本之差不能单独证明思考耗时 | 区分响应不完整、长度耗尽、协议拒绝、超时和语义拒绝。让模型优先给出关键发现及必要区域，按需追加局部证据。检查 `finish_reason`，截断时保留诊断，不发布阴性结论 |
| [图片处理](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/image.py#L99)先完整解码、转向和复制，再判尺寸与像素；路径输入先整体读取。[UI](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/ui.py#L960)在异步回调同步执行图片与绘制 | 最早可控入口限制上传量，读头检查像素及方向，解码后再校验，减少复制。多请求实测有阻塞再引入有界线程池。50 张本地图最大约 433 万像素，不能据此证明 4000 万像素上限下的内存表现 |
| [六段加载文案](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/ui.py#L487)按两秒轮换，[切换图片和清空](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/ui.py#L1056)只清展示，没有请求身份检查 | 删除模拟阶段，展示实际事件。给输入分配版本，完成时核对再发布，验证慢任务 A 不覆盖新图 B。此处为代码推断的竞态风险，未做浏览器复现 |
| [打包配置](../pyproject.toml)只包含 Python 包。离线构建 wheel 实查缺少提示词、Schema、规则包，资源按[源码根](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/src/fire_safety/__init__.py#L6)定位 | 源码启动仍可用。若发布 wheel，声明资源并用安装后冒烟测试；若只交付源码，明确部署目录即可 |

**建议删减。** 移除 Pipeline 对两个私有规则函数的依赖，用一次 `resolve(finding, snapshot)` 返回完整路径、动作及诊断。以一份领域模型生成供应商支持的 Schema 子集和公开契约，显式保留本地独有校验。[测试](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/tests/test_f03_schemas.py#L113)已刻意避开 `uniqueItems`，所以不能直接把全部 Pydantic 约束透传给端点。旧三文件装载和单独代码文件入口先确认外部调用，再移到导入工具。提示中目录约占 2772/4207 **字符**，只有 33 个代码，先做带目录和开放发现的对照，勿凭字符占比推断成本收益。

## 2　2026 年底目标架构

**一个可中止的视觉调查 Agent，一套确定性的规则解析程序。** 默认沿用单图一次分析。只有出现具体、可通过新证据解决的疑点时，才让模型决定看哪里、调用哪个工具、何时停止。无需新增独立服务。

```mermaid
flowchart TD
  U[上传图片和可选现场资料] --> R[运行上下文和版本快照]
  R --> M[多模态首轮观察]
  M --> G{证据与可判读性检查}
  G -->|图中仍有可核实细节且预算充足| A[视觉调查 Agent]
  A --> T[原图裁剪 放大 多视图对照 标牌读取]
  T --> A
  A -->|提交补充证据或停止| G
  G -->|需现场事实或预算耗尽| Q[待确认项或补拍请求]
  G -->|有支持的观察| F[事实与候选代码]
  Q --> F
  F --> D[逐路径解析 条件与整改]
  S[版本化本地规则快照] --> D
  S -->|代码定义及可见前提| G
  D --> V[完整结果 v2 与兼容摘要 v1]
  V --> UI[报告与复核]
  UI -->|新事实附来源| F
  R -.-> L[运行记录与离线评估]
  A -.-> L
  V -.-> L
```

| 模块 | 责任与停止条件 |
|---|---|
| 运行上下文 | 保存校正原图引用、视图坐标变换、模型能力配置、规则快照和预算。仅在通过能力探测的配置间路由。每次工具调用记录耗时、用量和输出摘要 |
| 首轮观察 | 输出对象、状态、空间关系、证据区域、可判读范围、替代解释。保留无代码风险。代码可在同一轮建议，必须关联具体证据。空列表只有在覆盖充分时才可显示未见风险 |
| 调查 Agent | 处理小目标、标识歧义、互相冲突的观察和高后果但依据不足的代码。首版试验设最多 2 个局部视图、1 次额外模型复核，记录独立时间和费用上限。复核时给原图、裁剪和待验证问题，先独立观察再比较，避免只复述首轮。无新证据即停 |
| 证据检查 | 程序校验引用、坐标、工具来源和必要前提。语义争议保留支持与反证，只对争议路径暂缓引用。楼宇用途、实际尺寸、审批记录等信息无法靠放大获得，直接生成对应核实问题。接受后续事实时仅重算受影响路径 |
| 规则与报告 | 维护 `DecisionPath(finding_id, evidence_ids, issue_code, binding_id, clause_id, relation, conditions, penalty_binding_id?, action_id, snapshot_id)`。每个条件记录已支持、已排除、未知和来源。未知可按现有约定显示条件相关及待核实项，已排除的路径不进入推荐。条款和处罚原文取自快照。报告按事实展示并允许追溯 |
| 离线评估 | 固定模型原文测规则；固定图片、配置和包测模型。另设离线助手提出包差异、遗漏前提和反例，审核后发布新快照。在线 Agent 没有修改法规包或自行作出处罚认定的职责 |

**两条验收样例。** 对 `route_blocked.png`，读取标牌后回到全图比对环境；只看到“消防通道”和室内走廊不能自动启用车辆路径。对 [normal4.png](../data/image_test_runs_1_to_10.md#L26396)，五轮无风险、五轮产生 `XFF-60-1-3`。应复核托盘与黄线、实际通行区域的关系；透视仍无法分辨就返回待确认。两例均不能用文件名作真值。

## 3　取舍与迁移

| 路线 | 收益 | 成本与局限 | 决策 |
|---|---|---|---|
| 只改提示、模型或排序 | 低成本试验能力，可能减少误选 | 仍会吞掉替代条件、截断、依赖数组顺序 | 只作实验对照 |
| 保留单体，局部重写规则结果与证据接口 | 可复用图片、规则数据、UI、既有测试；允许新旧双跑和独立回退 | 中等，需要 v2 契约、兼容投影、标注样本与端点验证 | **推荐** |
| 整体改为常驻多 Agent、队列和分布式任务 | 适合长视频、跨天调查、多人协作及独立扩缩容 | 高，需要持久化任务、幂等、取消、调度、合并和故障恢复。现有单图耗时集中于模型请求，额外串行调用会增加等待 | 有跨会话恢复需求，或实测队列超目标且单进程无法解决时再拆执行层 |

| 阶段 | 交付与验收 | 回退 |
|---|---|---|
| 0　冻结基线 | 保存回放结果及配置摘要。补合成协议探针、空图与半截流样本。标注易混场景、反例及档案未覆盖的 8 个代码，按场景分开发集和盲测集，十轮同图只算一个样本 | 未经验证的端点不加入候选 |
| 1　先修规则 | 增加逐路径解析及独立 v1 投影，新旧共用原始输出双跑。33 个单码与 528 个无序双码组合测试，再反转顺序。完整结果应零丢失来源条件、零孤立处罚、零顺序导致的动作漂移；四条截断路径可追溯 | 保留旧读取器。受影响路径无法安全投影时仅显示风险与待核实项 |
| 2　替换视觉契约 | 增加可判读性、证据引用与候选支持状态。保留未知代码风险。合成反例不得再产生无证据的直接引用，截断、配置、图像不可判分开统计 | 旧单轮结果经适配器进入新解析器 |
| 3　按需复核 | 同图盲评 A 现有单轮、B 强模型单轮、C 单轮加按需看图。固定规则版本，比较高风险漏检、每图误报、无依据处罚引用、待确认比例、P95、每图成本和复核触发率。按独立场景做配对比较，报告样本量及不确定性 | 只有 C 比 B 减少关键错误且未恶化漏检、满足实测成本和时延预算才启用；否则关闭复核保留最佳单轮 |
| 4　有需求再扩展 | 有多视角输入再引入跨图对象关联，有长任务再做持久化和断点恢复。规则更新先跑历史差异报告 | 版本快照可回切，旧报告固定原版本 |

### 复核方法与范围

在项目根目录的 Windows PowerShell 执行。脚本仅调用本地 Pipeline 的注入接口，使用占位图，不访问模型，不写运行日志。如需另行统计本机日志，可给脚本增加 `--timings` 参数。P95 采用最近秩，耗时占比按成功记录累计时间计算。

```powershell
$env:PYTHONUTF8 = "1"
uv run --frozen python scripts/replay_architecture_audit.py
uv run --frozen pytest -q
uv run --frozen ruff check .
```

[回放脚本](../scripts/replay_architecture_audit.py) · Windows 默认编码下 176 通过、2 失败。[测试日志读取](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/tests/test_f07_timing.py#L430)和[规则文件读取](https://github.com/cqw241/AI-Powered-Fire-Risk-Analysis-System/blob/1188b43ea83edaed16841702252d8719637f5836/tests/test_v11_legal_rules.py#L66)未指定 UTF-8。开启 UTF-8 后 178 通过，Ruff 通过。建议显式指定文件编码。历史记录未附图片指纹，抽看的本地同名图与首轮描述相符，无法据此证明每一轮使用了相同字节。未测线上服务、并发和新模型准确率。
