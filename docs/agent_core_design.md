# MatCalcAgent AgentCore 架构设计（v1 · 契约-证据双闭环 + 闸门唤醒）

> 定稿：2026-12-25
> 架构决策授权：用户明确指示「不用理会现在的市面上的一些架构，完全根据你觉得怎么能够高效精准快速完美的解决问题来设计」，并已指定开发对象为「MatCalcAgent 的智能体/多智能体层（当前仓库）」。因此本文采用自主拍板 + 直接实现，不再做开放式问卷。
> 地位：在现有 **63 个确定性 MCP 工具**（契约不动）之上新增的**自主执行与核验层**（Python 包 `server/matcalc/agent_core/` + CLI `scripts/agent_core.py` + DSH skill）。

---

## 1. 为什么现有形态不能自主做好材料计算（代码级证据）

我们核对了仓库当前真实实现，自主闭环面临的**不是“提示词不够聪明”，而是结构性缺口**：

| 缺口 | 现状代码证据 | 后果 |
|---|---|---|
| 只看 TOTEN 就标 `done` | `workflows.py:621-647` `_vasp_settle` 只要本地 OUTCAR 匹配到最后一个 TOTEN 就置 `done`，不查电子/离子收敛、正常结束、U 值、ISMEAR、POTCAR | 把未收敛或跑错协议的 OUTCAR 当正确结果进入形成能 |
| `auto_submit` 只认本地已有 OUTCAR | 同上：本地无 OUTCAR 才尝试提交；提交后状态仍是 `waiting_submit`，核心层**没有下载 OUTCAR 的函数** | 不人工搬文件就永远卡住 |
| `jobs.submit_only` 只会 Torque `qsub` | `jobs.py:46-63, 127` 固定生成 `#PBS` 并执行 `qsub run.pbs`；`vasp_inputs.generate_sbatch` 又默认 `load_config()` 不带 node 参数 | 主力 Slurm 集群（bkzhang）无法走核心 auto_submit；Slurm 脚本漏 `--mem` 永远 PENDING（`MinMemoryCPU`） |
| 失败无幂等回执 + 远端目录碰撞 | `workflows.py:650-686` 提交失败不写 `submitted_job`，下次 advance 盲目重投；`job_name=f"{idx}_{step['name']}"` 不含 `wf_id`（`jobs.py:117` 远端目录 `<workroot>/<project>/<job_name>`） | SSH 超时但远端已接单 → 重复投两个作业写同一目录；同模板并发任务互相覆盖远端目录 |
| 无失败态 / 无重试 / 异常丢进度 | `workflows.py:1158-1239` 步骤只有 `pending/waiting_submit/waiting_confirm/done`；handler 抛异常无 `try/except`，循环内已完成的 `key_results` 全部不落盘 | 024 自定义驱动被迫在仓库外猴子补丁 `_STEP_HANDLERS`（纯内存、重启即丢，`run_v2_campaign.py:947-968`），且单个下载失败导致整轮重新 scp |
| 软错误埋在正常视图字符串里 | handler 返回 `"错误..."` 但不改 status 时，`advance_workflow` 仍 `break`、落盘 revision+1 并返回 `"== 本次推进 =="` 开头文本 | 上层 Agent 用 `startswith("错误")` 判错会漏检；模型每轮解析中文视图字符串又慢又易错 |
| 真实经验只活在一次性脚本里 | SCF 三级阶梯、`prev/` 归档、OUTCAR 反解 U（容差 0.06）、`NSW=0` 静态阶段审计、`conttar` 续算、远端 `cat` 拼 POTCAR，都只在 `scripts/campaigns/024_CuFeMn_V/` | 换任何别的体系就用不上；会话重启后 MCP 进程根本不认识 `'cu'`/`'v2'` handler |
| LLM 轮询 / 聊天协作代价高 | `dsh-plugin` 每次 bridge 调用新起 Python（inbox ack 串行 N+1 个子进程）、无超时器、模型消费前就 ack（见 `dsh-plugin/index.js:112-167`） | 慢、丢事件、上下文腐坏；多轮“继续”把数值和位点上下文传丢 |

真实科研事故也早已给出反例：
- **024 v1 U 键错配**（Mn 6.2 / Fe 3.9 / Ni 4.0 错位）导致整批形成能结论反转（`HANDOFF.md` §7.2）；
- **INCAR 会撒谎**：回传数据 8/24 目录 INCAR 写 `ISMEAR=-5` 而 OUTCAR 实际是 `1`（§7.8 #3）；
- **弛豫末态能量 ≠ 统一静态能量**：差 0.002–1.74 eV，17/24 静态与弛豫磁矩跳变，`<0.1 eV` 排序不可信（§7.3/§7.6）；
- **SCF 三级阶梯被真机验证有效**：`NELM=100` → `NELM=240` → `NELM=240 + AMIX=0.2/BMIX=1e-4/AMIX_MAG=0.8/BMIX_MAG=1e-4`（纯算法参数，不改泛函/k 点/展宽），第 3 级曾救回默认混合卡 2 小时的缺陷（§7.8 #6）。

---

## 2. 目标与非目标

### 目标（按优先级）
1. **精准（第一优先级）**：
   - 参数由契约生成并双重核验；**OUTCAR 是运行时协议唯一判据**（反解 U/ISMEAR/ENCUT/IVDW/NSW/POTCAR TITEL 序/核数，不信 INCAR 自报）。
   - 任何改变物理结果的参数变更（POTCAR 变体、U、ENCUT、k 网格、泛函/展宽）都会产生新的 `contract_hash`；哈希变化自动使旧审批失效、禁止与旧能量混算。
   - 能量比较只走**统一静态**（弛豫收敛后自动派生静态子任务），并按协议指纹分组；磁矩跳变伴随小能量差时自动降级置信度。
   - LLM 写的总结必须过**数值接地校验**：每个数字都要能在已核验证据值中找到按小数位数舍入对应的值。
2. **高效（省 token、省集群机时）**：
   - 热循环（生成→提交→轮询→收集→协议审计→白名单修复→派生静态→出表）**100% 确定性 Python，0 LLM token**。
   - **内容寻址去重**：相同 `(contract_hash, role, poscar_sha256)` 的已核验静态结果直接复用（跨 run 项目内缓存，校验文件 sha256 后才复用）。
   - 远程队列状态**按节点一次 SSH 批量查询**，不做每个分支一次 SSH。
3. **快速（墙钟时间）**：
   - 分支级并行在集群上跑；本地多分支一轮 tick 内并行处理收集与核验。
   - **不可变 attempt 目录**：每次提交/重试都用独立目录 `<branch>/a<attempt>`（本地与远端同构），绝不与在跑作业共用目录、绝不 `mv/rm` 在跑目录。
   - 超时也安全认领：远端用唯一作业名 + `.job_id` 文件幂等提交，超时重试先查队列与 `.job_id`，认领已有作业而不是重投。
