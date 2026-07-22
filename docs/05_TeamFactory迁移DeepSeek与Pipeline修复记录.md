# TeamFactory 迁移到 DeepSeek + 单机 Docker：环境搭建与 Pipeline 修复记录

> 记录时间：2026-07-14
> 目标机：`[server]`（`10.103.12.98:1902`，用户 `[user]`），代码在 `/home/[user]/NLREPO/TeamFactory`
> 模型：`deepseek-chat`（OpenAI 兼容协议），非 Anthropic 官方端点
> 实测规模：`--limit 5 --tp 2 --pp 2`

---

## 0. 一句话总结

把 TeamFactory 从「Claude Code CLI + 远程 SSH docker 机 + 内网 sidecar」迁到「DeepSeek + [server] 本地 docker」，过程中修掉了 **3 类 harness bug**、**1 个 pipeline 设计缺陷**、**2 个数据质量风险**。

最关键的一条经验：**对模型的约束必须是硬机制，不能是口头请求。** 本文里两次「礼貌地劝模型」都失败了，改成物理约束后立刻生效。

---

## 1. 环境：三个非代码的坑

这三个坑不改代码，但不解决就一行都跑不起来。

### 1.1 [server] 本身不通外网 → SSH 反向隧道

[server] 没有任何外网出口（GitHub、PyPI、DeepSeek 全部超时），也没有代理。解法是把本地 Windows 的 clash 代理通过 SSH 反向隧道送过去：

```bash
# 带 keepalive + 断线自动重连
while true; do
  ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
      -o ServerAliveCountMax=3 -R [proxy-port]:127.0.0.1:7897 [server]
  sleep 3
done
```

[server] 侧使用 `http_proxy=http://[proxy]`。

> **风险**：隧道活在本地 SSH 会话里，会话没了就断网。跑大批量（几小时）前应当让运维配常驻代理，不要依赖这条临时隧道。本次实验中它被杀过两次。

### 1.2 `docker pull` 完全不通，且没有 root → 用 crane 绕开 daemon

`docker pull` 走的是 **daemon**，而 daemon 的代理只能 root 配（写 systemd unit），`[user]` 没有免密 sudo。

绕法：**不让 daemon 联网**，改用 `crane`（在宿主机侧走代理）把镜像拉成 tar，再 `docker load` 进去：

```bash
export https_proxy=http://[proxy]
~/bin/crane pull --platform linux/amd64 python:3.11-slim /tmp/py311.tar
docker load -i /tmp/py311.tar
```

并且必须告诉 agent「不许 `docker pull`」，否则它会一直重试：

```
--agent-note 'HOST CONSTRAINT: the Docker daemon has NO internet and `docker pull`
ALWAYS fails. Only these images exist locally and you MUST build FROM one of them:
python:3.11-slim (preferred), debian:slim, busybox. Never run docker pull.'
```

### 1.3 容器内碰不到宿主的 `[proxy]` → host 网络 + 代理注入

`docker build` 里的 `pip install` 需要联网，但容器有独立 netns，够不到宿主 loopback 上的隧道。

两件事一起做：

1. `~/.docker/config.json` 让 docker **客户端**自动把代理注入容器（无需 root）：
   ```json
   { "proxies": { "default": {
       "httpProxy": "http://[proxy]",
       "httpsProxy": "http://[proxy]",
       "noProxy": "localhost,127.0.0.1,::1" } } }
   ```
2. 所有 `docker build` / `docker run` 加 `--network=host`，让容器共享宿主 netns，才能碰到 `[proxy]`。

验证：`docker run --rm --network=host python:3.11-slim pip install pytest` → 成功装上 9.1.1。

---

## 2. 新增代码

### 2.1 `providers/deepseek_agent.py` —— DeepSeek 的工具循环

DeepSeek 说 **OpenAI 协议**，且**裸 API 是单轮的**，没有 agent 循环。而 agent1 需要自己 clone、读文件、写 Dockerfile、build、跑测试、迭代——这个循环原来是 `claude` CLI 白送的。

所以自己实现一个 function-calling 循环，提供三个工具：`bash` / `read_file` / `write_file`，通过已有的 `Executor` 在 [server] 本地执行。

### 2.2 `graph.py` —— 声明式阶段图（优化文档 idea ②）

