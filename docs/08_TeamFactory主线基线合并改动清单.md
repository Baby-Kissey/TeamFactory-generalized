# 以 GitHub 主线为基线 · 泛化能力合并改动清单

> 日期：2026-07-20
> 前置：`07_TeamFactory两线合并评估.md`（结论：以主线为底，只移泛化三件套）
> 基线：`Th33h9/TeamFactory` HEAD `a241894`（2026-07-20，"Expand generation and repair pipeline"）
> 本文 = 在该基线上"合二为一"需要的**逐文件改动**。所有行号基于上述 HEAD，移植前先 `git pull` 复核。

---

## 0. 目标与原则

- **只移真·净新增**：`profile`(+probe)、`LanguageAdapter`、`CapabilityProbe`。
- **丢弃**：`dry_run`（被主线 `oracle_gate`/`oracle_repair` 超集覆盖）、`graph.py`/`ConditionalGraph`（老式 scheduler 字符串返回天然支持条件路由）、`executors.py`（无 `scp_to_remote` 需求）。
- **另议**：`offline.py`/`deepseek_agent.py`（DeepSeek 迁移，与泛化解耦）。
- **主线适配三铁律**（已逐一核实，见 §5）：主线 stage 返回 **str** 非 `StageResult`；`ItemRef` **无 `attempt`**；`write_stage` **无 `event_row`**；主线 `config` **无 `DEFAULT_EXECUTOR`/`DEFAULT_SCANNER_IMAGE`**；主线 `repo_source` **无 `is_local_source`/`local_path_from_source`**。

---

## 1. 新增文件（直接搬，改动见标注）

| 新文件 | 来源 | 移植改动 |
|---|---|---|
| `teamfactory/adapters/base.py` | egym 同名 | **零改**，直接搬 |
| `teamfactory/adapters/__init__.py` | egym 同名 | **零改**（`get_adapter`/`supported_languages`） |
| `teamfactory/adapters/python.py` | egym 同名 | **两处必改**，见 §2 |
| `teamfactory/profile_probe.py` | egym 同名 | **零改**（纯 stdlib） |
| `teamfactory/profile.py` | egym 同名 | **必改**，见 §3 |
| `teamfactory/capabilities.py` | egym 同名 | **小改**（去 executor），见 §4 |

---

## 2. `adapters/python.py` —— 两处必须对齐主线（否则功能回退）

1. **`SCANNER_CODE` 必须用主线的扩展版，不要用 egym 版。**
   - 主线 `stages/stage2_ast/stage.py` 的 `SCANNER_CODE` 是 **359 行**，比 egym 的 261 行多了 `module_name_for` / `project_module_inventory` / `is_repo_module` / `imported_repo_symbols` 等（服务于 API 覆盖检查，见主线 `API覆盖检查问题记录.md`）。
   - ⚠️ 若照搬 egym 的 SCANNER，会**悄悄回退主线的 API 覆盖扫描**。→ 把主线 stage2_ast 里那份 `SCANNER_CODE` 字符串**原封搬进 adapter**。
2. **helper 已核实与主线逐字相同，直接搬。**
   - `is_test_path` / `test_root_for` / `unique_existing` / `infer_package_files` / `infer_test_files` / `infer_fixture_files`：与主线 `agent2_stage3` 模块级定义 **6/6 逐字一致**（`test_root_for` 唯一"差异"只是尾部空行）。无漂移风险。
3. **去掉对 `config.DEFAULT_SCANNER_IMAGE` 的依赖**（主线 config 无此常量）：
   - `scanner_image()` 与 `default_base_image()` 直接返回 `"python:3.11-slim"`（与主线 stage2_ast 硬编码一致），**或**在 config 加常量（见 §7，推荐后者做单一来源）。
   - `dataset_tags()` 保持 `["code-generation","0-to-1","teamfactory","python",project_name]`。

---

## 3. `profile.py` —— 必改（去掉 egym 专有依赖，改成主线风格）

| 位置 | egym 现状 | 主线改法 |
|---|---|---|
| import | `from teamfactory.graph import StageResult` | **删除** |
| import | `from teamfactory.repo_source import is_local_source, local_path_from_source` | **删除**（主线无这两个函数）；`profile_remote` 里去掉本地源分支，**始终 `git clone --depth 1`** |
| `ProfileStage.run` 返回 | `return StageResult.success()` | 返回 **str**：good/hard → `return "agent1"`；unsuitable → 记录后 `return ""`（丢弃）；fail-open 异常分支 → `return "agent1"` |
| 路由 | 依赖 `graph` 的 `Edge`/`is_unsuitable` 条件边 | **内联**：`suitability=="unsuitable"` 时 `return ""`，否则 `"agent1"`。ConditionalGraph 不需要 |
| `write_stage(..., event_row=...)` | 有 `event_row` | **删 `event_row=` 参数**（主线 write_stage 无此形参） |
| `ref.attempt` | 用于 error append | **删除或 `getattr(ref,"attempt",1)`**（主线 ItemRef 无 attempt） |

