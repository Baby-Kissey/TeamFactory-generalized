# TeamFactory 泛化优势总结

> 日期：2026-07-22
> 前置：`06_TeamFactory多Agent框架设计方案.md`（设计）、`07_TeamFactory两线合并评估.md`（分叉评估）、`08_TeamFactory主线基线合并改动清单.md`（合并清单）
> 定位：本文只讲**泛化这一半**相对 GitHub 主线（`Th33h9/TeamFactory`）多出来、优化了什么，以及它在真实环境（[server]）的验证情况。

---

## 0. 一句话

**泛化把流水线从「只会处理理想 Python 仓库，一偏离就撞墙」升级为「先看清这是什么情况（profile）→ 按适配层分路处理（adapter/条件图）→ 先探清环境（capability）→ 不合适的提前出局」。**

不是「加更多 agent」，而是**让系统先「看得见」输入的多样性，再为不同情况选不同路径**。

---

## 1. 泛化解决的核心痛点

主线流水线骨子里假设了**一种理想仓库**：

```
Python + pytest + 自带测试 + 无头能跑 + 依赖能 pip 装 + 中等规模
```

任何偏离这个假设的仓库都会**隐性地、浪费半小时地失败**——比如需要 TTY 的 PyInquirer，agent1 要撞到步数耗尽才发现。原因是系统**压根看不见**「这个仓库需要 TTY / 需要 GPU / 没有测试」这些维度。

泛化的方法论一句话：**把写死在代码各处的隐性假设，提炼成显式、可探测、可替换的结构。**

---

## 2. 四个泛化能力（主线本来一个都没有）

### 2.1 `profile` 画像阶段 —— 泛化的入口

agent1 之前插入一个**纯确定性**（读文件 + grep，不用模型）的画像阶段，只回答「这是什么情况」：

```json
{
  "language": "python", "ecosystem": "pip", "test_framework": "pytest",
  "has_tests": true,
  "runtime_needs": {"tty": false, "gpu": false, "network": false,
                    "external_services": [], "system_packages": []},
  "size": {"files": 25, "loc": 1329, "test_cases_est": 28},
  "suitability": "good"          // good | hard | unsuitable
}
```

**优势**：

- **不合适的仓库提前出局**：`unsuitable`（无测试 / 测试硬绑 TTY）在**进 agent1 前就被丢弃并记录原因**，不再白烧 30 分钟。
- **PyInquirer 那类可被提前识别**：grep 测试代码里的 `ptyprocess`/`pexpect`/`termios` 就知道要 TTY → 判 `hard`。
- **画像驱动下游**：语言选哪套 adapter、走哪条子图、tags 写什么，都由 profile 决定。
- **fail-open**：探测/clone 抖动不丢仓库，回退默认路径——画像只改**默认路径**，agent 仍可推翻。

> 实测（[server]）：有测试仓库 → `good`/`pytest` → 正常进 agent1；无测试仓库 → `unsuitable` → **route-off 丢弃，0 落盘**；glom → `hard`（测试含网络字样）但仍正确放行到 agent1。

### 2.2 `LanguageAdapter` —— 收拢所有语言假设

把原先**散在四五个文件、还互相不一致**的 Python 假设收进一个接口：

| 原来散在哪 | 现在收进 adapter |
|---|---|
| AST 扫描器（`stage2_ast` 的 `SCANNER_CODE`） | `scanner_code()` |
| 测试文件判定（4 份近似副本） | `is_test_path()` / `test_root_for()` |
| 包/测试/fixture 推断 | `infer_package_files()` / `infer_test_files()` / `infer_fixture_files()` |
| pytest 输出解析 | `parse_test_output()` |
| base 镜像 `python:3.11-slim` | `scanner_image()` / `default_base_image()` |
| dataset tags 写死 `"python"` | `dataset_tags()` |

**优势**：

- **加一种语言 = 新写一个 `*Adapter`，核心流水线一行不改**（现在只实现 `PythonAdapter`，接口留好但不提前写第二个）。
- **同一语言内的红利立竿见影**：pytest 之外的 unittest/nose 只需在 `PythonAdapter` 内多加一条解析规则，不用碰 pipeline。
- **消除漂移**：测试文件判定原来 4 份副本各有微差，现在单一来源。

### 2.3 `ConditionalGraph` / profile 路由 —— 条件分路

