# TeamFactory 两线分叉 · 逐文件合并评估

> 日期：2026-07-20
> 触发：核对 GitHub `Th33h9/TeamFactory`(主线，07-20 HEAD `a241894`)与本地 `.egym_sync/`（泛化线）后，发现两者已互不兼容分叉。
> 结论先行 → §7。**本文只做评估，不改任何代码。**

---

## 0. 血缘关系（git 证据）

| 代码位置 | 是什么 | 时间点 |
|---|---|---|
| GitHub `Th33h9/TeamFactory` | **canonical origin，主线**，持续推进「生成+修复」 | HEAD `a241894` @ 2026-07-20 |
| 本地 `TeamFactory/`（git 仓库） | 主线的**旧 checkout**，`origin` 正指向 Th33h9 | 停在 `8ec6e258` @ 2026-07-10，落后主线约 10 天 |
| `.egym_sync/`（我在改的） | 从 07-10 附近老基座分出的**独立叉**：声明式图 + DeepSeek + 泛化 | doc 05（07-13）起，+ 我的阶段二（07-15/16） |

**两条叉从 07-10 老基座各走各路，互不进对方主线。** 主线走 oracle 修复；egym 走声明式图 + 泛化。

---

## 1. 文件三分类

**① 仅 egym 有（候选移植物）**
`adapters/`(base/python/__init__)、`profile.py`、`profile_probe.py`、`capabilities.py`、`dry_run.py`、`graph.py`、`executors.py`、`offline.py`、`providers/deepseek_agent.py`、`providers/__init__.py`

**② 仅 GitHub 主线有（egym 缺，且更完整）**
`stages/oracle_gate/`、`stages/oracle_repair/`(contracts/evidence/oracle_runner/validation/prompt/README)、`stages/instance_tuning/`(hyperdistill/image_repair/remote_agent/…)、`tests/`(4 个真单测)

**③ 两边都有、且都已分叉（无一 IDENTICAL）**
`scheduler.py`、`cli.py`、`config.py`、`artifacts.py`、`remote.py`、`repo_source.py`、`__init__.py`、`__main__.py`、`stages/agent1/stage.py`(+prompt)、`stages/agent2_stage3/stage.py`(+prompt)、`stages/stage2_ast/stage.py`、`providers/remote_claude.py`

---

## 2. 共有文件的冲突严重度（GitHub vs egym，diff 增删行）

| 文件 | +egym/-egym | 冲突性质 | 合并处置 |
|---|---|---|---|
| `scheduler.py` | 319 / 278 | **根本不兼容**：egym 用声明式 `StageGraph`+`StageResult`；主线用 `STAGE_OBJECTS` dict + stage 返回**字符串** next | **以主线为准，不合并** |
| `stages/agent2_stage3/stage.py` | 824 / 1164 | 两边都重度改，几乎整文件不同（主线 1164 行，加了 api_manifest、更多 materialize/repair 逻辑） | **以主线为准**；我的 adapter 改动(小)在其上重做 |
| `stages/stage2_ast/stage.py` | 149 / 477 | 主线扩展了扫描器(477)；egym 把 SCANNER 抽进 adapter(149) | **以主线为准**；重做 SCANNER 抽取 |
| `stages/agent1/stage.py` | 196 / 127 | egym 加了 offline/deepseek 分支；主线是老结构 | 以主线为准 |
| `remote.py` | 58 / 68 | **egym 有 Executor 抽象(executors.py)+`scp_to_remote`；主线两者都无**（只有直连 ssh 的 `run_remote`/`scp_from_remote`/`q`） | 见 §4 依赖链 |
| `cli.py` | 116 / 129 | 主线有 12 处 `oracle_*` 参数(修复默认开)；egym 有 enable-profile/dry-run | 以主线为准，加 profile 开关 |
| `config.py` | 35 / 30 | egym 有 DeepSeek/executor/offline 默认；主线无 | 以主线为准 |
| `artifacts.py`/`repo_source.py`/`__init__`/`__main__`/prompts/`remote_claude.py` | 各自分叉 | 中小分叉 | 以主线为准，egym 增量按需重做 |

> 要点：**不止新 stage 分叉，几乎每个共有文件都分叉了。** 所以合并不能"两边取并集"，只能"选一条为底，把另一条的净增量重做上去"。

---

## 3. dry_run vs oracle_gate —— 去留判定

**结论：废弃 egym 的 `dry_run`。** 主线的 `oracle_gate`+`oracle_repair` 是它的**严格超集**：

| 能力 | egym `dry_run` | 主线 `oracle_gate`/`oracle_repair` |
|---|---|---|
| oracle 答案跑 test.sh，reward≥1.0 才过 | ✅ | ✅（OracleProbe×10） |
| 失败后诊断 | ❌ | ✅ |
| 失败归因到 agent1/stage2/agent2 (`responsible_stage`) | ❌ | ✅（= 文档阶段一 `triage`） |
| 事务式修复 + recheck + 回滚 | ❌ | ✅ |
| 泄漏门禁 | ❌（我列为待做 `leak_audit`） | ✅（在 `instance_tuning`） |
| solve_probe（真 agent 试做定难度） | ❌（文档阶段三） | ✅（`instance_tuning` Hyperdistill，Sonnet 4.6 实解） |