4. **完美（边界诚实、可恢复）**：
   - **闸门唤醒（Gate Wake-up）**：自主后台进程一直跑到达标或遇到必须人拍板的闸门，然后写 `wake_event.json` 并退出；在 DSH 里作为后台 Job 运行时，作业结束事件天然唤醒宿主 LLM，只在闸门处打扰用户。
   - 崩溃/重启任意时刻安全恢复：账本文件锁 + 原子替换 + `revision` CAS + 远端 `.job_id` 回执。
   - 不直写 Vault：只产 candidate 片段到 `outputs/<project>/reports/note_*.md`。

### 非目标（明确不做）
- 不改 `server/main.py` 注册循环、不改 `tests/test_registry.py` 的 **63 工具锁**。
- 不做多角色互相聊天的“AI 公司”（无 Planner/Reviewer/Worker 人格互发自然语言）。
- 不替换 `workflows.py` 既有模板行为、不修改任何历史 `state.json`（保持存量测试与在跑任务完全不受影响）。
- 不建第二套长期记忆：账本与缓存都放在 `server/outputs/<project>/`（运行态产物），可重建、可清理，长期知识仍只进 Vault。

---

## 3. 候选方案与取舍（Approaches）

| 方案 | 核心形态 | 为什么取舍 |
|---|---|---|
| A. 市场常见多智能体对话框架（AutoGen/CrewAI 式角色群聊，或 ReAct 大循环） | 建模/提交/审查多个 LLM 角色互发消息；每个事件唤醒 LLM 决定下一步 | **否决**：协调靠自然语言会丢精度；LLM 轮询一次几毛到几块且慢；上下文一长就漂移（本会话历史已有“头基朝外/朝内”十轮漂移实证）。它优化的不是物理正确性。 |
| B. 在 `workflows.py` 模板状态机上继续打补丁 + 新增一批 MCP 工具 | 扩展线性 `step.type`，增加 `failed/retry/collect` 等工具 | **否决**：破坏 63 工具契约或迫使三处同步改共享文件；线性模板表达不了“弛豫收敛后动态派生 N 个静态、同组共享参考态、按指纹分组比较”的分支图；历史 `state.json` 兼容包袱重。 |
| **C. 契约-证据双闭环 + 闸门唤醒（本设计）** | 独立子包 `matcalc/agent_core/`：不可变契约哈希 → 纯函数四拍（取证/核验/决策/执行）→ 白名单有界修复 → 闸门唤醒。LLM 只在 3 个类型化插座出现 | **采纳**：热路径零 LLM token、每次状态转换有确定性证据与回执；幂等和可比性由代码保证；不碰 63 工具锁和存量 `state.json`；任何 MCP 宿主或纯 Python 都能用。 |

---

## 4. 总体架构：四拍闭环 + 三个窄插座

```text
┌────────────────────────────────────────────────────────────────────┐
│ 宿主（DSH 会话 / Claude Code / Codex / 人工终端）                     │
│  - 把用户需求编译成 spec.json（非 MP 的 U/偏离 MP 赝势必须显式确认）     │
│  - 后台 Job 启动：python scripts/agent_core.py run --spec spec.json  │
│       跑到达标或闸门 → 进程退出 → DSH Job 完成通知唤醒宿主            │
│  - 闸门处：ask_user_question 一次问清 → CLI approve → 再启动 run      │
└───────────────────────────┬────────────────────────────────────────┘
                            │ JSON / 文件系统（无长驻 IPC，无会话锁死）
┌───────────────────────────▼────────────────────────────────────────┐
│ AgentCore 确定性内核（0 LLM token 热循环）                             │
│                                                                    │
│  ① Sense（只读取证）: ledger.json + 本地输入/OUTCAR + adapter.poll  │
│  ② Verify（确定性核验）: contract 审计 / 输入审计 / 作业脚本审计 /    │
│                         OUTCAR 协议反解审计 / 数值接地校验          │
│  ③ Decide（纯函数策略）: policy.decide_branch → 唯一 Action          │
│  ④ Act（执行器）: backend.{prepare,submit,poll,collect} 执行并写    │
│                   回执（不可变 attempt 目录 + sha256）               │
└──────────┬───────────────────────────────────────────┬─────────────┘
           │ 仅异常超纲/归因困难时                        │ 仅收尾出 prose 时
┌──────────▼────────────────────┐           ┌────────────▼────────────┐
│ 插座 B：异常归因（可选 LLM）    │           │ 插座 C：文字解读（可选）  │
│ 输入：≤4KB 有界证据包           │           │ 输入：已核验数值 JSON     │
│ 输出：JSON 建议（必须过白名单） │           │ 校验：numeric_grounding   │
└───────────────────────────────┘           └─────────────────────────┘
```

（**插座 A「意图→契约草案」**在宿主会话侧由 skill 指导完成，落地为 `spec.json` 后仍必须通过 `contract.validate` 确定性门禁。）

### 为什么“闸门”和“自动修复”的界线这么画？
自动修复必须同时满足三条：
1. **只动纯求解器/几何续算参数**（`NELM/ALGO/AMIX/BMIX/AMIX_MAG/BMIX_MAG`，或弛豫未收敛时用 `CONTCAR` 续算），**不改物理哈密顿量**（ENCUT、ISMEAR/SIGMA、泛函、IVDW、U、POTCAR、k 网格一律不碰），因此 `physics_fingerprint` 不变，重算结果仍与原计划可比；
2. **有硬上限**（默认最多 2 次 SCF 重试、2 次离子续算），且每次都落在**新的 attempt 目录**，旧证据完整保留；
3. **协议核验类错误绝不自动重投**（U 不符、POTCAR 段序/变体不符、阶段不符 NSW、ENCUT/ISMEAR 不符）——这类错误重投一万次也是错的（024 v1 教训），立刻升闸门给人看精确 diff。

必须人拍板的闸门（`gate`）分两类（**这是审查后加固的关键语义**）：

- **常驻政策闸门**（`STANDING_GATE_KINDS`，同一 `contract_hash` 下获批一次即持续有效，防止重复打扰提交确认）：
  - `submit_approval`（`auto_submit=False` 放行提交）、`non_mp_u`（非 MP 官方/未确认来源建议 U 放行）、`node_quarantine`（隔离节点如 `hzw` 放行）。
- **一次性事件闸门**（每次失败铸造全新 `gate_id`，`CONSUME_GATE` 后立即落 `status="consumed"`，**绝不自动重放旧批准**，再失败必重新生成新闸门等人拍板）：
  - `retry_exhausted`：SCF/离子修复预算耗尽（选项 `retry_once_more` / `abort`）；
  - `protocol_violation`：OUTCAR 协议审计失败（选项 `retry_once_more` / `retry_collect`（仅重下产物） / `abort`）；
  - `scheduler_failure`：OOM / 非零 ExitCode / Slurm 查不到作业号（选项 `retry_once_more` / `retry_collect` / `abort`）；
  - `submit_failed`：sbatch/qsub 确定性拒绝或上传失败（**与 SSH 124 超时的认领重试严格区分**，只给 `retry_submit` 新 attempt / `abort`，绝不自动连发）；
  - `collect_failed`：多次指数退避后仍未能回收 OUTCAR（只给 `retry_collect` **仅重下不重算** / `abort`，绝不把下载故障变成重算 VASP）；
  - `input_invalid`：本地输入审计未过（用户确认 `approve` 后清空错误放行，或 `abort`）。