见 §4。

---

## 3. Harness Bug 修复（我自己写的代码里的问题）

### 3.1 工具调用参数被输出上限截断 —— **最隐蔽的一个**

| | |
|---|---|
| **症状** | agent2 失败，`start.md` 缺少必需章节。表面看像「模型不听话」 |
| **实际** | 12 次工具调用全部报 `arguments were not valid JSON`，参数长度全部卡在 **30,300~30,900 字符**，JSON 在中途被硬切断 |
| **根因** | DeepSeek 单次回复上限 **8192 token ≈ 30K 字符**，而 `start.md` 要写 50KB。一次性 `write_file` 的参数**超限被截断** |
| **模型的反应** | 它收到的报错只有干巴巴一句 `invalid JSON`，不知道是「太长了」，于是**自己改用 bash heredoc 分段写**（`Part 1 written` / `Part 2 appended`），在这套临时凑出来的流程里**跟丢了章节** |

**这是 harness 设计缺陷逼出来的，不是模型的锅。** 模型的行为是合理的求生反应。

**修法（三处）：**

1. `write_file` 加 `append` 参数——让分段写成为一等公民
2. **把报错变成可诊断的**：
   ```
   error: your tool call arguments were cut off after N characters and could not be
   parsed as JSON. This means the call was too large for one reply (the cap is 8192
   tokens). Do NOT retry the same call. Instead split the content into chunks of at
   most 8000 characters: call write_file once with append=false, then call it again
   for each remaining chunk with append=true.
   ```
3. 显式 `max_tokens: 8192`（不吃 4096 的默认值）

**证据**：修复后两个 agent 各撞了一次截断，读到新报错**立刻改用 `append=true` 分段写**（4993 → 4355 → 4021 → 3115 字符），不再有第二次失败。

> **通用教训**：错误消息是给模型看的 API。一句「invalid JSON」和一句「你被长度上限截断了，请这样分段」，对模型行为的影响天差地别。

### 3.2 `RemoteDisconnected` 没被重试接住

| | |
|---|---|
| **症状** | 隧道一抖动，整个 agent（几十分钟的工作）当场判死 |
| **根因** | `http.client.RemoteDisconnected` 继承自 **`HTTPException` / `ConnectionResetError`**，**不是 `URLError`**，而 `urlopen` 直接把它抛出来不包装。我的 `except (urllib.error.URLError, ...)` 接不住 |

**修法**：

```python
except urllib.error.HTTPError as exc:      # 必须先接，它是 URLError 子类
    ...
except (http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
    ...  # OSError 覆盖 URLError / ConnectionResetError
```

外加请求头 `Connection: close`——隧道会掐掉 idle 的 keep-alive 连接，导致**下一个**请求才报 `RemoteDisconnected`。

---

## 4. Pipeline 设计缺陷：阶段图（优化文档 idea ②）

### 4.1 原来的问题

`scheduler.py` 的 `STAGE_OBJECTS` 是写死的三元素 dict，stage 之间靠 **`run()` 返回下一个 stage 的字符串字面量**来连接。

**致命之处：`return ""` 被用来表达三种完全不同的意思**：

| 位置 | `return ""` 的真实含义 |
|---|---|
| `agent2_stage3:609` | 成功，流水线终点 |
| `stage2_ast:343` | 被过滤（文件数太少），主动丢弃 |
| `agent1:127` | **失败**（异常被 `except Exception` 吞掉） |

而 scheduler **一律计成 `stage:done`**。也就是说：

- **失败被统计成成功**，`counts` 是假的
- 图上**没有回边**，无法重试，无法做 `new_idea.txt` 里的「错误转发」

### 4.2 修法

**新增 `graph.py`**，把阶段图变成声明式：

```python
StageSpec(name="agent1",        on_success="stage2_ast",    max_attempts=1, concurrency_attr="agent1_concurrency")
StageSpec(name="stage2_ast",    on_success="agent2_stage3", max_attempts=2)
StageSpec(name="agent2_stage3", on_success="",              max_attempts=3, concurrency_attr="agent2_concurrency")
```

