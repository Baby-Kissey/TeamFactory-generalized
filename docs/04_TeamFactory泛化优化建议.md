# TeamFactory 泛化优化建议

> 分析对象：`TeamFactory`（6 个提交，25 个文件），克隆自 `https://github.com/Th33h9/TeamFactory.git`
> 对照物：`new_idea.txt`（原始设计设想）、`02_NLFactory2工厂介绍.md`（11 段成熟流水线）、`01_nl2repobench数据集介绍.md`（目标产物）
> 结论一句话：**泛化的瓶颈不是 `config.py` 里的硬编码路径，而是三处没有抽象边界的隐性耦合。**

---

## 0. 现状定位

TeamFactory 只实现了设计的一半。

| 来源 | 设想/实际的阶段 |
|------|------|
| `new_idea.txt` | agent0 → scheduler → stage1(agent1) → stage2(AST) → stage3(planagent 模版 + agent3) → stage4(产物解析) → stage5(tests + 错误转发) |
| NLFactory2（实际在跑） | RepoSelect → Clone → EnvSolve → OracleRun → ASTInventory → SpecDraft → SpecCoverageCheck → EnvBuild → **AgentDryRun** → **FailureTriage** → Finalize |
| TeamFactory（当前） | `agent1` → `stage2_ast` → `agent2_stage3` |

缺失项中最致命的是 **AgentDryRun 自检**：NLFactory2 用 oracle 当假 agent 跑一遍 `test.sh`，必须 `reward >= 1.0` 才准入库。TeamFactory 生成完 instance 和 image tar 就直接结束，**从未验证过这道题自己能不能做对**，质量完全没有门禁。

---

## 1. 泛化的三处隐性耦合

### 1.1 执行后端

`remote.py:19` 的 `ssh_prefix()` 把 `sshpass -e ssh` 写死成列表返回；`run_remote()` / `scp_from_remote()` 直接拼 subprocess；`providers/remote_claude.py:116` 又自己拼了一遍同样的前缀。再往上，`stage2_ast/stage.py:300` 硬编码 `docker run --rm -v ... python:3.11-slim`，`agent2_stage3/stage.py:622` 硬编码 `docker build` + `docker save`。

三个本应正交的决策被揉进同一串字符串：

- 用什么协议连（sshpass 密码认证）
- 连到哪（单台固定主机 `[docker-host]`）
- 用什么跑容器（docker CLI）

实测 kissey 服务器（`36.103.167.186`）：**无 docker、无 sshpass、无 podman、无 apptainer，只有 Slurm**。这套代码在该机器上一行都跑不起来，根因即在此。

### 1.2 语言假设

不只是"AST scanner 是 Python 的"，渗透面更广：

- `stage2_ast/stage.py` 的 `SCANNER_CODE` 整个基于 `import ast`
- `is_test_file()` 只认 `test_*.py` / `*_test.py` / `tests.py`
- `infer_package_files()` 写死 `pyproject.toml` / `setup.py` / `setup.cfg` / `tox.ini` / `pytest.ini`
- `TEST_SH` 用正则抓 pytest 的 `collected N items` 和 `N passed`
- `write_task_toml()` 的 tags 直接写死 `"python"`

换一门语言要动五个文件。

### 1.3 阶段图

`scheduler.py:20` 的 `STAGE_OBJECTS` 是写死的三元素 dict，而 stage 之间的连接靠每个 `run()` **返回下一个 stage 的字符串字面量**：

```python
# agent1/stage.py:108
return "stage2_ast" if row["status"] == "agent1_passed" else ""
# stage2_ast/stage.py:370
return "agent2_stage3"
# agent2_stage3/stage.py:563
return ""
```

导致三个后果：

1. 想插 stage0 / stage4 / stage5，要改多个文件
2. **无法做失败重试**（`new_idea.txt` 里的"错误转发"）——返回 `""` 就是"这个 item 死了"，图上没有回边
3. stage 无法声明自己的资源需求，`stage_limit()` 靠 `if stage == "agent1"` 这样的字符串比较枚举（`scheduler.py:202`）

### 1.4 两处次要耦合

- **Provider 单一**：只有 `RemoteClaudeCodeProvider`，NLFactory2 有 `base` / `cc_glm_sidecar` / `codex_sdk` 三个可切换
- **start.md 规则双写**：`agent2_stage3/prompt.md` 里 170 行自然语言约束，与 `stage.py:334` 的 `validate_nlfactory_start_md()` 一堆正则，各自演化必然漂移；且默认还不开校验（`cli.py:52` 的 `--validate-start-md` 默认 False）