- 另外提供显式主动终止接口 `Engine.abort_branches` / CLI `abort`（对仍 `running/submitted` 的分支锁外下发 `scancel`/`qdel`，不留孤儿作业）。
- 置信度问题（`<0.1 eV` 间距、磁矩跳变、`>0.1` 弛豫静态能量偏移等）**不弹阻塞闸门**，而是在 `summary`/`report` 中给出 `ranking_confidence="low"` 和具体 `reasons` 如实呈现。

---

## 5. 核心数据契约

### 5.1 `ProtocolContract`（`contract.py`）
字段（全部为 JSON 可序列化基本类型）：
- `name: str = "default"`、`scheme: str = "GGA"`（`GGA` 最低 ENCUT 520；`r2SCAN` 最低 ENCUT 680）
- `align_mp: bool = False`（True 时强制 MP 赝势目录名、只允许 MP 校准的 8 元素氧化物/氟化物 U，且数值精确等于 MP 表）
- `encut: int = 520`、`ismear: int = -5`、`sigma: float = 0.05`、`ediff: float = 1e-5`、`ivdw: Optional[int] = 11`
- `potcar: dict[str,str]`（元素 → 目录名，如 `Na_pv`；为空时按 `MP_POTCAR` 默认表展开；禁止裸元素名用于 MP 表内要求后缀的元素）
- `u_map: dict[str,float]`（元素 → U 值）、`u_source: str = "none"`（`mp_official` / `advisory` / `user_confirmed` / `none`）
- `ldau_l: dict[str,int]`（可选覆盖 l 通道：d=2, f=3, 不加=-1；f 通道自动要求 `LMAXMIX=6`，否则 4）
- `kpoints_grid: Optional[list[int]]`（如 `[5,5,1]`，Gamma 中心）或 `kpoint_density: float = 0.04`（MP 风格：MP 氧化物的 1000/atom 另可按 spec 传密度或显式 grid）
- `ispin: int = 2`、`magmom: dict[str,float]`（元素 → μB，展开为 `N*mu`）
- `extra_incar: dict`（**白名单仅限纯求解器旋钮** `NELM/NELMIN/NELMDL/ALGO/AMIX/BMIX/AMIX_MAG/BMIX_MAG/POTIM/NCORE/NSIM/MAXMIX`；所有物理键与 EDIFFG/NSW/LDAU 一律拒绝，且值经数值/枚举与换行/分号注入校验 —— 保证纯求解器参数不进物理指纹，也绝无注入面）

关键方法：
- `validate(species_order=None, anions=None) -> list[Finding]`
- `u_vectors(species_order) -> dict`（长度恒等于 `len(species_order)`）
- `physics_fingerprint() -> str`：sha256(canonical JSON)，包含 `scheme, align_mp, encut, ismear, sigma, ediff, ivdw, potcar, u_map, ldau_l, lmaxmix, kpoints_grid/kpoint_density, ispin, magmom`。**不含** `NELM/ALGO/AMIX/BMIX/...` 纯迭代参数——因此 SCF 阶梯重试的收敛能量依然合法可比！
- `contract_hash` = `physics_fingerprint()`（审批与缓存都以它绑定）。

### 5.2 `RunSpec`（JSON 文件）
```json
{
  "project": "demo_cufemn",
  "run_id": "o_vac_compare_v1",
  "node": "bkzhang",
  "ppn": 16,
  "mem_gb": 16,
  "auto_submit": true,
  "contract": {
    "name": "mp_gga_u", "scheme": "GGA", "align_mp": true,
    "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
    "u_map": {"Mn": 3.90}, "u_source": "mp_official",
    "kpoints_grid": [5, 5, 1], "ispin": 2, "magmom": {"Mn": 5.0}
  },
  "budgets": {"max_scf_retries": 2, "max_ionic_resumes": 2, "max_parallel_jobs": 16},
  "branches": [
    {"id": "parent", "group": "vac", "stage": "relax", "want_static": true,
     "coeff": -1.0, "poscar_path": "..."},
    {"id": "O2", "group": "vac", "stage": "static", "want_static": false,
     "coeff": 0.5, "poscar_path": "...", "is_reference": true},
    {"id": "site_A", "group": "vac", "stage": "relax", "want_static": true,
     "coeff": 1.0, "poscar_path": "..."}
  ]
}
```
约定：
- 组内结果值默认取 `energy_sigma0`（`energy(sigma->0)`，与 024 口径一致；若缺失回退 TOTEN 并在报告标注 `energy_source="toten_fallback"`）。
- 组能量 = `Σ coeff_i * E_i`（顶层 `group_modes: {"<group>": "mean"}` 可指定某组改为取均值）。
- `want_static=True` 的弛豫分支：弛豫核验通过后自动生成 `<id>__static` 子分支（`NSW=0, IBRION=-1, ISIF=2, ISTART=0, ICHARG=2, LWAVE=.FALSE., LCHARG=.FALSE.`），`coeff` 与 `group` 继承父分支；**算组能量时若某槽位 `want_static=True`，结算强制取静态子分支能量，绝不回退使用其父弛豫能量**。

### 5.3 账本与目录（已升级 v2，详见 §9；100% 在 `server/outputs/` 下）

> 当前默认是 **目录布局 v2**（见 §9）：账本落 `outputs/<project>/tasks/<task_id>/runs/<run_id>/ledger.json`，分支收在 `work/<branch>/a<N>`；旧 `agent_runs/<run_id>/` 原位只读兼容。下面 v1 示意仅作历史结构对照。

```text
outputs/<project>/agent_runs/<run_id>/
├── ledger.json               # {schema_version:1, run_id, project, spec_hash, contract_hash, revision, branch_order, branches, structures, gates, receipts}
├── ledger.json.lock          # 跨进程排他锁（O_EXCL + token 校验 + 超时陈旧锁回收），read-modify-write 都在锁内
├── wake_event.json           # run 循环退出时写入：{reason: "done"|"done_with_failures"|"human_gate"|"budget_walltime"|"stalled", gates, summary_groups, run_dir}
├── summary.json              # synthesize 产出（默认 write=False 纯内存；显式 synthesize(write=True)/run 收尾落盘）
├── report.md / comparison.csv / manifest.json
└── <branch_id>/
    ├── draft/                # 待提交候选输入草稿（INCAR/KPOINTS/POSCAR[/POTCAR]/job 脚本）
    ├── a1/                   # attempt 1（不可变）：input/ + collected/（原子落位）+ evidence.json
    ├── a2/                   # attempt 2：SCF 阶梯或离子续算/人工批准重投的全新独立目录
    └── ...
```
- **动态路径解析**：每次从 `os.environ.get("MATCALC_OUTPUTS_DIR")` 或 `common.OUTPUTS_DIR` 读取，不写死 import 时常量（避开仓库已知的 monkeypatch 陷阱）。
- 内容寻址缓存：`outputs/<project>/agent_core_cache.json`，键 `sha256(namespace(sim/real) | contract_hash | stage | want_static | poscar_sha256)`，值含 `outcar_path, outcar_sha256, evidence`；命中时重新读取该 `outcar_path` 复算 sha256 并重新跑 `audit_outcar` 通过后才允许 `reused`（绝不盲信缓存记录）。