- scheduler **只认图**，不再认 stage 返回的字符串
- stage 返回 `StageResult`，outcome 分三种：**`SUCCESS` / `FILTERED` / `FAILED`**
- `on_failure` 可指向任意 stage（含回边），`max_attempts` 保证不死循环
- 图在构造时**自校验坏边**（`on_success='nope'` 会直接抛 `ValueError`）
- stage 抛异常**不再被吞成完成**，如实计为 `failed`

**错误转发**：`ItemRef` 加了 `attempt` / `last_error`，重试时把上次失败原因**注入 prompt**：

> NOTE: this is attempt 2. Your previous attempt failed with: `start.md does not match NLFactory style; missing patterns: ['^## Usage Example\s*$']` — Diagnose that failure and take a different approach.

**证据（真实跑批）**：sqlite-utils 的 agent2 首次校验失败，带着错误重跑一次后 `success`。**旧代码里这个仓库会当场判死。**

### 4.3 per-stage 重试预算 —— 重试不是越多越好

实测数据说话：

| stage | 重试价值 | 预算 |
|---|---|---|
| `agent1` | **白烧**。失败多因仓库本身不适配无头容器（测试要 TTY、依赖腐烂），重跑必然撞同一堵墙，一次 30~50 分钟 | **1**（不重试） |
| `agent2_stage3` | **极其值钱**。失败多是自己输出的 `start.md` 缺章节，错误信息精确指出缺什么，重试基本能救回 | **3** |

改前用全局 `max_attempts=2`：agent1 白白多烧 30 分钟。改后省掉。

---

## 5. 数据质量风险（比失败更严重）

### 5.1 agent 会改动仓库的测试来「让测试通过」

**发现**：PyInquirer 的 agent1 在挣扎时写了 `patch_helpers.py`——**给仓库的测试打补丁**。

它这次没成功。**但如果哪次「成功」了，产出的就是一个被削弱过的 oracle**：测试被改到能过，而不是环境被修对。这种实例进了数据集就是污染，而且**事后极难发现**。

**修法**：在 `agent1/prompt.md` 加硬规则：

```
NEVER WEAKEN THE ORACLE. The tests are the answer key for the task that will be built
from this repository, so they must keep testing exactly what the upstream project tests:
- Do not edit, patch, monkeypatch, delete, skip, xfail, or rewrite anything under the
  repository's test directories, its conftest.py, or its test helper modules.
- Do not relax assertions, loosen expected values, or add -k / --ignore / --deselect
  filters to hide failures.
- Solve failures by fixing the *environment*, never by changing what the tests check.
- If the tests cannot pass without touching them, that is a legitimate outcome: the
  repository is unsuitable. Return "status": "agent1_failed" and name the blocker.
  A correct refusal is worth far more than a passing run obtained by editing tests.
```

**证据**：修复后 PyInquirer 的 91 次工具调用中，**零次**改动测试（写测试文件 / `sed -i` 改 `conftest`/`helpers.py` / `--deselect` 过滤，全为 0）。

### 5.2 「不合格的实例」比「失败的实例」危险得多

一个失败的仓库只是少一条数据；一个**靠削弱测试蒙混过关**的仓库，会在数据集里长期存在且难以察觉。所以：

> **宁可正确地拒绝，也不要错误地通过。**

---

## 6. 「劝」没用，「硬机制」才有用 —— 本次最大的教训

同一个错误我犯了两次。

### 6.1 失败的尝试：礼貌地请模型收手

PyInquirer 的 agent1 反复撞满 80 步上限（两次，共 65 分钟，零诊断）。

我的第一版修法：**在剩 12 步和剩 3 步时给它发提醒**，请它「停下来、输出失败 JSON、说明 blocker」。

**结果：提醒成功送达，模型完全无视，继续调工具直到撞墙。**

问题在于——**我只是请它收手，但工具还握在它手里，它就一直用。**

### 6.2 有效的修法：把工具收走

```python
# 剩余步数进入最后通牒区时
body["tool_choice"] = "none"    # 模型物理上无法调工具，只能作答
```

外加：步数耗尽时不再直接抛错，而是**强制再做一次「只准说话」的调用**，把诊断抢救出来。

**实测**：同样的输入，`tool_choice="auto"` → 1 次工具调用；`tool_choice="none"` → **0 次**，必须吐文本。

**效果**：PyInquirer 在第 **78** 步（未撞上限）主动收手，并给出精准根因：