---

## 2. 优化 idea 与推荐度

### ① 抽出 `Executor` 接口，把"连接方式"和"容器运行时"拆成两个正交后端

**推荐度：强烈推荐**

定义最小接口：

```python
class Executor:
    def exec(self, script: str, timeout: int) -> tuple[int, str]: ...
    def fetch(self, remote: str, local: Path) -> None: ...
    def push(self, local: Path, remote: str) -> None: ...
```

实现三个：`LocalExecutor`（直接 subprocess）、`SshExecutor`（密钥优先，`sshpass` 降级为可选）、`SlurmExecutor`（`srun` 包一层）。

再单独抽 `ContainerRuntime` 接口（`build` / `run` / `save`），实现 `DockerRuntime`，将来可加 `PodmanRuntime` / `ApptainerRuntime`。

**理由**：杠杆最大。同时解决"kissey 跑不起来"和"必须用密码登录"两个问题，且是纯机械重构、不改任何业务语义。改动集中在 `remote.py` 和两个 stage 的 docker 调用，约 200 行以内。**这是所有其他泛化的前置条件**——想做 dry-run 自检，就得先能在目标机上 `docker run`。

### ② 阶段图改成声明式，支持回边和重试

**推荐度：强烈推荐**

把"下一个 stage 是谁"从返回值里拿出来，改成一张 `StageGraph`。每个 stage 声明：

```
name / requires / produces / on_success / on_failure / max_retries / concurrency
```

scheduler 只认图，不认字符串。

**收益**：

- `new_idea.txt` 里 stage5 的"错误转发"自然表达为 `on_failure: stage1`（带重试上限）
- NLFactory2 的 `FailureTriage` 就是图上的一个节点
- 顺手修掉现有 bug：三个 stage 都 `except Exception` 吞掉异常返回 `""`，scheduler 却把它计成 `stage:done`（`scheduler.py:107`），**计数是假的**

### ③ 把 start.md 的骨架和校验规则外置成单一配置

**推荐度：推荐**

一份 YAML 描述章节骨架、必需字段、禁用字段、目录树规则。`prompt.md` 从它渲染，`validate_*()` 从它生成。消除双写漂移，并把 `--validate-start-md` 默认打开。

**与 planagent 的关系**：这条也是 `new_idea.txt` 里 planagent 的**落地形态**。原设想"planagent 从 bmk 提炼模版"，产出的应该就是这份 YAML，而不是让 planagent 直接吐 prompt 文本。先把配置格式定下来，planagent 后面接上即可，不必一开始就做。

### ④ 语言适配层

**推荐度：推荐，但可以晚做**

抽 `LanguageAdapter` 接口：

```python
class LanguageAdapter:
    def scan_ast(self, root: Path) -> dict: ...
    def detect_test_files(self, root: Path) -> list[str]: ...
    def infer_package_files(self, root: Path) -> list[str]: ...
    def parse_test_output(self, text: str) -> TestReport: ...
```

先只实现 `PythonAdapter`（把现有代码搬过去，行为不变），接口留好。

**推荐度低于 ①② 的理由**：当前 1000 条候选仓库全是 Python（`repo_candidates/github_nl2repo_like_web_static_final_1000.jsonl`），nl2repobench 的 103 个实例也全是 Python 库。多语言是真需求但不是当下瓶颈——**先把接口留出来，不要现在就写第二个 adapter**。

### ⑤ 配置对象化 + 环境变量覆盖

**推荐度：推荐（顺手做）**

`config.py` 换成 dataclass，字段从 `TEAMFACTORY_*` 环境变量或 `--config file.toml` 读。同时修掉两个实际错误：

- `--api-base` 默认值（`config.py:23` 的 `[internal-sidecar]:8000`）与 README "useful defaults" 写的 `127.0.0.1:5005` 不一致
- `--output` / `--error-output` 两个参数**声明了但代码里从未使用**（grep 确认），而 README 把它们列为产物

单独做价值不大，但它是 ① 的副产品，一起做几乎零成本。

### ⑥ 多 provider 抽象

**推荐度：可选（但其中一个 bug 必须修）**