实现模块（`server/matcalc/agent_core/`）：`types.py`（Finding）、`contract.py`（契约/MP 表/物理指纹）、`inputs.py`（INCAR/KPOINTS/双族作业脚本）、`verify.py`（输入/脚本/OUTCAR/数值接地核验）、`policy.py`（纯函数决策/SCF 阶梯/闸门）、`ledger.py`（文件锁+CAS+回滚账本）、`cache.py`（内容寻址缓存）、`backends.py`（`SshBackend` / `SimulatedBackend`）、`engine.py`（四拍编排/静态扇出/合成/`run_loop`）、`sockets.py`（LLM 异常归因与总结插座）、`cli.py` + `__main__.py` + 仓库 `scripts/agent_core.py`。

---

## 6. 与既有模块的复用关系

- 复用：`clusters.load_clusters` / `get_node` / `local_potcar_lib`、`remote.ssh_prefix_for_node` / `remote.scp` 前缀与 `_run` 超时执行、`structures._to_vasp5_poscar`（保证 POSCAR VASP5 物种行不错位）、`vasp_inputs._check_stage_consistency`、`vault_note.save_result_note`（candidate 片段）。
- 不调用 `jobs.submit_only` 做 Slurm 提交（它是 Torque 专用且目录规则会撞名）；在 `agent_core/backends.py` 实现支持 **Torque/PBS + Slurm 双族**的幂等提交器，SSH/SCP 前缀仍委托 `remote.py` 单点。
- 不动 `workflows.py` 的 `state.json`，也不用猴子补丁注册 `_STEP_HANDLERS`（避免 024 自定义 handler 重启即丢的旧病）。

---

## 7. 验收标准

1. 离线单元与集成测试覆盖（`tests/test_agent_core_*.py`）：
   - MP U 精确表、非 MP U 拦截/闸门、f 元素 `LMAXMIX=6`、LDAU 向量长度恒等、禁止 `extra_incar` 塞 LDAU 向量；
   - POTCAR 后缀表（`Na_pv`/`Yb_3`/`Bi` 规则）、POTCAR TITEL 序不符拦截；
   - INCAR 骗人但 OUTCAR 真实展宽/U 不符 → OUTCAR 审计报错且进入 `protocol_violation` 闸门、不自动重投；
   - SCF 不收敛 → 自动走 `NELM=240` → 混合阶梯 → 收敛，且两次尝试在独立 attempt 目录、远端 `prev`/历史保留；
   - 弛豫收敛自动派生静态子任务，组能量强制采用静态能量而非弛豫能量；
   - 重复 `(contract_hash, poscar_sha256)` 分支命中内容缓存不重复提交；
   - 提交模拟“SSH 超时但远端已接单” → 下轮认领已有 `job_id` 而不重复提交；
   - 闸门挂起 → `run` 写 `wake_event.json` 退出 → `approve` 后恢复跑通；过期闸门（`contract_hash` 已变）拒绝批准；
   - 并发写同一 ledger 触发 CAS 冲突而不覆盖；
   - `numeric_grounding_check` 放过正确舍入值、抓住编造能量值；
   - Slurm 脚本缺 `--mem` 检查、`hzw` 隔离拦截、Torque 必须带 `-machinefile $PBS_NODEFILE`。
2. `pytest tests -q` 全量通过；`tests/test_registry.py` 保持 **63**；`smoke_local.ps1` PASS；`ruff check` 通过；git 无 `outputs/` / `potcars/` / `clusters.json` 泄漏。

---

## 8. 对抗性独立审查后的加固记录（2026-12-25）

初版通过 40 项测试后，由全新上下文独立审查子代理做对抗性源码审计，提出 12 条问题；我们先用 **14 个 Prove-It 回归测试（`tests/test_agent_core_review_fixes.py`）全部跑出 RED** 证明漏洞真实存在，再逐条修复至全绿。其中第 11 条子项「Torque `GONE`」经权衡保留原设计（Torque 默认无 `sacct` 记账，离队后只能拉 OUTCAR 用 `General timing` 终审；Slurm 则改为 `NOT_FOUND_IN_SCHEDULER` 交人工判断，不盲当完成）。

关键加固点：
1. **事件闸门一次性消费**：修复「批准后再次失败被旧 `approved` 记录自动续批」无限重投漏洞；消费后状态落 `consumed`，`approve` 拒绝二次消费；缺 CONTCAR 的离子耗尽分支只重新回收文件、绝不空自增预算。
2. **提交失败严格分类**：`SUBMIT_TIMEOUT_124`/连接不确定最多认领重试 5 次后进 `submit_failed` 闸门；`sbatch` 确定性拒绝（分区/POTCAR/权限等）**第一次就进 `submit_failed` 闸门**，零重投风暴。
3. **三层并发与原子性防护**：
   - run 级 OS `advance.lock` 推进互斥（并发 `tick` 直接返回 `busy` 不执行；`approve` 用独立短锁不被阻塞）；
   - 账本锁改为 **OS 内核级锁**（`msvcrt.locking` / `fcntl.flock`），进程被强杀内核立即放锁，永不 `unlink` 锁文件（根除陈旧锁 TOCTOU 与 inode 重建竞态），`edit` 保留 CAS 与异常回滚；
   - `_submit_branch` 在 `led.edit()` 内二次重检 `status`/`attempt` 后才分配新 attempt；`draft/` 原子目录交换；远端提交脚本 `mkdir .submit_lock` 原子锁 + `.job_id.tmp.$$` + `squeue` 与 **`sacct` 双通道认领**（已在 WSL 真实 bash 中用桩命令实测首发 `SUBMITTED` → 重跑 `EXISTING` → 丢 `.job_id` 且离队后 `sacct ADOPTED`，全程 `sbatch` 只执行 1 次）。
