# NLFactory2 工厂介绍(czy 版)

> 路径:`/volume/pt-coder/users/czy/NLFactory2`(远端主机 `fwj-sj` / `sj-0`,git 初始提交 `80e605c`)
> 一句话:这是把**一个 GitHub 仓库 URL** 自动变成一个 **nl2repobench 风格 instance** 的流水线工厂。

> 说明:czy 目录下没有单独叫 `nl2repo` 的项目,真正干这件事的就是 `czy/NLFactory2`。它是从 kka 的 NLFactory2 复制来的一份副本(代码里仍硬编码了不少 `[workdir]/...` 路径,见第 6 节)。

---


## 1. 它解决什么问题

我们的目标:**给一个 GitHub 网址,快速、自动地造出和 nl2repobench 一模一样的 instance。**

NLFactory2 就是这个"造题机器":输入一批仓库 URL,输出一批可直接入库的 Harbor 任务(`task.toml` + `instruction.md` + `environment/` + `tests/` + `solution/oracle`),布局与 nl2repobench 完全对齐。

它的核心思路很朴素:

```text
真实仓库能通过它自己的测试  ──▶  那就把【源码】藏成"标准答案(oracle)",
                                把【测试】藏成"评分依据(reference)",
                                再用大模型把仓库的公开 API 写成一份自然语言题面 start.md
                              ──▶  一道"从零重建这个库"的题就成了
```

**只有写 `start.md` 这一步用大模型,其余全是确定性的规则代码。**

---

## 2. 十一段流水线(一个 item 的一生)

```text
RepoSelect → Clone → EnvSolve → OracleRun → ASTInventory → SpecDraft
   → SpecCoverageCheck → EnvBuild → AgentDryRun → FailureTriage → Finalize
```

| 阶段 | 干什么 | 用模型? |
|------|--------|:---:|
| **RepoSelect** | 校验 URL、解析出 `owner/repo`、`repo_name` | 否 |
| **Clone** | `git clone --depth 1`(本地路径则直接拷),去掉 `.git` 等 | 否 |
| **EnvSolve** | **规则推断环境**:Python 版本、base 镜像、安装/测试命令、打包文件、测试文件、fixture | 否 |
| **OracleRun** | 远端 `docker build` 仓库镜像 + 跑测试,**验证仓库自己能过测**(过不了就淘汰) | 否 |
| **ASTInventory** | 用 AST 扫出**公开 API 清单**(类/函数/签名/docstring/行为)+ 统计测试用例数 | 否 |
| **SpecDraft** | ⭐ **用大模型把 API 清单写成 `start.md`**(先规则生成草稿,再让模型润色,失败回退规则版) | **是** |
| **SpecCoverageCheck** | 校验 `start.md`,若漏了公开 API 就**让模型修复**(仍失败则规则重建) | **是** |
| **EnvBuild** | 落盘整套 instance 文件 + `docker build` 出**任务镜像**(从 oracle 镜像出发,清空 workspace,塞入 start.md) | 否 |
| **AgentDryRun** | **用 oracle 当"假 agent"**:把标准答案拷进 workspace 跑 `test.sh`,必须拿满分(`reward>=1.0`) | 否 |
| **FailureTriage** | 失败分诊:按重试上限把 item 退回 `EnvSolve` / `SpecDraft` / `AgentDryRun`,或放行到 Finalize | 否 |
| **Finalize** | 成功则把 instance 拷进 `dataset_root`、`docker save` 出镜像 tar、写结果 JSONL | 否 |

产物落在 `.work/items/<task_id>/`,每阶段一个 json,便于断点续跑与排查。

---

## 3. 这些"藏答案 / 造题面"的动作在哪段代码

理解工厂,盯住三件事:**产物落盘、start.md 生成、自检**。

### (a) 产物落盘 —— `repo_pipeline.py: write_task_files()`

一次性写出与 nl2repobench 对齐的整套文件:

- `environment/start.md`(SpecDraft 产出的题面)
- `environment/Dockerfile`(从 oracle 镜像出发,`rm -rf /workspace`,`COPY start.md`)
- `instruction.md`(固定模板,与 nl2repobench 一字不差)
- `task.toml`(作者标 `GitHub`,tags 带 `0-to-1`/`github`/`python`/`<repo_name>`)
- `tests/config.json`(`pro_name` / `test_case_count` / `test_commands` / `test_files` / `package_files` / `fixture_files`)
- `tests/test.sh`(内置的健壮版评分脚本,按节点级 PASSED/FAILED 精确计分)
- `solution/oracle/`(仓库源码,**排除测试文件**)—— 由 `copy_solution_tree()` 拷贝
- `tests/reference/`(只含挑中的测试/打包/fixture 文件)—— 由 `copy_reference_subset()` 拷贝

