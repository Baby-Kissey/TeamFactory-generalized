# TeamFactory 泛化多 Agent Pipeline 设计方案

> 日期：2026-07-15
> 前置：`04_TeamFactory泛化优化建议.md`（idea ①②③ 已落地）、`05_TeamFactory迁移DeepSeek与Pipeline修复记录.md`（实证数据）
> 现状：`agent1 → stage2_ast → agent2_stage3`，声明式阶段图已就位，`--limit 5` 成品率 4/5、零重试

---

## 0. 泛化到底是什么意思

「泛化」不是「支持更多语言」这么窄。它的准确含义是：

> **让 pipeline 能应对「输入的多样性」——而不是假设所有输入都长得一样。**

现在的 pipeline 骨子里假设了**一种理想仓库**：

```
Python + pytest + 自带测试 + 无头能跑 + 依赖能 pip 装 + 中等规模
```

**任何偏离这个假设的仓库都会失败**，而且是隐性地、浪费半小时地失败。PyInquirer（需要 TTY）就是活例子——它不是「坏仓库」，只是**偏离了那个隐含假设**，而 pipeline 没有能力识别这种偏离，只能撞墙。

所以泛化的方法论，和 `04` 文档的核心方法论是同一句话：

> **把写死在代码各处的隐性假设，提炼成显式、可探测、可替换的结构。**

多 agent 系统要「应对更多情况」，靠的不是「更多 agent」，而是**先让系统看得见「这是什么情况」，再为不同情况选择不同的处理路径**。

---

## 1. 现状：pipeline 对输入多样性是脆弱的

`04` 文档 §1.2 列过语言假设，这里补全成一张**「隐性假设 → 脆弱点」全表**（代码位置已核实仍在）：

| 隐性假设 | 写死在哪 | 一旦偏离会怎样 |
|---|---|---|
| 语言是 Python | `stage2_ast/stage.py:16` 的 `SCANNER_CODE`（`import ast`） | 非 Python 仓库 AST 扫描直接崩 |
| 测试框架是 pytest | `agent2_stage3/stage.py:164-172` 正则抓 `collected N items` / `N passed` | unittest/nose/tox 的输出解析不出，计分错误 |
| 测试文件叫 `test_*.py` | `stage2_ast/stage.py:36` `is_test_file()` | 非常规命名的测试被漏掉或误当源码 |
| 包文件是 `pyproject.toml` 等 | `agent1/prompt.md`、`infer_package_files()` | 非标准打包的仓库环境推断失败 |
| base 镜像是 `python:3.11-slim` | `agent1/prompt.md:58`、`config.py` | 需要系统库/编译工具链的仓库 build 失败 |
| tags 写死 `"python"` | `write_task_toml()` | 数据集元信息错误 |
| 仓库无头能跑 | **没有任何地方检查** | 需要 TTY/GPU/外部服务的仓库耗尽步数后崩（PyInquirer） |
| 仓库自带测试 | **没有任何地方检查** | 无测试的仓库 agent1 永远 `failed` |

**最后两行是最要命的**：它们连「写死」都算不上，而是**系统压根没意识到这些维度存在**。系统看不见「这个仓库需要 TTY」，所以只能让 agent 撞墙撞到步数耗尽才发现。

---

## 2. 泛化的核心：Profile-Driven Pipeline

### 2.1 一个新阶段：`profile`（画像）

在 `env_solve` 之前加一个**确定性的画像阶段**，它不解决任何问题，只回答「**这是什么情况**」：

```json
{
  "language": "python",
  "ecosystem": "pip",              // pip | poetry | conda | npm | cargo | go | ...
  "test_framework": "pytest",      // pytest | unittest | nose | jest | cargo-test | ...
  "has_tests": true,
  "runtime_needs": {
    "tty": false,                  // 交互式终端（PyInquirer=true）
    "gpu": false,
    "network": false,              // 测试是否要联网
    "external_services": [],       // 数据库、redis 等
    "system_packages": ["libxml2"] // 需要 apt 装的
  },
  "size": {"files": 25, "loc": 1329, "test_cases_est": 28},
  "suitability": "good",           // good | hard | unsuitable
  "suitability_reason": "standard python library with pytest"
}
```