4. **指纹与可比性**：`extra_incar` 白名单仅纯求解器键；`ldau_l` 生效覆盖与 f 体系 `LMAXMIX` 纳入 `physics_fingerprint`；`spec_hash` 纳入完整 `contract.to_dict()` 并拒绝未知顶层 spec 键。
5. **MP U 与赝势完整性**：`align_mp=True` 氧化物/氟化物强制**该体系所有 MP 8 元素给齐官方 U**（抓 `MnFe2O4` 漏 Fe 与 `Fe2O3` 空 `u_map`），非氧化物（如 `FeSO4`）禁加 MP U，`u_map` 不得含结构外元素；MP 有后缀赝势禁止用裸元素目录名；`potcar` 变体审计默认逐位核对。
6. **f 电子规则**：f 元素非零 U 默认 `LDAUL=3`（不再默认 d=2），非零 U 配 `ldau_l=-1` 报错，含 f 元素体系统一 `LMAXMIX=6`（无 U 也写）。
7. **OUTCAR 解析强化**：只按最后一个 `Iteration` 段判电子收敛；解析 `LDAUL` 并核通道；`LDAUU` 兼容 Fortran 数字续行折行；按物种位置全量比对 U（多给未约定元素的 U 同样报错）；`NSW` 支持负值（`NSW=-1` 合法弛豫、static 报错）；OUTCAR 缺 TITEL/关键标量标 `OUTCAR_FIELDS_INCOMPLETE`（缓存复用拒绝命中）。
8. **路径与数值注入**：`project/run_id/branch_id` 统一严格 ASCII 安全白名单（拒绝 `$`、反引号、`;`、空格、Windows 保留名等）；`_sh_path` 拒绝 `~user`；scp 远端目录白名单字符；INCAR 值拒绝换行/分号/注释符；socket 参数补丁键值同验；异常包硬封顶且恒为合法 JSON；接地校验对紧跟 `eV/meV` 的数字不豁免年份。
9. **收集退避与只重下**：`collect` 失败单次 `tick` 只试一次并按 30s→60s→120s 指数退避，超限升 `collect_failed` 只给 `retry_collect`（写入新的 `collected_r<K>` 目录不覆盖旧文件，**绝不重算 VASP**）；真实集群 `run_loop` 强制最小 5s 轮询间隔；异常兜底写 `wake_event.json(reason="error")`；支持 `abort_branches` 锁外取消在跑作业。

---

## 9. 目录布局 v2 与重复测试治理（2026-12-27）

> 起因（用户反馈）：「同一个任务的重复测试会把目录弄得很乱，重新设计一下任务的目录结构，不管是本地的还是远程的」。

### 9.1 从第一性原理拆清四种「重复」

| 场景 | 在目录里的正确层级 | 绝不应当 |
|---|---|---|
| 同一个科研问题改了参数/重测一次（如改 k 点、换节点、换提交时段） | 同一「任务家」下的一个新**批次** `runs/r00K` | 每个测试新建一个顶层项目或靠 mtime 猜最新 |
| 一次测试内部的 SCF/离子自动重试或人工批准重投 | 分支内的新 **attempt** `work/<branch>/a<N>`（不可变） | 新建一个顶层 run，或覆盖上一次失败的现场 |
| 重复测试里**没变化的分支**（结构+物理契约完全一致） | **内容寻址缓存直接复用** `status="reused"`，卡上写明 `reused_from`，零新计算 | 每次都重新提交远端作业、重复下载一遍 |
| 想清理不再需要的历史测试批次 | `agent_trash/` / 远端 `_trash/` **回收站（`mv` 移入）** | 直接 `rm -rf` 目录（可能删掉在跑作业文件） |

### 9.2 本地与远程完全镜像的目录树

本地（根 = `server/outputs/<project>/`，或环境变量 `MATCALC_OUTPUTS_DIR` 指定根）：

```text
<outputs>/<project>/
├── tasks/<task_id>/                         # 一个科研问题一个稳定「任务家」
│   ├── task.json                            # 任务身份卡：标题、批次记录、next_run_seq
│   ├── CURRENT.json                         # {current_run: "r003", latest_verified_run: "r002"}（原子写，Windows 无需软链权限）
│   └── runs/
│       ├── r001/                            # 第 1 次测试（人类可读序号，可附 run_label）
│       │   ├── ledger.json                  # 事务账本（唯一运行真相）
│       │   ├── summary.json / report.md / comparison.csv / manifest.json / wake_event.json
│       │   └── work/                        # ★ run 根目录只有报告/账本 + 唯一子目录 work/
│       │       └── <branch_id>/
│       │           ├── branch_result.json   # ★ 一张卡写清：采用了哪个 attempt、能量、OUTCAR 路径、是否复用
│       │           ├── a1/                  # attempt 1：input/ + collected/ + evidence_r0.json
│       │           └── a2/                  # attempt 2（仅重试时出现，不覆盖 a1）
│       └── r002/ ...                        # 第 2 次测试……
└── agent_trash/<task_id>/<run_id>__<ts>/    # ★ 清理出去的批次统一在这里（不在 tasks/ 里，可恢复）
```

远程（根 = `<workroot>/matcalc_agent`，可用节点配置 `agent_remote_root` 或 `spec` 节点覆盖）：

```text
<remote_base>/<project>/
├── tasks/<task_id>/
│   ├── latest -> runs/r003                  # ★ Linux 软链（best-effort），登集群直接 cd latest
│   ├── latest_verified -> runs/r002         # 最近全部核验通过批次软链
│   ├── CURRENT.json                         # 文本指针（ln 不可用时照样可读）
│   └── runs/<run_id>/work/<branch>/a<N>/    # ★ 与本地相对路径**逐字一致**（无路径翻译心智负担）
└── _trash/<task_id>/<run_id>.<ts>/          # 远端清理同样用 mv 移入 _trash，绝不 rm -rf
```

- `run_id` 规则：显式给 `run_id`（如 `v1_baseline`）则用它，且先验 `spec_hash` 通过才允许幂等命中（失败绝不污染 `CURRENT.json`）；不给了则**在任务锁内顺序分配 `r001, r002, ...`**（永远不会同名冲突或互相覆盖）。
- `task_id` 规则：显式给 `task_id` 优先；未给时若所有分支同属一个非 `default` 的 `group` 则用该 `group`，否则用 `project`。
- 旧 v1 目录（`agent_runs/<run_id>/`）原样保留原位可读、可进 `list_runs` / `plan_cleanup`（标 `layout: "v1"`），不强制搬迁。

### 9.3 查看与清理命令（安全默认）

```powershell
# 只读清单：任务家概况 / 某任务全部测试批次（含 label、状态、各组数值、大小、是否 current/latest_verified）
python scripts/agent_core.py tasks --project <P>
python scripts/agent_core.py runs --project <P> --task <T>

# 只读清理计划（不加 --apply 绝不改动任何文件）：列出候选与每个被保护批次的原因
python scripts/agent_core.py cleanup --project <P> --task <T> --keep-last 3 --min-age-hours 12

# 执行清理：本地+远端都移入回收站（远端动之前先查调度器确认无活跃作业）
python scripts/agent_core.py cleanup --project <P> --task <T> --keep-last 3 --apply
python scripts/agent_core.py cleanup --project <P> --task <T> --keep-last 3 --remote --apply

# 或只瘦身（删 WAVECAR/CHGCAR 重文件，保留全部 OUTCAR/输入/报告/账本）
python scripts/agent_core.py cleanup --project <P> --task <T> --mode vacuum --remote --apply
```