> `run_remote` / `scp_from_remote` / `q` / `prepare_sshpass` 主线 `remote.py` 全有且签名一致——**这部分零改**。

---

## 4. `capabilities.py` —— 小改（去掉 executor 概念）

- CLI 的 `--executor` 默认取 `config.DEFAULT_EXECUTOR`——主线 config **无此常量**。→ **删掉 `--executor` 参数**及 `build_cli_args`/`SimpleNamespace` 里的 `executor` 字段（主线只有 ssh，`run_remote` 也不看 executor）。
- 其余零改：`probe_capabilities` 用 `run_remote`（主线有）、`parse_capabilities` 纯逻辑、`prepare_sshpass`（主线有）。
- 定位：它是**独立诊断工具**（`python -m teamfactory.capabilities`），不进流水线，零冲突。

---

## 5. `scheduler.py` —— 注册 profile 为入口（约 6 处）

主线用模块级常量 `STAGE_OBJECTS`(L21) + `FIRST_STAGE="agent1"`(L27)，stage 返回字符串路由。加 profile 有两种做法：

**做法 A（推荐，opt-in）：把两个常量下沉为实例属性，`--enable-profile` 开关**
- L15-18 附近 `import`：加 `from teamfactory.stages.profile import ProfileStage`（把 `profile.py` 放 `stages/` 下，或 `from teamfactory.profile import ProfileStage`）
- `__init__`：
  ```python
  self.stage_objects = dict(STAGE_OBJECTS)
  self.first_stage = FIRST_STAGE
  if getattr(args, "enable_profile", False):
      self.stage_objects = {"profile": ProfileStage(), **STAGE_OBJECTS}
      self.first_stage = "profile"
  ```
- 把这些**常量引用改成 `self.` 版**：L40-41 建 queues、L98/L106（日志 first_stage）、L143 `next_stage in STAGE_OBJECTS`、L171/L178（`FIRST_STAGE` 装配）、L211 `STAGE_OBJECTS[stage].run`。共约 6 处。
- `stage_limit`(L219) 可选加 `if stage=="profile": return int(getattr(self.args,"profile_concurrency",0) or 0)`；留 0（不限）即可。

**做法 B（最简，默认开）**：`FIRST_STAGE="profile"` 且 `STAGE_OBJECTS` 加 `"profile"`。改动最少但改变默认行为，不推荐首轮就这么做。

> profile → `"agent1"` 之后的链路（agent1→stage2_ast→agent2_stage3→oracle_repair）**完全不动**。已核实主线返回链：stage2_ast→`"agent2_stage3"`(L469)、agent2_stage3→`"oracle_repair"`(L532)。

---

## 6. `stage2_ast/stage.py` 与 `agent2_stage3/stage.py` —— adapter 驱动（小切口）

主线这两个文件很大（stage2_ast 477、agent2_stage3 1164 行，含 oracle/api_manifest 逻辑），**只动下面几处，别碰其余**。

### 6.1 `stage2_ast/stage.py`
- 顶部 `import`：加 `from teamfactory.adapters import get_adapter`。
- 删模块级 `SCANNER_CODE`（L14 起那份，已搬进 adapter §2）。
- `run()` 注入点（已核实在 L392-401 heredoc）：
  - `{SCANNER_CODE}`(L395) → `{scanner_code}`，其中 `run()` 内加：
    ```python
    profile = read_stage(args, ref.task_id, "profile", {}) or {}
    language = str((profile.get("profile") or {}).get("language") or "python")
    adapter = get_adapter(language)
    scanner_code = adapter.scanner_code()
    scanner_image = str(getattr(args, "scanner_image", "") or adapter.scanner_image())
    ```
  - docker run 里的 `python:3.11-slim`(L400) → `{scanner_image}`；同步 L445 的记录字段。
- 返回值 `"agent2_stage3"`/`""` **不变**。