**这是纯确定性探测**（读文件、grep 特征、看 CI 配置），**不用 agent**。探测手段：

- 语言/生态：看 `pyproject.toml`/`package.json`/`Cargo.toml`/`go.mod`
- 测试框架：看依赖声明 + 测试文件的 import
- `tty` 需求：grep 测试代码里的 `pty`/`pexpect`/`termios`/`ptyprocess`（PyInquirer 就是这样能被提前识别的）
- `system_packages`：看 CI workflow 里的 `apt-get install`
- `has_tests`：有没有测试目录

### 2.2 Profile 驱动后续的每一个决策

画像出来之后，它**驱动整条流水线的形状**：

```
profile  ──┬──▶  选 LanguageAdapter        （AST 扫描、测试解析用哪套规则）
           ├──▶  选走哪条子图              （good/hard/unsuitable 走不同路径）
           ├──▶  组装 agent 的 prompt/tools （告诉 agent 这仓库要 TTY / 要 GPU）
           ├──▶  选 gate 规则集            （不同语言的 start.md 校验规则不同）
           └──▶  申请资源                  （要 GPU 就路由到有 GPU 的 lane）
```

**新增一种「情况」= 加一个 profile 分支 + 对应的 adapter/gate，而不是改核心代码。** 这就是泛化。

### 2.3 `suitability` 三分区：让不适配的仓库提前出局

| suitability | 判据 | 动作 |
|---|---|---|
| `good` | 标准可无头测试 | 走完整流水线 |
| `hard` | 需要 TTY/GPU/外部服务，但**可能**能处理 | 走特殊子图（注入对应能力），或降优先级 |
| `unsuitable` | 无测试 / 测试本质上需要人工交互 | **在 profile 阶段就拒绝**，不进 agent |

**PyInquirer 应该在这里就被判 `hard` 或 `unsuitable`**——它需要 TTY 且测试硬绑终端渲染。现在要白烧 35 分钟 agent1 才发现，画像阶段 grep 一下 `ptyprocess` 就知道了。

> 这不是取代 agent 的判断，而是**给 agent 省下一次注定失败的尝试**。agent 仍可推翻画像（比如 `hard` 里其实能跑的），但默认路径变了。

---

## 3. 五个泛化抽象层

这是「多 Agent 框架」区别于「几个 agent 拼在一起」的地方。每一层都遵循同一模式：**接口 + 一个实现 + 留好扩展位**。

> **关键判断（避免过度工程）**：当前 1000 个候选仓库**全是 Python**。所以每一层都**只实现当下需要的那一个**，接口留好但**不现在就写第二个实现**。泛化是「让加第二个实现变成加代码而不是改代码」，不是「现在就支持五种语言」。

### 3.1 `LanguageAdapter` —— 语言/生态泛化（留接口，只实现 Python）

把散在各处的语言假设收进一个接口：

```python
class LanguageAdapter(Protocol):
    language: str
    def scan_ast(self, repo: Path) -> ApiInventory: ...        # 现 SCANNER_CODE
    def detect_test_files(self, repo: Path) -> list[str]: ...   # 现 is_test_file
    def infer_package_files(self, repo: Path) -> list[str]: ...
    def parse_test_output(self, text: str) -> TestReport: ...    # 现 pytest 正则
    def default_base_image(self) -> str: ...                     # 现 python:3.11-slim
    def dataset_tags(self) -> list[str]: ...                     # 现写死 "python"
```

- **现在**：把现有 Python 代码原样搬进 `PythonAdapter`，行为不变，接口留好
- **将来**：加 JS/Rust/Go 就是新写一个 `*Adapter`，核心流水线一行不改