**不可清理保护线（计划与执行时双重校验）**：`current_run`、`latest_verified_run`、`pinned`、`keep_last` 内批次、创建未满 `min_age_hours` 的批次、账本含任何未终结分支（`planned/inputs_ready/submitting/submitted/running/ready_collect/waiting_human/audited`）的批次，一律留在 `kept` 并给出具体原因；远端只要 `poll_jobs` 查到仍有活跃作业，**本地账本也一并保留**以免失联孤儿作业。

---

## 10. 真实科研与集群就绪增强（Part A，2026-12-27）

面向 024 类真实多缺陷体系与 Windows OpenSSH → HPC 实机链路，补齐四项关键缺口：

1. **分子参考态与跨分支物种并集校验**：`validate_spec_dict` 对整个 run 的所有分支物种并集检查 `u_map`/`ldau_l`（仍捕获全 run 孤儿 U 拼写错，但允许 `O2`/`N2`/纯金属或未掺杂母体分支共存）；`is_reference: true` 分支支持 `reference_mode: "molecule"`（或显式 `ref_kpoints_grid`/`ref_ismear`/`ref_sigma`），通过 `ProtocolContract.for_branch()` 派生分支生效契约（默认 Γ 单点 `1×1×1`、`ISMEAR=0`、`SIGMA=0.01`、关闭 `+U`，同时仍锁定 `ENCUT`/`IVDW`/`POTCAR`/`scheme`/`ISPIN`），输入生成、OUTCAR 审计与内容缓存均按分支物理指纹隔离；非参考态体相分支严格禁止私自覆盖。
2. **多组共享母体与参考态（`equations`）**：顶层可选 `equations: {"Ef_siteA": {"site_A": 1.0, "parent": -1.0, "O2": 0.5}, ...}`，母体与参考态只计算一次、自动引用其 `want_static` 静态子分支，并按相同参考化学计量族内计算 `min_peer_gap_eV` 与 `<0.1 eV` 置信度降级。
3. **Windows OpenSSH base64 稳健通道 + `use_vasp6` 透传**：`SshBackend._run_remote` 对常规 bash 脚本自动 LF 归一化并以 `printf '%s' '<b64>' | base64 -d | bash -s` 经命令参数直传，保留 `ssh -n` 根除 Windows 管道 0 字节问题；顶层 `use_vasp6`（及节点 `default_use_vasp6`）透传至 `render_job_script` 与 `spec_hash`。
4. **只读集群体检 `doctor`**：`SshBackend.doctor(node, use_vasp6=...)` / `scripts/agent_core.py doctor --node <node>` 单次只读 SSH 核查通道、远端时钟偏差、隔离名单、`VASP`/`mpirun` 可执行性、赝势库、Slurm `squeue`/`sacct`/`sinfo` 或 Torque `qstat`/可用内存，不建目录不交作业；加载 `vasp_setup`（如 Intel oneAPI `setvars.sh`）前后以 `set +u`/`set -u` 包裹防止未定义变量中断。
5. **实机闭环验证（`hzw` Torque / VASP 5.4.4，2026-12-27）**：Torque 作业脚本补齐 `LD_LIBRARY_PATH` 与 `extra_env`（如 `I_MPI_FABRICS=shm`），策略层支持显式 `vasp_quarantined: false` 解除已修复节点隔离。`hzw` 8 原子 NaCl 静态实跑（job `4476.hzw`，8 核，`remote_cat` 拼 `Na_pv/Cl`）12.3 s 端到端闭环通过（OUTCAR 反解零错误，`energy(sigma->0)=-28.7289984 eV`，远端镜像 `tasks/.../runs/r001` 与 `latest`/`latest_verified` 软链到位），同 spec 复跑 `r002` 0.67 s 命中内容寻址缓存复用。

---

## 11. 计算阶段扩展与插座接线（Part B & C，2026-12-27）

1. **B1 · DOS 阶段与自动派生（`stage="dos"` / `want_dos=True`）**：
   - 支持独立 `stage="dos"` 分支，以及在 `relax`/`static` 分支设 `want_dos: true` 后自动派生 `<id>__dos` 子分支（`NSW=0, IBRION=-1, LORBIT=11, NEDOS` 默认 2000，支持独立密网格 `dos_kpoints_grid` 并进分支物理指纹，绝不污染组反应能量）；
   - `collect_outputs` 对 `dos` 阶段同步回收 `vasprun.xml` 与 `DOSCAR`；核验通过后调用 `extract_dos_summary` 提取带隙/VBM/CBM/费米能并在 `collected/` 内生成自包含 `tdos.png` + `tdos.txt`，汇总入 `summary["dos_results"]` 与 `report.md`。
2. **B2 · AIMD 阶段与真步数续算（`stage="aimd"`）**：
   - 支持 NVT（Nosé-Hoover `SMASS=0, ISIF=2`）与 NPT（Langevin `MDALGO=3, ISIF=3`）、升温/淬火（`aimd_temp` / `aimd_temp_end`）、含 H 体系 `POTIM > 0.5 fs` 警告；
   - `collect_outputs` 同步回收 `XDATCAR` 与 `OSZICAR`；`audit_outcar` 按 `OSZICAR`/`XDATCAR` 真实步数与目标步数 `aimd_steps` 审计（**绝不信任外部标记文件**，即使 OUTCAR 有正常结束行，步数不足仍判 `AIMD_STEPS_INCOMPLETE`，零步崩溃直接 `AIMD_ZERO_STEPS` 升闸门）；恒温段平均温度偏离 `> aimd_temp_tol_pct` 报 `AIMD_TEMP_DRIFT` 警告；
   - 未跑满且有 `CONTCAR` 时按 `max_aimd_resumes` 有界触发 `RESUME_AIMD`（自动扣除前段已完成步数计算剩余 `NSW`，全部分段 `XDATCAR` 路径保留在 `aimd_xdatcar_segments` 中供 MSD/扩散系数分析）。
3. **Part C · 插座接线、清理保护与多任务消歧**：
   - `run_loop` 在 `human_gate`/`done_with_failures`/`error` 退出时自动在 `wake_event.json` 附带 `anomaly_packets`（每分支 ≤ 2500 字有界合法 JSON），并新增只读 CLI `anomaly-packet` 与 `check-grounding`（覆盖组能量、方程值、DOS 带隙、AIMD 步数/温度的确定性数值接地门禁）；
   - `housekeep.plan_cleanup` 增加 `reused_from` / `outcar_path` 传递引用扫描：任何被保留批次缓存复用的历史来源批次均自动升级为受保护 `kept`，防止清理破坏缓存复用链；
   - `Engine` 全部读/写入口与 CLI 各命令支持可选 `task_id` / `--task` 参数（`run --spec` 自动透传 `st["task_id"]`），确保同项目多任务各自顺序分配 `r001` 时无歧义定位。
