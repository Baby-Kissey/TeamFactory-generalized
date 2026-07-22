# nl2repobench 数据集介绍

> 路径:`[workdir]/harbor/datasets/nl2repobench`(远端主机 `fwj-sj` / `sj-0`)
> 一句话:这是我们要**复刻**的目标产物 —— 一批"从零造项目"的代码生成评测题(Harbor 格式)。

---

## 1. 它是什么

`nl2repobench` 是一个 **NL2RepoBench 评测数据集**,共 **103 个任务实例**,每个实例对应一个真实的 Python 开源库(如 `sklearn`、`jinja`、`six`、`icecream`、`fuzzywuzzy`……)。

每个实例考察的能力是 **"0-to-1 代码生成 / long-horizon"**:

- 给 agent 一个**空的 `/workspace`** 和一份**自然语言项目规格书 `start.md`**;
- 要求 agent **从零把整个库实现出来**(不许联网、不许 `pip install`、不许 `git clone`);
- 最后用**该库真实的官方测试套件**去跑 agent 写的代码,按通过的测试数量算分。

我们的最终目标就是:**给一个 GitHub 网址,用 agent 自动、快速地造出与这里一模一样的 instance。** 生产这些 instance 的工厂见另一份文档《NLFactory2 工厂介绍》。

---

## 2. 单个实例的目录结构

以 `nl2repobench-icecream` 为例:

```text
nl2repobench-icecream/
├── task.toml                  # Harbor 任务元数据(资源/超时/镜像)
├── instruction.md             # 给 agent 的一句话指令(照 start.md 实现整个项目)
├── environment/
│   ├── Dockerfile             # FROM ghcr.io/.../nl2repobench/icecream:1.0
│   └── start.md               # ⭐ 自然语言规格书(整个题目的灵魂)
├── tests/
│   ├── config.json            # 测试配置:测试命令 / 测试文件 / 用例数
│   └── test.sh                # 评分脚本(verifier)
└── solution/
    ├── solve.sh               # 参考解:把 oracle/ 拷进 /workspace
    └── oracle/                # ⭐ 该库完整参考源码(标准答案,不含测试)
```

五个部分各自的职责:

| 部分 | 作用 |
|------|------|
| `task.toml` | Harbor 读取的元数据:难度、tags、verifier/agent 超时、CPU/内存、以及 **预构建 Docker 镜像 tar 的路径** |
| `instruction.md` | 给 agent 的顶层指令,固定模板:"按 workspace 里的 start.md 实现整个项目,禁止联网/安装" |
| `environment/start.md` | **题面**。用自然语言 + 目录树 + API 说明,完整描述"要造一个什么样的库",详到能让开发者据此重建公开行为 |
| `environment/Dockerfile` | 环境镜像:从预构建镜像出发,把参考测试等挪走,只给 agent 留一个干净 `/workspace` + `start.md` |
| `tests/` | 评分逻辑:恢复官方测试 → 跑 pytest → 解析 `N passed` → 算 reward |
| `solution/oracle/` | 标准答案源码,用于验证"这套题本身能满分通过"(oracle 基线) |

---

## 3. 核心机制:一道题是怎么"跑"的

这套设计的关键是**"把参考文件藏起来,评分时再放回来"**,保证 agent 只能看规格、看不到答案。

### 阶段 A —— 构建镜像(`environment/Dockerfile`)

```dockerfile
FROM ghcr.io/multimodal-art-projection/nl2repobench/icecream:1.0
# 预构建镜像里 /workspace 本来就含官方 tests/、pyproject.toml 等
# 把它们全部挪到 /reference,给 agent 留一个干净的 /workspace
RUN mkdir -p /reference; mv /workspace/* /reference/ ...
COPY start.md /workspace/start.md      # 只给 agent 留下题面
WORKDIR /workspace
```

### 阶段 B —— Agent 作答

agent 进入容器,只看到 `/workspace/start.md`,据此从零写出整个库的源码。依赖已在镜像里预装好。

### 阶段 C —— 评分(`tests/test.sh`)