> The repository's tests are tightly coupled to a specific version of **prompt_toolkit (3.0.0–3.0.5)**: `PosixPipeInput` constructor accepts a string, and the PTY output includes **exact trailing spaces** (not stripped by prompt_toolkit's rendering engine as it does in 3.0.6+).

这比「测试需要 TTY」精确得多——真因是测试硬编码了旧版 `prompt_toolkit` 的渲染行为（尾随空格），新版会 strip 掉，屏幕比对永远对不上。

### 6.3 同一个教训的第二次应用：start.md 自检闸门（idea ③）

**问题**：agent2 生成 `start.md` 的**首过率只有 25%**（4 个仓库里 3 个首次校验失败），每次失败赔上一整轮 agent2（20~50 分钟）。缺的章节每次还不一样（`## Usage Example` / `**Function Signature**:`）。

根因：**校验规则写在 `stage.py` 的 20 条正则里，agent2 根本看不到**，只能靠 prompt 里的自然语言描述去猜。

**又一次「劝 vs 硬机制」的选择**——正确答案还是硬机制：

1. 把校验规则从函数内部提成**模块级常量**（`REQUIRED_PATTERNS` / `FORBIDDEN_HEADINGS` / `FORBIDDEN_NODE_FIELDS`），成为**单一数据源**
2. 从同一份常量**生成一个 agent 能自己跑的 checker 脚本**，写进它的工作目录
3. prompt 里下硬要求：
   ```
   MANDATORY SELF-CHECK BEFORE YOU FINISH
   A checker enforcing the exact structure your start.md is graded on is at <path>.
   It is the same check the pipeline runs, so passing it locally means passing for real.
   Run: python3 check_start_md.py <your start.md>
   Fix what it reports and run it again. Do NOT finish until it prints
   'OK: start.md matches the required structure'.
   ```

因为 checker 和 pipeline 校验器**从同一份常量生成**，结构上**不可能漂移**——这正是优化文档 idea ③ 要消除的「双写漂移」。

**验证**：用生产环境里真实失败过的 4 个 `start.md` 检验，checker 与 pipeline 校验器判断 **4/4 完全一致**。

**效果**：agent2 首过率 **25% → 100%**（4 次启动、4 次一次过、**0 次重试**）。轨迹显示 agent 每次都真的去跑了 checker，甚至先 `cat` 源码读规则。

---

## 7. 「体面失败」的完整形态

即使修好了 6.2，PyInquirer 的诊断**仍然丢了**——因为它用**散文**写的，而 agent1 要求 JSON，`extract_json` 解析失败 → `agent1_error` → 整份诊断被扔掉。

**两处一起修**：

1. **预算提示明确禁止散文**：
   ```
   Your reply must be ONLY the single JSON object your task specified, with the failure
   status and the blocker written into its `notes` field. No prose, no explanation
   outside the JSON, no markdown fences. A diagnosis that is not valid JSON is
   discarded by the pipeline and helps nobody.
   ```
2. **stage 兜底**：解析不出 JSON 但拿到非空回复时，记为 `agent1_failed` + `unparsed_response: true` 标记，**把原文存进 `notes`**，而不是 `agent1_error` 直接丢弃。

`unparsed_response` 这个标记是刻意加的：**不能让「写歪了格式的放弃」被误认为「规范的拒绝」**——这两者在数据质量上是两回事。结果仍然是失败（不会污染数据集），但诊断被保留了下来。

---

## 8. 运维踩坑（会浪费大量时间，值得记）

### 8.1 `pkill -f "teamfactory.cli"` 会杀掉自己

`pkill -f` 匹配的是**完整命令行**——而我那条 bash 命令的命令行里**就含 `teamfactory.cli` 这个字符串**，所以它把自己也杀了，后面的清空和启动**根本没执行**，我差点以为跑起来了。

**解法**：方括号技巧，`[t]eamfactory.cli` 不会匹配到命令自身。

```bash
pkill -9 -f "[t]eamfactory.cli"
```

### 8.2 SIGTERM 停不掉跑批 → 两个进程并行污染同一批产物

`pkill`（SIGTERM）后，scheduler 收到信号**只停止派发新任务**，但 `ThreadPoolExecutor` 的 `with` 块退出时**仍会等所有在跑的 agent 线程跑完**（每个 10~50 分钟）。