4. **实机闭环验证（`hzw` Torque / VASP 5.4.4，2026-12-27）**：
   - **NaCl DOS**：8 原子 NaCl `stage="dos"`（8 核）21.7 s 一次闭环通过，回收真实 `vasprun.xml` + `DOSCAR`，实测直接带隙 **5.1068 eV**（VBM `-0.7316 eV`，CBM `4.3752 eV`，E_F `-0.72447 eV`），自动生成 `tdos.png` 与 `tdos.txt`；`check-grounding --task nacl_dos_smoke --run r001` 通过真实数字并拦截编造带隙；`cleanup --keep-last 1` 自动保护被 `r002` 缓存复用的 `r001`。
   - **NaCl NVT AIMD 与速度连续续算**：8 原子 NaCl 300 K NVT（10 步，8 核）14.4 s 一次闭环通过（`mean_temp_K=297.1 ± 2.66 K`，10 帧 `XDATCAR`）；再以 10 步产物经 `existing_outcar` 触发真实 `RESUME_AIMD` 续算至 20 步（14.0 s，`NSW=10`），`CONTCAR` 53 行（含原子速度与 Nosé-Hoover 热浴块）原样保留，跨作业边界温度 `292→291 K`、守恒哈密顿量 `E=-26.31823→-26.31817 eV` 无热冲击衔接，`xdatcar_segments` 完整记录 2 段轨迹；同时对 `stage="aimd"` 禁用单点 OUTCAR 能量缓存以防跨步数/跨温度误复用。

---

## 12. 能力扩展：MLIP 预优化/粗筛与科研配方编译器（Phase 1，2026-12-27）

1. **隔离 conda 子进程 MLIP 预优化与 Top-K 粗筛（`mlip.py`）**：
   - 自动发现本机隔离 conda 环境（`mattersim` 默认、`mace` 可切换、内置 `emt` 离线测试），单次子进程批量加载模型完成全部候选结构弛豫，主 `.venv` 零 `torch` 依赖；
   - 无损保留 POSCAR 的 `Selective dynamics` 约束（`F F F → FixAtoms`，部分自由度 `→ FixScaled`），按能量排序 + `StructureMatcher` 结构等价去重 + Top-K / 能量窗口筛选；
   - 支持两种接入形态：独立 CLI `mlip-info` / `mlip-preopt` 与配方编译期粗筛，以及在 VASP `spec.json`（顶层或单分支）设 `mlip_preopt` 实现首次提交前自动预弛豫（异常自动优雅回退原 POSCAR；MLIP 能量标为 `mlip_preopt_not_dft` 绝不混入 DFT 组/方程结算）；同时修复 `_canonical_poscar_and_meta` 保留 slab 的 `Selective dynamics` 标志。
   - **本机实测**：`mlip-info` 自动识别本机 `mattersim 1.2.1` 与 `mace 0.3.15`；扰动 NaCl 8 原子晶胞经真实 `MatterSimCalculator` 0.56 s 完成 20 步 FIRE 弛豫（`fmax 0.212 → 0.023 eV/Å`，`dE = -0.033 eV`）。
2. **科研配方编译器（`recipes.py` + CLI `recipe`）**：
   - 一键编译并经 `validate_spec_dict` 核验 6 类高频配方：`defect_formation`（对称去重不等价位点 + 分子参考态 + `equations` + 可选 MLIP Top-K）、`adsorption_sites`（top/bridge/hollow 位点 + 保留 slab `Selective dynamics` + 分子参考 + 可选 MLIP 预筛）、`dos_band`、`aimd_arrhenius`（含 H 自动选 `POTIM=0.5 fs`）、`convergence_test`（每点独立物理指纹规格包）与 `neb_barrier`。

---

## 13. 表征阶段扩展：Bader 电荷转移与 CI-NEB 迁移势垒（Phase 2，2026-12-27）

1. **Bader 电荷分析（`stage="bader"` / `want_bader=True`）**：
   - 支持独立 `stage="bader"` 及在 `relax`/`static` 分支设 `want_bader: true` 自动派生 `<root>__bader`（可与 `want_dos: true` 共存，二者均不污染组能量结算）；
   - `INCAR` 强制校验 `NSW=0, LAECHG=.TRUE., LCHARG=.TRUE.`；作业脚本自动附带集群侧 `chgsum.pl` + `bader` 后处理段（就地生成 `ACF.dat`，避免下载 1.5 GB 原始电荷密度网格），回收阶段只拉小文件 `ACF.dat`/`POTCAR`/`OUTCAR`；
   - `extract_bader_summary` 按 POSCAR 元素块展开 `ZVAL` 计算逐原子与逐物种净电荷 $\Delta q = Z_{\text{VAL}} - n_{\text{Bader}}$ 与守恒校验 $\Sigma\Delta q$，落盘 `bader_charges.csv` / `bader_summary.json`，汇总入 `summary["bader_results"]`、`report.md` 与 `check-grounding`。
2. **CI-NEB 迁移势垒（`stage="neb"` + `neb_barrier` 配方）**：
   - 编译与校验期调用 `_endpoint_check` 拦截原子数/物种序错位（`NEB_ENDPOINT_MISMATCH`），并强制校验 `ppn % neb_images == 0`（`NEB_PPN_NOT_DIVISIBLE`）；
   - 生成/上传 `00..0{N+1}/POSCAR`（最小镜像线性插值或 IDPP，保留 `Selective dynamics`），`INCAR` 写入 `IBRION=3, IMAGES, SPRING, ICHAIN=0, ISYM=0` 与可选 `LCLIMB=.TRUE.`；
   - `collect_outputs` 回收 `01..0N/{OUTCAR,CONTCAR,OSZICAR}`；`audit_neb_outputs` 逐 image 审计协议/SCF/最大受力，未达 `|EDIFFG|` 时按 `max_ionic_resumes` 有界触发 `RESUME_NEB`（用各 image `CONTCAR` 续算）；自动关联端点分支能量计算正向/逆向势垒与反应能，绘制 `neb_profile.png` + `neb_profile.txt` 并纳入 `check-grounding`。

---

## 14. 宿主集成与只读任务看板（Phase 3，2026-12-27）

1. **自包含离线只读 HTML 看板（`dashboard.py` + CLI `dashboard`）**：
   - 严格只读扫描 `outputs/<project>/tasks/<task>/runs/<run>/`（兼容 v1 `agent_runs/`），零外部 CDN、零网络依赖；
   - 一页汇总项目/任务家/运行批次、待审批闸门（附可直接复制执行的 `approve` 命令）、组/方程能量与置信度、DOS/AIMD/Bader/NEB 表、内联 base64 `tdos.png`/`neb_profile.png` 与异常证据包折叠面板，支持前端即时筛选。