把 `RemoteClaudeCodeProvider` 提取 `Provider` 基类，对齐 NLFactory2 的三件套。除非确定要换模型，否则现在做是过度设计。

**但请顺手修掉 `providers/remote_claude.py:29` 的真 bug**：

```python
if event.get("type") in {"result", "assistant"}:   # ← assistant 不该进来
```

它把 `assistant` 和 `result` 两类事件的文本全拼成一段，`extract_json()` 再从整段里找第一个 `{` 做 `raw_decode`，中间步骤里任意一段 JSON 都可能被误取成最终答案。**只认 `type == "result"` 即可修好。**

### ⑦ 现在不要做：agent0（仓库发现）

**推荐度：不建议现在做**

`new_idea.txt` 里 agent0 排在最前，容易让人觉得该先做。建议押后。

**理由**：已有 1000 条筛好的候选（`repo_candidates/`），而流水线**下游还没有质量门禁**——没有 AgentDryRun 自检，agent0 找来再多仓库也只是批量产出未经验证的 instance。**先把管道末端封死，再往上游加水。**

---

## 3. 附：泛化之外发现的正确性缺陷

这些不属于"泛化"，但会直接影响产出质量，建议在 ①② 之后立刻处理。

### 3.1 答案泄漏（最严重）

`agent2_stage3/stage.py:325` 的 `dockerfile_text()`：

```python
RUN rm -rf /workspace /testbed /repo /app /src && mkdir -p /workspace /logs
```

这是**黑名单式靠猜路径**。但 `agent1/prompt.md` 从未规定仓库在镜像里放哪，agent 可以 COPY 到任意位置；更麻烦的是 `env_spec.install_commands` 的示例就是 `pip install -e .`，源码会原地留着；换成 `pip install .` 则整包进 site-packages。

后果有两重：

1. 解题 agent 能直接读到标准答案
2. 它自己写的实现会被已安装的包 shadow 掉

**对比 NLFactory2 的做法**：把 `/workspace/*` 整体 `mv` 到 `/reference`，**白名单式清空**，而非黑名单式 `rm`。

### 3.2 其余缺陷

| 位置 | 问题 |
|------|------|
| `cli.py:52` | `--validate-start-md` 默认关闭，默认情况下题面结构完全不校验就落盘 |
| `providers/remote_claude.py:29` | 见 idea ⑥：`assistant` 事件混入最终响应，JSON 解析可能取到中间产物 |
| `scheduler.py:107` | 三个 stage 内部 `except Exception` 返回 `""`，失败被计成 `stage:done`，计数失真且无重试 |
| `stage2_ast/stage.py:368-369` | 完整 AST artifact（`project_tree` 最多 5000 条目）被塞进 `stage_events.jsonl`；`stage2_ast.json` 被 `write_json` 和 `write_stage` 连写两遍 |
| `agent2_stage3/stage.py:698` | `task.toml` 的 `docker_image_archive` 指向远端 `/shared/...`，而 dataset 落在本地，两者不在同一台机器 |
| `providers/remote_claude.py:116` | API key 拼进 ssh 命令行参数传到远端，远端 `ps` 可见 |
| `teamfactory/providers/` | 缺 `__init__.py`（靠 namespace package 侥幸能 import） |

---

## 4. 推荐执行顺序

```text
① 执行后端抽象
    ↓
② 阶段图 + 重试
    ↓
补 AgentDryRun 自检  ←── 质量门禁，最重要的完整性缺口
    ↓
修 3.1 答案泄漏
    ↓
⑤ 配置对象化
    ↓
③ 模版外置
    ↓
④/⑥ 留接口，暂不实现第二个实现
```

**关键依赖关系**：「先补完整性」这个方向**依赖 ①② 先行**——AgentDryRun 需要在目标机上 `docker build` + `docker run`，没有执行后端抽象就无处落脚。

**工作量取决于目标机**：

- 若目标机仍是原 `[docker-host]` docker 机 → ① 可退化成很薄的一层（sshpass 改可选、路径参数化），②照做，两三天可落地
- 若要在 kissey 上跑 → ① 是一次真重构（无 docker，需 Slurm + 容器运行时方案）

---

## 5. 待决问题

**AgentDryRun 的 `docker build` / `docker run` 在哪台机器上执行？** 这一个问题决定 ① 的工作量是"薄封装"还是"真重构"。