**收益立竿见影的一点**：`parse_test_output` 抽出来后，pytest 之外的 unittest/nose 只需在 `PythonAdapter` 内部多加一条解析规则，不用碰 pipeline。这是**同一语言内**就能吃到的泛化红利。

### 3.2 `ExecutionBackend` + `CapabilityProbe` —— 执行环境泛化

`Executor`（local/ssh）已经做了。补一个**能力探测**：pipeline 启动时探测目标机**能做什么**，动态调整。

```python
class Capabilities:
    has_docker: bool          # 无 docker 则用 podman / 直接 venv
    has_gpu: bool             # 决定 gpu 类仓库能不能在这跑
    has_network: bool         # 决定要不要走代理
    max_parallel: int         # 决定 tp/pp 上限
    can_pull_images: bool     # 05 文档实测：[server] 是 False，得用 crane
```

**为什么重要**：`05` 文档踩的坑（docker 不能 pull、容器碰不到宿主代理）本质都是「pipeline 假设了目标机的能力」。能力探测让 pipeline **先看清环境再决定怎么跑**，而不是撞了才知道。

### 3.3 `ConditionalGraph` —— 阶段图支持条件路由

现在的声明式图是**固定的边**。泛化要让**边可以带条件**，从而 profile 不同走不同子图：

```python
StageSpec(
    name="env_solve",
    edges=[
        Edge(on="success", to="ast_scan"),
        Edge(on="success", to="ast_scan", when="profile.language=='python'"),
        Edge(on="success", to="js_ast_scan", when="profile.language=='javascript'"),
        Edge(on="failure", to="triage"),
    ],
)
```

- `good` 仓库走完整 gate 链
- `hard` 仓库（要 TTY）走注入了 `pty` 能力的子图，或直接进 triage
- 无测试的仓库根本不进 `env_solve`

**图仍然是确定的、可测的、免费的**（原则见 §7）。条件路由不引入 orchestrator agent——**路由由 profile 数据 + 图规则决定，不由模型现场决定**。

### 3.4 `AgentSpec` —— agent 契约 + profile 驱动组装

agent 不再是写死「你是 agent1」。它的 prompt、工具、约束由 **profile 动态组装**：

```python
@dataclass(frozen=True)
class AgentSpec:
    name: str
    prompt_template: Path          # 骨架
    prompt_injectors: list[Callable[[Profile], str]]  # profile 驱动的动态段
    tools: list[str]
    output_schema: dict            # provider 强制校验
    gate: Callable                 # 确定性验收闸门（必填！见 §5）
    model_tier: str                # cheap | standard | strong
    max_steps: int
    max_attempts: int
```

**`prompt_injectors` 是泛化的关键**。同一个 `env_solve` agent：

- 遇到 `system_packages: [libxml2]` 的仓库 → 注入「记得 apt-get install libxml2」
- 遇到 `network: true` 的仓库 → 注入「测试需要联网，用 --network=host」
- 遇到 `tty: true` 的仓库 → 注入「测试需要伪终端，考虑 script/unbuffer 包一层，若无法解决则如实报告」

现在这些全靠 agent 自己摸索（摸不出来就撞墙）；profile 驱动的注入让 agent **一开始就知道自己面对的是什么情况**。

### 3.5 `GateRegistry` + `ProviderRegistry` —— 校验与模型的泛化

**Gate 按 profile 选**：Python 库的 start.md 校验规则、CLI 工具的、web 项目的各不相同。`GateRegistry` 按 `(language, repo_type)` 返回对应的 gate 规则集——但所有 gate 仍**和 pipeline 最终校验共用同一份常量**（§5，防漂移）。

**Provider 分档**（`05` 已实测成本）：

| 档位 | 用在哪 | 一行切换 |
|---|---|---|
| `cheap` | `profile`、`triage`、`solve_probe` | `--tier-cheap deepseek-chat` |
| `standard` | `env_solve`、`spec_draft` | `--tier-standard deepseek-chat` |
| `strong` | `spec_review` | `--tier-strong deepseek-reasoner` |

