# Harbor 数据集 与 Harbor-Eval 评测系统介绍

> 涉及两个目录(远端主机 `fwj-sj` / `sj-0`,均在 kka 下,本文只做只读介绍):
> - `[workdir]/harbor` —— **Harbor 框架**(评测引擎 + 一堆数据集)
> - `[workdir]/harbor-eval` —— **Harbor-Eval**(在物理机/SiFlow 上批量跑评测的编排层)

一句话理清三者关系:

```text
NLFactory2(造题工厂) ──▶ harbor/datasets(题库) ──▶ harbor-eval(把题目发到物理机上让 agent 做并打分)
     造 instance             存 instance             跑评测 + 出报告
```

---

# 第一部分:Harbor 是什么

**Harbor** 是 [Terminal-Bench](https://www.tbench.ai) 团队做的**智能体/大模型评测框架**(开源,`harborframework.com`)。核心能力:

- **评测各种 agent**:Claude Code、OpenHands、Codex CLI、Terminus-2 等;
- **对接标准 benchmark**:SWE-Bench、Terminal-Bench、Aider Polyglot……;
- **大规模并行**:通过 Daytona / Modal / E2B / 远程 Docker,在成千个环境里并行跑;
- **产出 RL rollout 数据**。

它靠 `uv` 启动 CLI,靠 `docker`(通常是**远程物理 docker 机**,开发机自己起不了)执行任务环境。

最基本的用法:

```bash
uv run harbor run \
  --dataset terminal-bench@2.0 \
  --agent claude-code \
  --model anthropic/claude-opus-4-1 \
  --n-concurrent 4
```

## Harbor 仓库结构(重点目录)

```text
harbor/
├── src/harbor/          # CLI 主体
│   ├── agents/          # agent 实现(claude-code / terminus_2 / oracle / nop ...)
│   ├── environments/    # 执行环境(docker / daytona / modal / e2b / gke ...)
│   ├── cli/             # 命令(run / datasets / trials / tasks / adapters ...)
│   └── ...
├── adapters/            # ⭐ 90+ 个 benchmark 适配器(把外部 benchmark 转成 Harbor 任务)
├── datasets/            # ⭐ 数据集(题库),见第二部分
├── trials/              # 评测运行的产物
├── registry.json        # 数据集/任务注册表(13MB)
├── AGENTS.md / CLAUDE.md# 框架说明(给 agent 看的)
└── README.md            # 上手教程(uv/docker/物理机/跑评测)
```

`adapters/` 里有近百个基准的适配器(`aider_polyglot`、`bigcodebench_hard`、`ds1000`、`evalplus`、`gaia`、`swe`…),说明 Harbor 是一个通用评测底座,nl2repo 只是其中一类任务。

---

# 第二部分:harbor/datasets —— 题库

`harbor/datasets/` 下并列放着**多个数据集**,每个数据集是一批 Harbor 任务实例(结构见《01_nl2repobench数据集介绍.md》)。当前清单:

| 数据集 | 实例数 | 是什么 |
|--------|-------:|--------|
| `denovoswe` | ~3675 | denovo SWE 类任务(规模最大) |
| `NLFactory` | ~580 | 第一代 NL2Repo 工厂产出 |
| `swe2nl0704` | ~373 | SWE → NL 转换任务(0704 批次),nl2repo 布局的参照原型 |
| `nl2repobench_verified` | 105 | ⭐ **验证过**的 nl2repobench(经 oracle 自检筛过) |
| `nl2repobench` | 103 | ⭐ 原始 nl2repobench(103 个 0-to-1 造库题) |
| `swesmith_2_nlrepo_8k` | ~77 | swesmith 转 nl2repo(8k 批次) |
| `NLFactory2` | ~30 | ⭐ 第二代工厂(repo-list 输入)产出 |
| `swesmith` | ~18 | SWE-smith 任务 |
| `nl2reposelfmake` | 2 | 自制小样 |
| `NLFactory3` / `TeamFactory` / `NLFactory2_firstlink_test` | 0 | 空目录 / 占位 / 测试 |

要点:

- **`nl2repobench` vs `nl2repobench_verified`**:后者是前者跑过 oracle 自检、确认"标准答案能满分通过"后的**可信子集**。正式评测用 verified 版更稳。
- **同一套任务格式**:无论哪个数据集,单个实例都是 `task.toml + instruction.md + environment/{Dockerfile,start.md} + tests/ + solution/oracle` 这套 Harbor 布局。
- **我们的工厂产物**落在 `NLFactory2/`,目标是让它的质量/数量逼近 `nl2repobench_verified`。

---

# 第三部分:harbor-eval —— 批量评测编排层

`harbor-eval` 是**架在 Harbor 之上的一层运维/编排工具**,专门解决"怎么把一个数据集,发到物理机上,用某个 agent + 某个模型服务,批量跑完并自动出分"。

它的默认模式:

```text
Terminus-2(agent) → OpenAI 兼容的模型站点 → 在物理机 docker 上做 Terminal-Bench / nl2repo 任务 → 汇总打分
```

推荐后端 `harbor.backend: siflow_job`:**本地只负责提交**,真正的 Harbor 控制进程跑在 SiFlow 任务里,做题容器跑在 `host_ip` 指定的物理机上。

## 3.1 目录结构

```text
harbor-eval/
├── README.md                 # ⭐ 快速启动教程(run.yaml 全流程)
├── bin/
│   ├── pipeline.py           # ⭐ 主入口:按 --steps 执行编排
│   ├── harbor_run.py         # 实际调用 harbor 跑评测
│   ├── init_run_yaml.py      # 生成 run.yaml 模板
│   ├── model_service_*.py    # 拉起/销毁/等待 模型服务
│   ├── litellm_service_*.py  # LiteLLM 代理服务管理
│   └── harbor_clean_remote_docker.py  # 清理远程 docker
├── common.py / ops.py        # 核心逻辑(ops.py 127KB,编排/提交/汇总都在这)
├── harbor_task_backend.py    # 任务后端(SiFlow/物理机对接)
├── harbor_runner_deps.py     # 运行依赖
├── datasets/
│   └── nl2repobench-oracle-to-1/   # nl2repo 的 oracle 基线数据(逐库:sklearn/six/emoji...)
├── runs/                     # 各次评测的 run 目录(run.yaml + 结果)
├── skills/                   # ⭐ 评测运维技能(见 3.4)
├── analysis/                 # 结果分析
└── patch/ vendor/ scripts/   # 补丁/第三方/脚本
```

## 3.2 一次评测怎么跑(README 流程精简版)

**① 建 run 目录 + 写 `run.yaml`**(核心配置文件):

```text
runs/my-tb2-terminus-run/run1/run.yaml
```

必改字段:

| 字段 | 含义 |
|------|------|
| `run.output_root` | 本次结果根目录 |
| `dataset.path` | 要评测的数据集路径(smoke 时 `task_limit: 1~2`,全量 `0`) |
| `jobs[].host_ip` | 真正跑评测容器的**物理机 IP**(如 `10.161.34.6`) |
| `jobs[].workers` | 单 controller 并发(常用 16 / 32) |
| `jobs[].endpoint.api_base` | 模型站点,**必须以 `/v1` 结尾**(OpenAI 协议) |
| `jobs[].endpoint.model_name` | 模型名,建议带前缀 `openai/<served-model>` |
| `jobs[].harbor.output_dir` | 该 job 输出目录 |

**② 提交前先测 endpoint**(避免 404 白跑):

```bash
BASE=".../v1"
curl -sS -H "Authorization: Bearer sk-siflow" "$BASE/models"           # 应 200
curl -sS -H "Authorization: Bearer sk-siflow" -H "Content-Type: application/json" \
  -d '{"model":"<served-model>","messages":[{"role":"user","content":"只回复ok"}],"max_tokens":8}' \
  "$BASE/chat/completions"                                             # 应 200
```

**③ 设 SiFlow 账号 + 提交**:

```bash
export SIFLOW_AK=...  SIFLOW_SK=...
export SIFLOW_ACCESS_KEY_ID="$SIFLOW_AK"  SIFLOW_ACCESS_KEY_SECRET="$SIFLOW_SK"

cd harbor-eval
python bin/pipeline.py \
  --config runs/my-tb2-terminus-run/run1/run.yaml \
  --steps harbor \
  --no-wait-harbor      # 本地提交完即退,任务在 SiFlow 继续跑
```

**④ 看分**(跑完自动生成汇总):

```text
<output_root>/jobs/<job_name>/tb2_summary/summary.json     ← 最常看
                                          /report.md
                                          /task_summary.csv
```

`summary.json` 里关注:`successes`、`attempts`、`success_rate`、`total_scores_by_run`。

## 3.3 关键概念对照

| 概念 | 作用 |
|------|------|
| **backend: siflow_job** | 本地只提交,控制侧跑在 SiFlow 任务里 |
| **物理机 host_ip + 60001 端口** | 真正 `docker run` 做题的机器(上海高配 / 龙门低配) |
| **agent: terminus-2** | 做题的智能体,走 LiteLLM/OpenAI 调用栈 |
| **model_service / litellm_service** | 可选:自动拉起模型推理服务 / LiteLLM 代理 |
| **timeout_multiplier** | 超时放大器(龙门低配开 3,上海开 1~2) |
| **workers / n-concurrent** | 并发度 |

## 3.4 内置运维技能(skills/)

harbor-eval 自带一批"评测运维技能",遇到相应场景可参考:

- `harbor-eval-load-balancing` —— 多物理机负载均衡
- `harbor-eval-physical-submission` —— 物理机提交流程
- `harbor-eval-report-generation` —— 生成评测报告
- `harbor-swe-result-analysis` / `harbor-swe-per-language-chart` / `harbor-swe-yaml-generation` —— SWE 结果分析、按语言出图、生成 yaml
- `timeout-rootcause-analysis` —— 超时根因分析

## 3.5 与 nl2repo 评测的关系

- `harbor-eval/datasets/nl2repobench-oracle-to-1/` 存了 nl2repo 各库的 **oracle 基线**数据(sklearn、six、emoji、boltons…),配合根目录的 `nl2repobench_oracle_*` 审计/汇总文本,用于验证/审计"oracle 能不能满分"。
- 换句话说:harbor-eval 既能用来**跑 agent 做题打分**,也能用来**跑 oracle 自检**、审计题目质量。

---

# 第四部分:整条链路串起来

```text
┌────────────┐   一个 GitHub URL
│ NLFactory2 │──────────────┐
│  (造题)    │              │  自动生成 instance
└────────────┘              ▼
                   ┌────────────────────────┐
                   │ harbor/datasets/       │   题库(NLFactory2 / nl2repobench /
                   │   <dataset>/<task_id>/ │   nl2repobench_verified / ...)
                   └───────────┬────────────┘
                               │  指定 dataset.path
                               ▼
                   ┌────────────────────────┐
                   │ harbor-eval (run.yaml) │   在物理机/SiFlow 上批量跑
                   │  pipeline.py --steps   │   agent=terminus-2 + 模型站点
                   └───────────┬────────────┘
                               │  调用
                               ▼
                   ┌────────────────────────┐
                   │ harbor (CLI + docker)  │   起环境 → agent 做题 → verifier 打分
                   └───────────┬────────────┘
                               ▼
                     tb2_summary/summary.json
                     (success_rate / scores)
```

**一句话**:
- **NLFactory2** 造题 → 存进 **harbor/datasets** → 用 **harbor-eval** 在物理机上批量评测 → **harbor** 引擎起环境跑 agent 并用 `test.sh` 打分 → 出 `summary.json` 报告。

---

# 附:重要注意点 ⚠️

1. **本文涉及的 harbor / harbor-eval 都在 kka 目录下**,按当前约定**只读、不修改**。要跑自己的评测,请复制 run.yaml 到你自己的 `runs/` 目录并改路径,不要改 kka 下的文件。
2. **依赖物理 docker 机**:开发机跑不了 docker,必须有物理机(60001 端口转发)+ SSH(`dind2026` / 2222)。
3. **模型站点必须 OpenAI 兼容且以 `/v1` 结尾**,`model_name` 带 `openai/` 前缀;提交前务必 curl 自测。
4. **验证版优先**:评测 nl2repo 时,`nl2repobench_verified`(自检过)比 `nl2repobench` 更可信。
5. **敏感信息不入 YAML**:AK/SK、docker PAT 用环境变量传,勿写进 run.yaml、勿外传。