```text
1. 把 /reference 里的官方【测试文件 + 打包文件(pyproject.toml/setup.py/tox.ini...)】拷回 /workspace
   → 即用【基准的官方测试】去考 agent 写的源码
2. 运行 config.json 里的 test_commands(通常:pip install -e . && pytest ...)
3. 解析输出里的 "N passed",算 reward = min(passed / test_case_count, 1.0)
4. 写 /logs/verifier/reward.txt 和 report.json
```

`tests/config.json` 长这样:

```json
{
  "pro_name": "icecream",
  "test_case_count": 40,
  "test_commands": [
    "pip install -e .",
    "pytest --continue-on-collection-errors tests"
  ],
  "test_files": ["tests"]
}
```

### 阶段 D —— Oracle 基线(`solution/solve.sh`)

```bash
cp -a /solution/oracle/. /workspace/    # 直接把标准答案拷进去
```

这一步用来**自检**:把真实源码放进去跑 `test.sh`,应该拿满分。若拿不到满分,说明这道题本身有问题(测试挑错了、环境不对),不能入库。

---

## 4. `start.md` —— 题目的灵魂

`start.md` 是唯一给 agent 的"题面",质量决定了这道题好不好。它有一套**固定的 NL2Repo 章节骨架**:

```text
## <项目名> Project Introduction and Goals   —— 项目介绍与目标(1~2 段,不带代码)
## Natural Language Instructions (Prompt)     —— 自然语言需求(≥4 条编号要求 + Core File Requirements)
## Environment Configuration                  —— Python 版本 + 核心依赖版本
## <项目名> Project Architecture              —— 目录树(workspace/ 开头,用 ├── └── │ 连接符)
## API Usage Guide                            —— Core API(逐个公开类/函数,带签名/参数/返回/示例)
## Usage Example                              —— 各种使用示例 + 参数类型 + 错误处理 + 注意事项
## Detailed Function Implementation Nodes     —— 关键函数的实现细节节点(≥6 个)
```

几条硬性约束(工厂生成时会自动校验):

- 只能用 `##` 及以下标题,**不许**出现顶层 `#`。
- 目录树必须以 `workspace/` 开头,用经典树形连接符(`├──`/`└──`/`│`),不能用两空格缩进列表。
- 必须包含这句原文:`All implementation paths must be relative to /workspace. Never create, write, or use /testbed.`
- **不许泄题**:不能提到 oracle 源码、参考测试、宿主机路径、构建/评分策略等。
- 目标篇幅约 700~1000 行,Core API 要覆盖所有被选中的公开 API。

---

## 5. 关键约定与注意点

- **`0-to-1`**:agent 面对空 `/workspace`,从零重建整个库,不是改 bug。
- **参考文件双向搬运**:构建时官方测试从 `/workspace` → `/reference`,评分时再 `/reference` → `/workspace`。agent 全程碰不到答案。
- **分数是连续的**:`reward = passed / test_case_count`,可以是 0~1 之间的小数。
- **两套来源的 instance 布局一致**:
  - 这份 `kka/nl2repobench` 是早期/手工版本,镜像走 `ghcr.io/multimodal-art-projection/...`,`task.toml` 里 `docker_image_archive` 指向 `/shared/users/kka/nl2repo_data/full_images/<lib>.tar`,作者标 `MAP NL2RepoBench`。
  - 工厂(NLFactory2)自动产出的 instance 布局与此**完全对齐**,只是作者标 `GitHub`、镜像 tar 走 `NLFactory2_images/<task_id>.tar`、`test.sh` 逻辑更健壮(见另一份文档)。

---

## 6. 与工厂的关系(一句话)

```text
GitHub 仓库 URL  ──[ NLFactory2 工厂 ]──▶  nl2repobench 风格的 instance
                                            (task.toml + instruction.md +
                                             environment/{Dockerfile,start.md} +
                                             tests/ + solution/oracle)
```

**本数据集 = 目标成品的样板**;**NLFactory2 = 把 GitHub URL 自动变成这种成品的工厂**。详见《02_NLFactory2工厂介绍.md》。