**主线其实已经把 doc 06 阶段一(末端门禁)+ 阶段三的一大半建好了，且更完整。** 我的 `dry_run` 无移植价值。

---

## 4. 移植依赖链（关键前置）

我的三个泛化模块对 egym-only 基础设施的依赖：

- `dry_run.py` → `graph.StageResult` + `remote.scp_to_remote` + Executor 抽象 → **废弃，无需处理**
- `profile.py` → `adapters`（先移）+ `graph.StageResult`（主线无 graph）+ `remote.scp_from_remote`（主线有）
- `capabilities.py` → 只要 `remote.run_remote` + `prepare_sshpass`（**主线都有**）
- `profile_probe.py`、`adapters/*` → 纯 stdlib / 无 scheduler 依赖

**注意：主线 `remote.py` 没有 `scp_to_remote`、没有 Executor 抽象。** 但既然 `dry_run` 废弃，唯一还要 push 文件的是 profile 的 shallow-clone（用的是 `run_remote` 里 git clone，不需要 scp_to_remote）→ 所以**不必移植 executors.py**。

---

## 5. 逐组件移植成本（以主线为底）

| egym 组件 | 移植成本 | 说明 |
|---|---|---|
| `capabilities.py` | **★ 低** | 只依赖主线已有的 `run_remote`/`prepare_sshpass`；改下 import 即可。独立诊断工具，不进流水线，零冲突 |
| `profile_probe.py` | **★ 低** | 纯 stdlib 自足，直接可用 |
| `adapters/base.py` `__init__.py` | **★ 低** | 无依赖，直接可用 |
| `adapters/python.py` | **★★ 中** | `SCANNER_CODE` 要从主线的 stage2_ast(477 行，已扩展)重新抽取；`is_test_path`/`infer_*` 要对齐主线 agent2_stage3(1164 行)里的现版本，需人工核对 |
| `profile.py`(ProfileStage) | **★★ 中** | ①返回值改成老式**字符串**(`""`/`"agent1"`)而非 StageResult；②suitability 路由直接在 stage 里 `return`——**ConditionalGraph 不用移**，老式 scheduler 字符串返回天然支持条件路由；③在主线 `STAGE_OBJECTS` 注册、`FIRST_STAGE` 改 profile 或加开关 |
| `graph.py` / ConditionalGraph | **不移植** | 声明式图是 egym 线专有；主线靠字符串返回做路由，用不上 |
| `dry_run.py` | **不移植** | §3，被 oracle_gate 超集覆盖 |
| `executors.py` | **不移植** | §4，废弃 dry_run 后无 push 需求 |
| `offline.py` / `deepseek_agent.py` | **另议** | 属「DeepSeek 迁移」独立议题(doc 05)，与泛化无关，单独决定要不要上主线 |

**净移植物 = 泛化三件套：`profile`(+probe) + `LanguageAdapter` + `CapabilityProbe`。** 其余(dry_run/graph/executor)或废弃或不需要。

---

## 6. 反方向（以 egym 声明式图为底，把主线搬过来）的代价

不推荐。要把主线的 `oracle_gate`/`oracle_repair`/`instance_tuning`(三个大 stage，含 hyperdistill/image_repair/事务提交)全部改写成返回 `StageResult`、接进声明式图，且要一并吃下主线重度改过的 agent2_stage3(1164 行)。**工作量远大于把泛化三件套搬上主线**，且丢弃主线正在持续维护的事实。

---

## 7. 推荐路线

**以 GitHub 主线为底，只把泛化三件套移过去。**

1. 主线已更完整（末端门禁 + 修复 + 归因 + 泄漏门禁 + solve_probe），且是被持续维护的 canonical origin。
2. 移植清单（成本从低到高）：
   - `capabilities.py`（★ 直接放，独立工具）
   - `profile_probe.py` + `adapters/`（★~★★，adapter 的 SCANNER/helper 需对齐主线现版）
   - `ProfileStage`（★★，改字符串返回 + 注册进 STAGE_OBJECTS，条件路由内联）
3. **废弃**：`dry_run`、`graph.py`/ConditionalGraph、`executors.py`。
4. **另开议题**：DeepSeek/offline 要不要上主线（与泛化解耦，单独评估）。

### 待你拍板的前置问题
- [server] 机器当前实际在跑的是哪一版？(主线 07-20？还是 egym 泛化叉？) 这决定移植的目标基座。
- profile 默认开还是加 `--enable-profile` 开关上主线？

### 风险
- adapter 的 `SCANNER_CODE`/`is_test_path` 抽取必须对齐主线**现版**的 stage2_ast/agent2_stage3，否则引入行为漂移——移植时需逐函数比对，不能照搬 egym 版。
- 主线 07-20 之后可能还在推进，移植前应先 `git pull` 拿最新，避免又基于旧版做。