让流水线的**形状取决于「这是什么仓库」**：`good`→完整链路，`hard`→放行但打标（留给将来注入 pty/gpu 能力的特殊子图），`unsuitable`→直接拒绝。路由**由 profile 数据 + 图规则决定，不由模型现场决定**，仍然确定、可测、免费。主线上做成 `--enable-profile` 开关，默认关，不影响现有全流水线。

### 2.4 `CapabilityProbe` —— 先探环境再跑

跑之前先探目标机**能做什么**：`has_docker` / `has_gpu` / `has_network` / **`can_pull_images`** / `cpu_count` → `max_parallel`。

**优势**：把「pipeline 假设了目标机能力」（05 文档踩的坑：docker 不能 pull、容器碰不到宿主代理）变成**先看清环境再决定怎么跑**。

> 实测（[server] 128 核 GPU 机）：docker/gpu/network 全探到，`max_parallel=126`。

---

## 3. 真实验证中顺带做的优化/修复

在 [server] 上用**真 DeepSeek + 真 GitHub 仓库**端到端跑通的过程中，发现并修掉：

| 修复 | 问题 | 价值 |
|---|---|---|
| **materialize CLI-import 修复** | 剥离可编辑安装后，`/workspace` 解答对**测试 spawn 的子进程 CLI** 不可 import → CLI 测试挂 | glom 从 **0.995 → 1.0**；让「带 CLI 子进程测试的仓库」也能自验证通过 |
| profile_probe 3.6 兼容 | [server] 系统 `python3` 是 3.6.9，不支持 `from __future__ import annotations` | 探针在任何 ≥3.6 的 `python3` 上都能跑 |
| DeepSeek provider 超时 | `http.client` 超时 600s 太长，代理丢 socket 时 agent2 挂死十几分钟 | 收到 180s，挂死消失（agent2 111 次工具调用零失败） |
| dry_run 清理 bug | 清理容器 root 日志失败在 `set -e` 下遮住了 reward | dry_run 干净地报 reward 而非 ERROR |

---

## 4. 相对 GitHub 主线的净增量（对照）

| 能力 | 我们的泛化 | GitHub 主线 |
|---|---|---|
| profile 画像 + 条件路由 | ✅ | ❌ |
| LanguageAdapter（收拢语言假设） | ✅ | ❌（内联散落） |
| CapabilityProbe | ✅ | ❌ |
| materialize CLI-import 修复 | ✅（egym `.pth` / 主线 `PYTHONPATH`） | ❌（有同一 bug） |
| —— | | |
| oracle_gate / oracle_repair（验证+修复回路+归因） | 🟡 只有 dry_run（子集） | ✅（更完整） |
| instance_tuning（solve_probe + 泄漏门禁） | ❌ | ✅ |

**结论**：合并版 = **主线的「末端质量门禁 + 修复」半边** + **我们的「泛化（看得见 + 收拢 + 探环境）」半边**。两半互补，各自补上对方缺的一半。

---

## 5. 验证状态（诚实）

| 版本 | 验证程度 |
|---|---|
| **egym 叉 + 泛化（[server] live）** | ✅ **真实环境端到端验证**：真 DeepSeek 把 glom 202 个测试跑通、产出完整 Harbor 实例 + 362MB 镜像、**dry_run 自验证 reward=1.0**；profile 两条分支（good 放行 / unsuitable 丢弃）都实测；CapabilityProbe 实测。已推进到 live 部署（备份可回滚）。 |
| **GitHub 主线合并版（`merge-generalization` 分支）** | 🟡 **只做确定性单测（62 过）**：泛化三件套 + CLI-import 修复已适配移植，但**端到端未验证**（主线需要 kka 基础设施，从当前环境够不到）。 |

---

## 6. 一句话总结

**相对 GitHub 最新版，我们优化的是「泛化能力」：**

- **1 个确定性入口（profile）** 让系统看得见输入的多样性；
- **1 个适配层（LanguageAdapter）** 把语言假设收拢成「加代码而非改代码」；
- **2 个探测（ConditionalGraph 分路 + CapabilityProbe 探环境）** 让流水线按情况和环境选路径；
- 外加真实验证中修掉的 **CLI-import / provider 超时 / 3.6 兼容 / dry_run 清理** 四个实证问题。

让流水线从**「假设所有仓库都长一样、偏离就撞墙」**，变成**「先画像看清、按适配层分路、不合适的提前出局」**。