### 6.2 `agent2_stage3/stage.py`
- 顶部 `import`：加
  ```python
  from teamfactory.adapters import get_adapter
  from teamfactory.adapters.python import (
      infer_fixture_files, infer_package_files, infer_test_files, is_test_path, test_root_for,
  )
  ```
- 删模块级 `is_test_path`(L238)、`test_root_for`(L245)、`unique_existing`(L258)、`infer_package_files`(L271)、`infer_test_files`(L287)、`infer_fixture_files`(L298)（已搬进 adapter；注意**别删** TEST_SH 字符串里 L54/L62 的容器内副本）。
- `write_task_toml`(def L320)：把硬编码 tags(L328) 参数化为 `tags: list[str]`，`toml_array(tags)`。
- 调用点(L949)：改为
  ```python
  profile = read_stage(args, ref.task_id, "profile", {}) or {}
  language = str((profile.get("profile") or {}).get("language") or "python")
  tags = get_adapter(language).dataset_tags(project_name)
  write_task_toml(instance_dir / "task.toml", instance_name, project_name, remote_image_archive, tags)
  ```

---

## 7. `cli.py` / `config.py`

- `cli.py`：加 `--enable-profile`（做法 A）、`--profile-timeout`（默认 600）；可选 `--scanner-image` 覆盖。放在 `build_parser` 末尾即可。
- `config.py`（可选，推荐）：加 `DEFAULT_SCANNER_IMAGE = "python:3.11-slim"`，让 adapter 与 stage2 共用单一来源（否则 adapter 内硬编码亦可）。

---

## 8. 测试

- 从 egym 的 `test_generalization.py` 挑**与移植物相关**的用例搬进主线 `tests/`（它已有 pytest 结构）：
  - 保留：LanguageAdapter（含 `parse_test_output`、helper 等价）、profile_probe 分类（good/unsuitable/hard-tty/gpu/service/syspkg/非python）、CapabilityProbe 解析。
  - **删除**：ConditionalGraph/`build_graph`/`graph` 相关用例（不移植）。
  - **改写**：profile 路由用例——从"next_stage 返回值"角度测 `ProfileStage.run` 返回 `""`（unsuitable）/`"agent1"`（good/hard），不再测 Edge。
- adapter 的 SCANNER 用主线版后，可加一条：`get_adapter("python").scanner_code()` 含 `imported_repo_symbols`（防止误用 egym 旧版）。

---

## 9. 丢弃/不搬清单（明确）

| 不搬 | 原因 |
|---|---|
| `dry_run.py` | 主线 `oracle_gate`+`oracle_repair` 超集（reward=1.0 门禁 + 诊断 + responsible_stage 归因 + 事务修复回滚） |
| `graph.py` / `Edge` / `ConditionalGraph` / `StageResult` / `Outcome` | 主线老式 scheduler 字符串返回天然支持条件路由，无需声明式图 |
| `executors.py` | 废弃 dry_run 后无 `scp_to_remote`/push 需求；profile/capabilities 只用主线已有 `run_remote`/`scp_from_remote` |
| `offline.py` / `providers/deepseek_agent.py` | DeepSeek 迁移独立议题，与泛化解耦，单独评估 |

---

## 10. 验证顺序 & 风险

**顺序**
1. 本机：新增 adapters/profile_probe/capabilities 单测过（改后的 tests/）。
2. 远端 smoke：`--enable-profile` 跑几个已知仓库 + 一个 PyInquirer 类，确认判 `hard`、`unsuitable` 被 `return ""` 丢弃、其余正常进 agent1→…→oracle_repair。

**风险 / 已核实点**
- ✅ 6 个 helper 与主线逐字相同 → 直接搬无漂移。
- ⚠️ SCANNER 必须用主线 359 行版（否则回退 API 覆盖）——**最容易踩的坑**。
- ✅ profile/capabilities 依赖的 remote API 主线全有。
- ⚠️ 主线 `ItemRef` 无 `attempt`、`write_stage` 无 `event_row`、`config` 无 `DEFAULT_EXECUTOR`/`DEFAULT_SCANNER_IMAGE`、`repo_source` 无 `is_local_source`——§3/§4/§7 已逐条给出改法。
- ⚠️ 主线可能在 07-20 后继续推进，动手前 `git pull` 复核行号。

---

## 11. 待你拍板的前置问题（不阻塞列改动，但决定落地基座）
1. **[server] 机器当前实际跑的是哪一版**（主线 07-20 / 泛化叉）？决定移植目标基座与是否要一并处理 DeepSeek。
2. profile 上主线用**做法 A 开关**（推荐）还是**做法 B 默认开**？