`ProviderRegistry` 让「换模型」和「混用多模型」都变成配置。DeepSeek/Claude/Codex provider 已存在，抽象成注册表即可。

---

## 4. 目标架构全景

```
     ┌──────── 离线，跑一次 ────────┐
     │ PlanAgent: bmk → spec_schema │  产出 gate 和 prompt 都从它生成
     └──────────────┬───────────────┘
                    ▼
  [agent0_discover]  ← 最后才开（§6 阶段四）
        │
        ▼
  ┌─────────────────────── 声明式条件图 ───────────────────────┐
  │                                                            │
  │  profile(D)                                                │
  │     │  suitability                                         │
  │     ├── unsuitable ──▶ 直接拒绝（记录原因）                 │
  │     ├── hard ────────▶ 特殊子图 / 降级                      │
  │     └── good ─────────▶ env_solve(A)                        │
  │                            │                               │
  │  env_solve(A) ──▶ ast_scan(D) ──▶ spec_draft(A) ──▶ ...    │
  │      │ ✗              [LangAdapter]      │ ✗                │
  │      ▼                                   ▼                  │
  │   triage(A廉价)                    spec_gate(D)             │
  │      │  category                        │报错转发回 spec_draft│
  │      ├── repo_unsuitable ──▶ 丢弃                           │
  │      ├── agent_output_bad ──▶ 退回重试（注入 hint）         │
  │      └── infra_flake ──▶ 原地重试                           │
  │                                                            │
  │  ... ──▶ spec_review(A) ──▶ materialize(D) ──▶ leak_audit(D)│
  │  ──▶ dry_run(D) ──▶ solve_probe(A) ──▶ finalize(D)         │
  │           ⭐质量门禁            ⭐难度标定                    │
  └────────────────────────────────────────────────────────────┘

  (A)=Agent   (D)=确定性   [LangAdapter]=语言适配点
```

### 节点清单（11 个中只有 5 个是 agent）

| # | 节点 | 类型 | 干什么 | 现状 |
|---|---|---|---|---|
| 0 | `profile` | D | **画像：识别语言/框架/运行时需求/可适配性** | ❌ 新增（泛化核心） |
| 1 | `env_solve` | **A** | = 现 agent1，clone/build/跑测试 | ✅ |
| 2 | `ast_scan` | D | 经 LanguageAdapter 扫公开 API | ✅（待抽象） |
| 3 | `spec_draft` | **A** | = 现 agent2，写 start.md | ✅ |
| 4 | `spec_gate` | D | 结构校验闸门（共用常量） | 🟡 半有 |
| 5 | `spec_review` | **A**(strong) | 语义覆盖 + 泄漏审查 | ❌ 新增 |
| 6 | `materialize` | D | 落盘 + docker build/save | ✅ |
| 7 | `leak_audit` | D | 答案泄漏审计（静态） | ❌ 新增 |
| 8 | `dry_run` | D | **⭐ oracle 当假 agent，reward>=1.0** | ❌ **最致命缺口** |
| 9 | `solve_probe` | **A**(cheap) | **⭐ 真 agent 试做，测可解性+难度+行为泄漏** | ❌ 新增 |
| 10 | `triage` | **A**(cheap) | 失败分诊：重试/拒绝/基础设施 | ❌ 新增 |
| 11 | `finalize` | D | 入库 | ✅ |

---

## 5. 不变的底线：每个 agent 必须有确定性闸门

泛化**放大了**质量风险——支持越多情况，越容易在某个边角情况里悄悄产出烂数据。所以泛化的同时，`05` 文档的四条原则一条都不能松，尤其这条：

> **每个 agent 都必须配一个确定性的验收闸门。没有 gate 的 agent 不许进流水线。**

```
Agent 产出  →  确定性 Gate 校验  →  失败则把 Gate 报错原文喂回 Agent 重试
```