> 关键区分:**oracle = 源码不含测试;reference = 只含测试和打包文件**。评分时 test.sh 把 reference 放回 workspace,再考 agent 的源码。

### (b) start.md 生成 —— `stages/spec_draft/stage.py` + `prompts/generate_files_from_spec.md`

1. 先用规则模板 `render_native_start_md()` 生成一版草稿;
2. 把 **spec(选中的 API 清单)+ inventory(AST 扫描结果)** 填进 prompt 模板,交给大模型;
3. 模型**只返回 JSON**:`{"files": {"environment/start.md": "..."}}`;
4. 用 `validate_start_md()`(调 `try_pipeline.linter`)做结构校验:章节骨架、目录树连接符、Core API 覆盖率、禁泄题……
5. 校验通过用模型版,否则回退规则版。

prompt 里对模型的硬要求(节选):只用 spec/inventory 里的事实、不许泄露 oracle/测试/宿主路径、只能用 `##` 标题、目录树用 `├──`、必须覆盖 `spec.selected_api` 里所有 API、篇幅约 700~1000 行。

### (c) 自检 —— `stages/agent_dry_run/stage.py`

把 `solution/oracle`(标准答案)当成 agent 的作答,拷进 workspace 跑 `solve.sh && test.sh`,**必须 `reward >= 1.0`**。这一步保证:题面对得上、测试挑得对、环境装得好。过不了就进 FailureTriage 重试或淘汰。

---

## 4. 怎么用它给一个 GitHub URL 造 instance(操作指南)

### 4.1 准备输入

**方式一(推荐):JSONL,一行一个仓库**

```jsonl
{"url": "https://github.com/pallets/click"}
{"full_name": "pydantic/pydantic"}
```

支持的键:`url` / `html_url` / `clone_url` / `full_name`。也兼容纯文本(一行一个 URL)。

**方式二:auto 模式**,从 GitHub Search 自动发现 Python 仓库(`--input-mode auto --auto-max-instances N`)。

### 4.2 启动命令(GLM sidecar 版,单机小批量示例)

> 启动脚本 `run_nlfactory2_pipeline.sh` 里的 `ROOT`/`TRY_ROOT` 等仍指向 kka 目录,直接跑需要那些路径可达;若要纯用 czy 副本,需先改脚本里的路径(见第 6 节)。

```bash
cd [workdir]/try          # 脚本约定的工作目录

export SIDECAR_API_KEY=...                  # 模型密钥

./run_nlfactory2_pipeline.sh \
  --input-mode self \
  --repo-jsonl /path/to/repos.jsonl \       # ← 你的 GitHub URL 列表
  --dataset-root /path/to/output/NLFactory2 \   # ← instance 输出目录
  --image-archive-dir /path/to/images \         # ← 镜像 tar 输出目录
  --generator-provider cc_glm_sidecar \
  --model glm-5.2 \
  --tp 8 --pp 4 --concurrency 4 \           # 并行度(见 4.4)
  --generator-timeout 300 \
  --rerun
```

Codex SDK 版把 `--generator-provider codex_sdk --model gpt-5.4` 换上即可。

### 4.3 只想快速试一个仓库

- 用一行 JSONL + `--limit 1`;
- 想跳过"造完再自检"可用 `--agent-dry-run-provider skip`(会更快,但不保证质量);
- 想强制重跑用 `--rerun`。

### 4.4 并行参数(注意:tp/pp 是流水线调度,不是模型并行)

- `--tp N`:N 条独立流水线 lane;
- `--pp M`:每条 lane 最多 `M+1` 个在途 item(同 lane 同阶段一次只跑一个,不同阶段可并发);
- `--concurrency` / `--generate-concurrency`:generate 阶段的并发上限;
- 新 item 进全局队列,分配给当前负载最低的 lane。

### 4.5 质量/过滤阈值(常用)

| 参数 | 默认 | 含义 |
|------|------|------|
| `--max-python-loc` | 40000 | 仓库 Python 代码行上限 |
| `--min-public-api-nodes` / `--max-public-api-nodes` | 50 / 1500 | 公开 API 数量下/上限 |
| `--max-core-api-entries` | 60 | start.md Core API 最多条目 |
| `--min-start-lines` / `--max-start-lines` | 700 / 2600 | start.md 篇幅 |
| `--max-oracle-runtime-sec` | 600 | oracle 跑测超时(太慢的仓库淘汰) |
| `--max-env-retries` / `--max-spec-retries` / `--max-dry-run-retries` | 1 / 1 / 0 | 各类重试上限 |