2. **`dsh-plugin` 与 `dsh_bridge.py` 只读接通 AgentCore**：
   - `dsh_bridge.py` 新增只读 `agent_core_list` / `agent_core_gates` 并在 `list_tasks` 附加 `agent_core_tasks` / `agent_core_open_gates`；
   - `dsh-plugin/index.js` 严格守住「普通聊天零注入」红线，仅在显式任务/闸门状态查询或已聚焦会话控制词时按需注入只读 AgentCore 进度与待审批闸门命令提示，绝不自动推进或审批，且 MCP 工具契约仍严格锁定 63。

---

## 15. 分支依赖 DAG 与 AIMD 离子输运后处理（Phase 4，2026-12-28）

1. **通用分支依赖图（`depends_on` / `poscar_from` / `neb_final_from`）**：
   - `validate_spec_dict` 支持声明式分支依赖，自动合并 `poscar_from` / `neb_final_from` / `neb_init_branch` / `neb_final_branch` 至 `depends_on`，执行存在性检查（`DAG_UNKNOWN_DEPENDENCY`）与拓扑环检测（`DAG_CYCLE_DETECTED`）；按拓扑序为未重复贴 POSCAR 的下游分支推导原型结构用于编译期物理契约核验；
   - 运行期 `_eval_branch_deps` 在 `plan` / `_tick_locked` 统一判定上游就绪态：未就绪返回 `WAIT_DEPENDENCY`，上游终结失败立即级联 `ABORT_FAILED_DEP`（不空耗算力）；上游核验后 `_prepare_draft` 自动拉取其 `last_contcar_path`（AIMD 设 `inherit_velocities: true` 时无损保留速度与热浴块），支持 `端点弛豫 → 统一静态 → CI-NEB` 及 `熔融 → 淬火 → 平衡 → 多温生产 NVT` 完整串联。
2. **多段 AIMD 输运后处理闭环（`diffusion.py` + CLI `analyze-diffusion`）**：
   - 纯 NumPy 实现（不依赖 pymatgen 已移除的 `DiffusionAnalyzer`），顺序拼接 `RESUME_AIMD` 多段 `XDATCAR`（兼容 NVT 单头与 NPT 逐帧晶格头），在分数坐标差分上执行最小镜像解卷绕计算 MSD、线性区拟合扩散系数 $D$、Nernst-Einstein 电导率 $\sigma$（`mS/cm` 与 `S/m`）及骨架熔化/短轨迹/低 $R^2$ 审计警告；
   - 分支设 `aimd_diffusion_species` 后自动落盘 `msd_<sp>.csv` / `msd_<sp>.png` / `diffusion_<sp>.json`；`synthesize` 跨恒温核验分支自动聚合多温 Arrhenius 拟合（$E_a$、$D_0$、$R^2$、300 K 外推 $D$ 与 $\sigma$），产出 `arrhenius_<sp>.png` / `.json`，并完整接入 `report.md`、`dashboard.py` 与 `check-grounding`；
   - `aimd_arrhenius` 配方同步扩展 `mobile_species` 自动识别与 `--melt-temp` 熔融-淬火-平衡前序 DAG 编排。

---

## 16. 分支级异构多集群路由与全集群巡检（Phase 5，2026-12-28）

1. **分支级节点、核数与 VASP 版本路由**：
   - 支持在单个 `spec.json` 内按分支覆盖 `node` / `ppn` / `use_vasp6`（自动由派生 `__static` / `__dos` / `__bader` 子分支继承），允许同一次任务跨 Slurm（`remote_cat`）与 Torque/PBS（`local_upload`）异构混跑；
   - `plan` / `_tick_locked` / `_prepare_draft` / `_submit_branch` / `_collect_and_audit` / `approve` / `abort_branches` 及 `housekeep.apply_cleanup` 均按分支实际执跑节点隔离路由与撤单/清理；支持 `budgets.max_parallel_per_node`（整型或按节点字典）隔离单集群并发配额，隔离节点闸门仅挂起路由到该节点的分支而不阻塞其它健康集群。
2. **全集群只读巡检（`SshBackend.doctor_all` / CLI `doctor --all`）**：
   - 一键遍历 `clusters.json` 全部节点，汇总 `healthy_nodes` / `quarantined_ok_nodes` / `failed_nodes` 与 `recommended_node`（优先非隔离健康默认节点），全程零目录创建、零作业提交、零凭据泄漏。

---

## 17. 自动收敛性判定与可复现论文归档包（Phase 6，2026-12-28）

1. **自动收敛性测试执行与 `<tol meV/atom` 尾部全收敛判定（`convergence.py` + CLI `run-convergence`）**：
   - 消费 `recipe --kind convergence_test` 产出的独立契约规格包，幂等推进全部 ENCUT / KPOINTS 扫描点；
   - 以最高截断能或最密 k 网格为基准，采用「尾部单调全收敛」规则（推荐点 $i$ 须满足对全部 $j \ge i$ 均有 $|\Delta E_j| \le \text{tol}$），避免偶然过零误判，产出 `convergence_summary.json`、`convergence_report.md`、`convergence_curve.png` 与可直接写回正式计算 `contract` 的 `recommended_contract_patch`。
2. **只读可复现归档包与数值接地双语 Methods（`bundle.py` + CLI `export-bundle`）**：
   - 对任意已完成 `run` 纯只读打包 `repro_bundle/`：`protocol_table.md` / `protocol_contract.json`（含反解 POTCAR TITEL 指纹）、`inputs_snapshot/<branch>/`（最终采纳 attempt 的 `INCAR`/`KPOINTS`/`POSCAR`/`CONTCAR`，**严格排除 `POTCAR`/`WAVECAR`/`CHGCAR` 以守住赝势版权与体积红线**）、`results/`（`summary.json`/`comparison.csv`/`report.md`/全部 PNG&TXT 图表）与 `bundle_manifest.json`（全文件 SHA256 清单）；
   - 确定性生成中英双语论文计算方法与结果摘要 `methods_zh.md` / `methods_en.md`，强制经 `check_numeric_grounding` 核验零未接地幻觉数字（`grounding_check.ok == true`）。
3. **Materials Project 官方 POTCAR（GGA / r2SCAN 双表）与 KPOINTS / KSPACING 完整对齐**：
   - `contract.py` 补齐 `MP_R2SCAN_POTCAR_MAP`（PBE PAW v54 差异项如 `W -> W_sv`），`potcar_for` / `validate` 按 `scheme` 自动路由；
   - `align_mp=True`（或 `kpoints_mode="mp"`）且未显式指定 `kpoints_grid` 时：`GGA` 自动按 pymatgen/MP `Kpoints.automatic_density_by_vol` 分阶段生成网格（relax `64` / static & bader `100` / dos `200` Å⁻³，六方/三方自动 `Gamma`）；`r2SCAN` 自动在 `INCAR` 写入 `METAGGA = R2SCAN`、`LASPH = .TRUE.`、`KSPACING = 0.22`、`KGAMMA = .TRUE.` 且不生成冲突 `KPOINTS` 文件（由 `audit_input_set` 硬拦截共存在场），分子参考态则自动切回 `1×1×1` Gamma `KPOINTS`。