- Gate 和 pipeline 最终校验**共用同一份常量**，否则漂移（`spec_gate` 已这样做，实证首过率 25%→100%）
- Gate 报错必须**可执行**（「缺 X，加上」，不是「格式不对」）
- `AgentSpec.gate` 是**必填字段**，从类型上强制

**两道最关键的质量门禁（现在完全没有）：**

### 5.1 `dry_run` —— ⭐ 最优先，不做这个其余全是空中楼阁

抄 NLFactory2 的 `AgentDryRun`：把 oracle 拷进 workspace 跑 `test.sh`，`reward>=1.0` 才算数。一次性抓出：`test.sh` 计分错、`reference/` 漏 fixture、镜像缺依赖、oracle 拷贝漏文件——**这些现在全部会静默进入数据集**。

**现有的 4 个「完整实例」，一个都没被 dry_run 验证过。**

### 5.2 `solve_probe` —— 唯一能测「可解性」的手段

`dry_run` 只证明「放答案能过测」。它证明不了「不看答案能不能做出来」。让真 agent（**故意用便宜/弱模型**）只看 start.md 试做 N 次：

| N 次通过率 | 判定 |
|---|---|
| 0/N | 信息不足/过难 → 不入库 |
| 1/N ~ (N-1)/N | **难度合适** ✅，`difficulty = 1 - pass_rate` |
| N/N | 🚨 疑似答案泄漏 → 深查，确认则丢弃 |

**「全对」比「全错」更危险**：弱 agent 不实现就能过测 = 一定泄漏了，会污染 benchmark 可信度。

---

## 6. 落地路线（严格按性价比）

### 阶段一：封死末端（最高优先级，与泛化无关但必须先做）

| 任务 | 类型 | 价值 |
|---|---|---|
| `dry_run` | D | ⭐⭐⭐ 从「未验证产出」变成「验证过的产出」 |
| `leak_audit` | D | ⭐⭐⭐ benchmark 的生死线 |
| `spec_gate` 提升为强制节点 | D | ⭐⭐ 堵住「agent 不自检」的漏洞 |

**验收**：拿现有 4 个实例跑 dry_run。**预测会挂至少 1 个**——挂了说明这步救了数据集。

### 阶段二：泛化地基（本方案新增的重心）

| 任务 | 类型 | 价值 |
|---|---|---|
| `profile` 画像阶段 | D | ⭐⭐⭐ **泛化的入口**，让系统「看得见情况」 |
| `LanguageAdapter` 抽象（只实现 Python） | 框架 | ⭐⭐ 收拢所有语言假设，将来加语言不改核心 |
| `ConditionalGraph` 条件路由 | 框架 | ⭐⭐ profile 驱动走不同子图 |
| `CapabilityProbe` 能力探测 | D | ⭐⭐ 先看清环境再跑，避免 `05` 那类坑 |
| `triage` 失败分诊 | A(cheap) | ⭐⭐ 一次失败就判死不适配仓库，省 30 分钟/次 |

**验收**：让 profile 提前识别出 PyInquirer 需要 TTY，在进 agent 前就判 `hard`/`unsuitable`。

### 阶段三：提质 + agent 契约化

| 任务 | 类型 | 价值 |
|---|---|---|
| `solve_probe` | A(cheap) | ⭐⭐⭐ 测可解性/难度/行为泄漏 |
| `spec_review` | A(strong) | ⭐⭐ 语义覆盖，补 NLFactory2 的 SpecCoverageCheck |
| `AgentSpec` + `prompt_injectors` | 框架 | ⭐⭐ agent 按 profile 动态组装，可插拔 |
| `ProviderRegistry` 模型分档 | 框架 | ⭐ 省钱，混用多模型 |

### 阶段四：上产能

| 任务 | 前置 | 价值 |
|---|---|---|
| 跑 `--limit 20+` 全新仓库 | 阶段一二 | 得到**真实成品率 + 各 profile 的分布** |
| `agent0_discover` | 真实成品率已知 | ⭐⭐ 这时才知道「要找多少仓库才够」 |
| 第二个 `LanguageAdapter`（JS/Rust） | 有真实多语言需求时 | 按需，不提前做 |
| PlanAgent（bmk → spec_schema） | — | ⭐ `new_idea.txt` 原始设想，离线跑一次 |