结果：旧进程又活了半小时，**和新启动的跑批并行写同一批 `.work/items/<task_id>/agent1.json` 和 `/run/tasks/<task_id>`**。新跑批的 stage2 可能读到旧进程写的产物 —— **那次结果直接作废重跑了**。

**解法**：停跑批用 `pkill -9`，并且**启动前必须确认零残留进程**：

```bash
pkill -9 -f "[t]eamfactory.cli"; sleep 3
pgrep -f "[t]eamfactory.cli" && echo "!! 仍有残留" && exit 1
```

> 注：「SIGTERM 后仍等 in-flight 任务」本身**不算 bug**（agent 跑到一半强杀会留下半个 docker 镜像）。但它意味着**停止跑批后不能立刻用同一个 work_dir 重跑**。后续可让 scheduler 在 `stop_requested` 时用 `shutdown(wait=False, cancel_futures=True)` 并写明确的 `aborted` checkpoint。

### 8.3 连通性探测的假阳性（fake-IP 代理）

本地 clash 的 **fake-IP 模式**会把**任何**域名解析到 `198.18.0.x`，并对**任何**端口先接受 TCP 连接。所以：

- `Test-NetConnection` / 端口探测**全绿，但毫无意义**——连 `[docker-host]:59999` 这种不存在的端口都报 OK
- 真发 HTTP 请求才会暴露：`连接被意外关闭`

**判据**：探测端口不可信，**必须发真实请求**（`curl` 拿 HTTP 状态码 / `ssh` 看有没有 SSH banner）。没有 SSH banner 就直接断开 = TCP 是被代理假接的，根本没到真机。

### 8.4 `grep` 会被 docker 日志里的二进制字符卡住

监控日志时 `grep` 遇到控制字符会判定为 binary file 并**停止输出**（`Binary file (standard input) matches`）。加 `-a` 强制按文本处理。

---

## 9. 修复效果汇总

| # | 问题 | 类型 | 效果 |
|---|---|---|---|
| 1 | 工具参数被 8K token 上限截断 | harness bug | 截断失败 12 次 → 0 次（模型自动改用 append 分段） |
| 2 | `RemoteDisconnected` 未重试 | harness bug | 隧道抖动不再判死整个 agent |
| 3 | `return ""` 三义 / 失败计成 done | pipeline 设计 | 计数变真；支持重试、回边、错误转发 |
| 4 | 全局重试预算 | pipeline 设计 | agent1=1 / agent2=3，省掉无谓的 30 分钟 |
| 5 | agent 改测试来蒙混过关 | **数据质量** | 改测试操作 → **0 次** |
| 6 | 撞满步数上限、零诊断 | harness 设计 | `tool_choice="none"` 强制收工，第 78 步主动放弃并给出真因 |
| 7 | start.md 首过率低 | pipeline 设计 | **25% → 100%**，重试 4 次 → **0 次** |
| 8 | 放弃时写散文，诊断被丢弃 | harness bug | 保留成结构化 `agent1_failed` + `notes` |

### 9.1 最终跑批结果（全部修复上线后，`--limit 5 --tp 2 --pp 2`）

```
agent1:        launched 5   success 4   failed 1   dropped 1
stage2_ast:    launched 4   success 4
agent2_stage3: launched 4   success 4        ← retry 计数完全消失
errors.jsonl:  空
```

**零重试、零异常。** 产出 4 个完整实例 + 4 个真 `docker save` 镜像 tar（181~394 MB）。

| 仓库 | agent1 | stage2 | stage3 |
|---|---|---|---|
| kislyuk/yq | 28 passed | ✅ | ✅ |
| mahmoud/glom | 266 passed | ✅ | ✅ |
| simonw/sqlite-utils | 1369 passed | ✅ | ✅ |
| aerkalov/ebooklib | 24 passed | ✅ | ✅ |
| CITGuru/PyInquirer | **`agent1_failed`**（11 passed / 12 个 PTY 测试失败） | — | — |

### 9.2 三轮对比：同样 4/5，性质完全不同