### 4.6 产物在哪

- instance:`<dataset-root>/<task_id>/`(task_id 形如 `nlfactory2-<repo_name>` 或带 hash)
- 镜像 tar:`<image-archive-dir>/<task_id>.tar`
- 结果日志:`nlfactory_results.jsonl` / `nlfactory_build_results.jsonl` / `nlfactory_errors.jsonl`
- 成功 item 的 `status` 会是 `bingo`

---

## 5. 代码地图(想改哪块看哪里)

```text
nlfactory/
├── cli.py                 # 命令行参数(全部开关都在这)
├── config.py              # 默认路径/镜像/模型常量(← 大量 kka 硬编码)
├── scheduler.py           # tp/pp/lane 流式调度器
├── repo_pipeline.py       # ⭐ 环境推断 + 落盘 write_task_files + 远端 build/test
├── repo_source.py         # 输入源:self/auto,解析仓库身份
├── local_repo_probe.py    # ⭐ AST 扫描,build_inventory / 数测试用例
├── remote.py              # SSH/scp 到远端 docker 机(sshpass)
├── artifacts.py           # .work/items/<id>/ 读写
├── providers/             # 模型 provider:base / cc_glm_sidecar / codex_sdk
└── stages/                # 每个阶段一个目录(repo_select/clone/.../finalize)
prompts/generate_files_from_spec.md   # ⭐ 写 start.md 的模型 prompt 模板
run_nlfactory2_pipeline.sh            # 启动脚本(设 PYTHONPATH,-m nlfactory)
```

> `stages/` 里还残留旧 NLFactory 的阶段(`probe`/`filter`/`build`/`generate`/`materialize`/`verify`/`archive`/`report`/`spec_prompt`),NLFactory2 的 repo-list 主链路走的是上面第 2 节那 11 个阶段。

---

## 6. 重要注意点 ⚠️

1. **路径硬编码在 kka 下**:`config.py` 把 `ROOT`、`DATASET_ROOT`、镜像目录、sshpass 等默认值都写成 `[workdir]/...`;`run_nlfactory2_pipeline.sh` 也指向 kka 的 venv/uv/SDK。**若要用 czy 副本独立运行,需把这些路径改到 czy(或你自己的)目录,或用命令行参数覆盖。**(按当前"不修改 kka 目录"的要求,应改 czy 副本或传参,而不是动 kka。)

2. **依赖远端 docker 机**:`OracleRun`/`EnvBuild`/`AgentDryRun`/`Finalize` 都通过 SSH 到 `--remote-host`(默认 `[docker-host]`)执行 `docker build/run/save`,需要 sshpass 免密和可用的 docker 主机。

3. **依赖外部 linter**:`start_md_quality.py` 从 `[workdir]/try` 导入 `try_pipeline.linter` 来校验 start.md,这个包不在本仓库里,迁移时要一并带上。

4. **两个模型阶段可分别配置**:`--spec-draft-*` 和 `--coverage-*` 各自有 provider/model/api-key/api-base/max-tokens,可用不同模型和密钥。

5. **成功判据严格**:一个 item 只有走完 `env_built` + `dry_run_passed`(oracle 自检满分)+ 镜像归档成功,才记 `bingo` 入库;任何一步失败会被分诊重试或淘汰,保证入库质量。

---

## 7. 一图总结

```text
repos.jsonl (GitHub URLs)
        │
        ▼
┌─────────────────────────── NLFactory2 ───────────────────────────┐
│ RepoSelect→Clone→EnvSolve→OracleRun→ASTInventory                  │
│                                    │                              │
│                                    ▼                              │
│                        SpecDraft(模型写 start.md)                 │
│                                    │                              │
│                        SpecCoverageCheck(模型补漏)               │
│                                    │                              │
│         EnvBuild(落盘+build镜像)→AgentDryRun(oracle自检满分)     │
│                                    │                              │
│                     FailureTriage(重试/放行)→Finalize            │
└──────────────────────────────────┬───────────────────────────────┘
                                    ▼
        与 nl2repobench 一模一样的 instance + 镜像 tar
        (task.toml / instruction.md / environment / tests / solution/oracle)
```