---

## 7. 四条原则（泛化不能违背，全部来自实证）

### 原则一：对模型的约束必须是**硬机制**

| 无效（劝） | 有效（硬机制） | 实证 |
|---|---|---|
| 「请收手，输出失败 JSON」 | `tool_choice="none"` | 提醒无效，收走工具后第 78 步主动放弃 |
| prompt 里描述该有哪些章节 | 给它能自己跑的 checker | 首过率 25%→100% |
| 「不要写太长」 | `append` + 报错告诉它怎么做 | 截断失败 12→0 |

### 原则二：每个 agent 必须配确定性闸门（见 §5）

### 原则三：错误消息是给模型看的 API

`invalid JSON` → 瞎猜；`参数在 N 字符处被截断，请切成 ≤8000 字符用 append 分次写` → 正确恢复。

### 原则四：重试要看失败性质

| 失败类型 | 重试价值 | 做法 |
|---|---|---|
| 仓库内在不适配（TTY/依赖腐烂） | 零 | `max_attempts=1`，triage 立刻判死 |
| agent 自己输出有毛病 | 高 | `max_attempts=3` + 错误转发 |
| 基础设施抖动 | 高且便宜 | provider 层重试 |

> **泛化让原则四更重要**：情况越多，失败种类越多，triage 的分诊质量直接决定烧多少钱。

---

## 8. 明确不做的事（避免过度工程）

| 不做 | 为什么 |
|---|---|
| ❌ manager agent 动态决定流程 | 声明式条件图已解决，图是确定/可测/免费的 |
| ❌ 现在就写第二个 LanguageAdapter | 候选全是 Python，先留接口。有真实需求再做 |
| ❌ 多 agent 辩论写 start.md | 确定性 checker 已把首过率打到 100%，辩论是更贵的同义反复 |
| ❌ `dry_run` 之前做 agent0 | 下游没门禁，找再多仓库都是未验证产出 |
| ❌ 用 LLM 做 profile 画像 | 画像是确定性探测（读文件/grep），不需要模型 |
| ❌ 一上来支持 GPU/web/微服务全谱系 | 先把 profile 框架搭好，按真实遇到的情况逐个加分支 |

---

## 9. 风险

| 风险 | 对策 |
|---|---|
| `profile` 画像误判 | 画像只改**默认路径**，agent 仍可推翻；误判最多多跑一次 |
| `dry_run` 会大幅降低成品率 | **这是好事**——早发现总比数据集烂掉好 |
| 泛化引入过度抽象 | 每层只实现一个，接口留好但不写第二个实现 |
| 条件图复杂度失控 | 条件只读 profile 数据，不含副作用；图仍全程可单测 |
| 隧道不稳 | 阶段一之前落实常驻代理（已被杀 3 次） |
| 成品率外推不可靠 | 阶段四先跑 20+ 全新仓库，且看各 profile 分布 |

---

## 10. 一句话总结

**泛化 = 让系统先「看得见这是什么情况」（profile），再「为不同情况选不同路径」（条件图 + 适配层），而每条路径的每个 agent 都配一道确定性闸门。**

不是加更多 agent，而是：

- **1 个新的确定性入口**（`profile`）让系统看得见输入的多样性
- **5 个抽象层**（LanguageAdapter / CapabilityProbe / ConditionalGraph / AgentSpec / GateRegistry）让「加一种情况 = 加代码而非改代码」
- **5 道闸门**（3 确定性 + 2 agent）守住质量底线

> 最重要的两句，顺序不能反：
> 1. **`dry_run` 不做，其余全是空中楼阁**——现有 4 个实例一个都没验证过。
> 2. **`profile` 是泛化的入口**——没有它，系统永远只能对着 PyInquirer 那样的仓库撞墙半小时。