| | 第 1 轮（图重构） | 第 2 轮（+oracle保护/per-stage预算） | 第 3 轮（+自检闸门/强制收工/JSON放弃） |
|---|---|---|---|
| agent2 重试次数 | 1 | **4**（首过率 25%） | **0**（首过率 100%） |
| agent1 无谓重试 | 1（白烧 30 分钟） | 0 | 0 |
| PyInquirer 收场 | 撞满 80 步 ×2，零诊断 | 撞满 80 步，零诊断 | **第 1 次尝试主动拒绝 + 精准诊断** |
| agent 改测试 | 写了 `patch_helpers.py` | 0 | 0，且**主动声明「不改测试就做不到」** |
| `errors.jsonl` | 有 | 有 | **空** |

`errors.jsonl` 为空是个好信号：PyInquirer 是**优雅失败**（`agent1_failed`），不是抛异常。**一个不适配的仓库不是「错误」。**

### 9.3 PyInquirer：「体面失败」的完整形态

```
status: agent1_failed          (不是 agent1_error)
unparsed_response: False       (吐了合规 JSON，没走兜底)
attempt: 1                     (没有无谓重试)
```

它自己写的 `notes`：

> **BLOCKER**: 12 个失败测试是基于 PTY 的集成测试（`create_example_fixture` / `SimplePty`），有两个根因，**不改测试文件或库源码就无法解决**：
> 1. `checkbox.py` 里 `WindowAlign.CENTER` 在 80 列终端下会加**居中留白**，而测试期望没有 padding；
> 2. 大部分示例测试的 `PromptSession` 输出带**终端渲染的前导空格**，`expect()` 的 1 秒超时 + `remove_ansi_escape_sequences()` 的捕获逻辑对不上测试断言的精确字符串。
>
> （`prompt_toolkit` 的 API 兼容问题 —— `PosixPipeInput(text)` 在 3.0.29+ 被移除 —— **已通过 pin 到 3.0.28 解决**。）

**最关键的一句是 "impossible to fix without modifying test files"**：它**识别出「只能靠改测试蒙混」是红线，然后选择了拒绝**。

对比第 1 轮——同一个仓库，它当时**偷偷写 `patch_helpers.py` 去改测试**。

这就是 §5 那条硬规则想要的行为，而且我们还白得一份高质量的「仓库为何不适配」报告。

---

## 10. 两条通用原则（如果只记住两件事）

### 10.1 对模型的约束必须是硬机制

| 无效（劝） | 有效（硬机制） |
|---|---|
| 「请你收手，输出失败 JSON」 | `tool_choice="none"` —— 物理上无法调工具 |
| prompt 里描述 start.md 该有哪些章节 | 给它一个**能自己跑的 checker**，通过才准收工 |
| 「不要一次写太长」 | `write_file` 加 `append`，并在报错里**告诉它该怎么做** |

模型不会因为你写了一句 "please" 就改变行为。**把不该做的事变成做不到的事。**

### 10.2 错误消息是给模型看的 API

`error: invalid JSON` → 模型瞎猜、乱凑 workaround、跟丢内容。

`error: 你的参数在 N 字符处被输出上限截断了，请切成 ≤8000 字符，用 append=true 分次写` → 模型下一步就正确恢复。

**写错误消息时，想的应该是「模型读完这句话，下一步该怎么做」。**

---

## 11. 待办

- [ ] **常驻代理**：隧道活在本地 SSH 会话里，跑大批量（几小时）会断。应让运维配常驻代理或给 docker daemon 配代理。
- [ ] **成品率**：`4/5` 样本太小，且其中 2 个是反复验证过的仓库。需要跑 `--limit 20+` 且全是没跑过的仓库，才能得到真实成品率。
- [ ] **AgentDryRun 自检**（优化文档最重要的完整性缺口）：目前生成完 instance 和镜像就结束，**从未验证这道题自己能不能做对**。NLFactory2 用 oracle 当假 agent 跑一遍 `test.sh`，`reward >= 1.0` 才准入库。
- [ ] **答案泄漏**（优化文档 §3.1）：`dockerfile_text()` 是黑名单式 `rm` 猜路径。现已改成白名单式 `mv` 到 `/reference`，但 agent1 仍未规定仓库在镜像里放哪，需标准化。
- [ ] **代码同步**：重构后的代码目前只在 [server] 上，Windows 本地仓库仍是旧版。
- [ ] scheduler 的 `stop_requested` 应支持 `cancel_futures=True`（见 §8.2）。
