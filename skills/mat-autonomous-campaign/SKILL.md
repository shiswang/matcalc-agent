---
name: mat-autonomous-campaign
description: Run autonomous multi-branch VASP relax/static campaigns with contract verification, OUTCAR protocol auditing, bounded SCF/ionic self-repair, automatic uniform-static fan-out and gate wake-up. Use for defect formation energies, site ranking or multi-structure comparisons that must run for hours to days without LLM polling and pause cleanly for human decisions.
metadata:
  category: [materials]
  tools: [build_structure, make_supercell, edit_structure, fetch_mp_structure, suggest_u, export_result_note]
  scripts: [../../scripts/agent_core.py]
---

# 自主批量计算闭环（mat-autonomous-campaign / AgentCore）

## Goal

把一个多分支 VASP 科研计算问题（如「比较一组缺陷位点的形成能」「比较两个掺杂系列中谁的某缺陷更稳」「多构型弛豫后统一静态比能量」）交给 **AgentCore 确定性执行内核**自主跑完：

- **热循环零 LLM token**：建模输入落盘 → 预检 → 幂等提交（Torque/Slurm 双族）→ 批量队列轮询 → 原子回收 OUTCAR → OUTCAR 协议反解审计 → 有界修复（SCF 阶梯 / CONTCAR 离子续算）→ 自动派生统一静态 → 分组结算与置信度分级，全部由 `server/matcalc/agent_core/` 纯 Python 完成。
- **闸门唤醒**：只在必须人拍板的边界（建议 U 未确认、节点隔离、提交确认、协议违规、重试预算耗尽）停下来退出进程；在 DSH 里以后台 Job 运行，Job 结束事件天然唤醒宿主会话，再由宿主用 `ask_user_question` 一次问清、调用 `approve` 后重新拉起。
- **物理可比性结构保证**：改物理参数（POTCAR 变体、U、ENCUT、k 点、展宽、泛函）会产生新的 `physics_fingerprint`（契约哈希），旧审批立即失效、不同指纹能量禁止混算；`NELM/AMIX/BMIX` 纯迭代参数不进物理指纹，因此 SCF 阶梯修复后的收敛结果仍合法可比。

设计细节与「为什么不用市面多智能体聊天框架」见仓库 `docs/agent_core_design.md`。

## 何时使用 / 不适用

- **适用**：
  - 多缺陷位点 / 多构型的「弛豫 → 统一静态 → 形成能/能量比较」跨天批量任务；
  - 容易出现 SCF 振荡（奇数电子空位等）、需要按已验证阶梯自动重试且保留每次失败现场的批次；
  - 已经有本地一批 OUTCAR，想按统一 MP U / POTCAR / NSW 口径做**只读离线协议复审**（用 `existing_outcar` 分支，零集群消耗）。
- **不适用**：
  - 单步原子操作或一次性查询（直接用 63 个 MCP 工具更快）；
  - E_hull 相图直接计算（走 [mat-ehull-stability](../mat-ehull-stability/SKILL.md)）；
  - 需要 Agent 在循环里凭感觉改泛函、U、赝势或 k 点的探索——**本引擎热循环禁止修改任何物理参数**。

## 前置条件

- 仓库根目录的 `.venv` 可用（pymatgen / ASE / mcp 已装）。
- 真实提交集群需要根目录 `clusters.json`（机器字段真源）；仅做 `validate-spec` / `status` / `plan` / `existing_outcar` 审计不需要集群连通，也绝不发 SSH。
- 所有分支必须有真实结构（`poscar_text` 或 `poscar_path`），占位 POSCAR 会被 `PLACEHOLDER_POSCAR` 硬拦截。

## 步骤

### 1. 编制 `spec.json`（落在 `server/outputs/<project>/` 内）

先用确定性 MCP 工具准备结构（如 `mcp__matcalc__build_structure` / `edit_structure` / `fetch_mp_structure`），再把 canonical POSCAR 写入 `branches[i].poscar_path` 或直接写 `poscar_text`。

字段约定：
- `project`（必填，项目名，产物只落 `server/outputs/<project>/` 下）、`node`（集群别名，如 `"bkzhang"`、`"master"`）、`ppn`（默认 16）、`mem_gb`（Slurm 内存，默认 `max(16, ppn)`）、`auto_submit`（默认 `false`）、`use_vasp6`（可选，切到节点的 `vasp6_exe`/`vasp6_setup`）。
- **目录聚族（重要）**：`task_id` 表示**同一个科研问题**（如 `"024_Ovac"`），同一个问题反复测一定要固定同一个 `task_id`；`label` 给这次测试起个人类可读小名（如 `"baseline"`、`"fix_ldau"`）；`run_id` 可省略——省略时任务家自动顺序分配 `r001/r002/...`（也可显式给 `v_base` 这类名字；若 `run_id` 已存在且 spec 变了会拒绝覆盖，让你换或省略 `run_id` 自动开新批次）。
- `contract`（对接 MP 示例）：
  ```json
  {
    "name": "mp_gga_u", "scheme": "GGA", "align_mp": true,
    "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
    "u_map": {"Mn": 3.9}, "u_source": "mp_official",
    "kpoints_grid": [5, 5, 1], "ispin": 2, "magmom": {"Mn": 4.5}
  }
  ```
  - `potcar` 不填时自动按 MP 目录名表展开（`Na_pv`/`Mn_pv`/`Fe_pv`/`Co`/`O` 等）；MP 官方 U 表仅限 8 元素（Co 3.32 / Cr 3.70 / Fe 5.30 / Mn 3.90 / Mo 4.38 / Ni 6.20 / V 3.25 / W 6.20）且仅氧化物/氟化物。
  - 自有体系若参考 `suggest_u` 填 U，标 `"u_source": "advisory"` ——引擎会在提交前强制挂 `non_mp_u` 闸门请用户拍板；用户已拍板过的值标 `"user_confirmed"` 不再重复问。
  - 含 f 电子体系加 U 须配 `"ldau_l": {"Ce": 3}`，`LMAXMIX=6` 自动展开。
- `branches`（每个分支）：
  - `id`（唯一，只用安全字符）、`stage`（`"relax"` / `"static"` / `"dos"` / `"aimd"` / `"bader"` / `"neb"`）、`want_static`（relax 默认 `true`：收敛后自动派生 `NSW=0, IBRION=-1, ISIF=2, ICHARG=2, ISTART=0` 的静态子分支，结算**只用静态能量**）。
  - **分支级多集群路由**：可选在单分支设 `node` / `ppn` / `use_vasp6` 覆盖顶层默认值（派生 `__static`/`__dos`/`__bader` 自动继承）；支持顶层 `budgets.max_parallel_per_node` 控制各集群独立并发配额。
  - **分支依赖 DAG**：可选 `depends_on`、`poscar_from`、`neb_final_from`、`inherit_velocities`（支持端点弛豫→CI-NEB、熔融→淬火→平衡→多温 AIMD，内置环检测与上游失败级联终止）。
  - **DOS / Bader 选项**：独立 `stage: "dos"` / `"bader"` 或在 `relax`/`static` 分支加 `"want_dos": true` / `"want_bader": true`（可共存），自动派生子分支并提取带隙、`tdos.png` 或 Bader 净电荷表（均不污染组能量）。
  - **CI-NEB 选项**：`stage: "neb"` 配 `neb_images`、`neb_final_poscar`（或 `neb_final_from`）、可选 `neb_init_branch`/`neb_final_branch`，自动检查端点一致性与 `ppn % neb_images == 0`、受力未收敛有界 `RESUME_NEB` 并出 `neb_profile.png`。
  - **AIMD 与离子输运选项**：`stage: "aimd"` 配 `aimd_steps`、`aimd_temp`（可选 `aimd_temp_end`、`aimd_potim`、`aimd_ensemble: "nvt"|"npt"`、`aimd_diffusion_species`、`aimd_dim`、`aimd_fit_window`），按 `OSZICAR`/`XDATCAR` 真实步数审计、速度连续 `RESUME_AIMD` 续算，自动拼接多段 `XDATCAR` 拟合 MSD/扩散系数 $D$/Nernst-Einstein 电导率 $\sigma$ 与多温 Arrhenius 激活能 $E_a$。
  - `group`：比较组名。**不同化学计量体系的参考项只有在同一反应方程里才放同一 `group` 和 `coeff`**。
  - `coeff`：组结算值 $E_{\text{group}} = \sum_i \nu_i E_i$ 的化学计量系数。例如 O 空位形成能 $E_f = E_{\text{缺陷}} - E_{\text{母体}} + \frac{1}{2}E_{\text{O}_2}$：缺陷分支 `coeff: 1.0`、母体 `coeff: -1.0`、O₂ 参考 `coeff: 0.5` 且 `"is_reference": true, "reference_mode": "molecule"`（分子参考自动用 Γ `1×1×1`、`ISMEAR=0`、`SIGMA=0.01`、关闭 `+U`，同时锁定 `ENCUT`/`IVDW`/`POTCAR`）。
  - `equations`（可选顶层字段，推荐用于多位点共享同一母体与 O₂/N₂ 参考态）：`{"Ef_A": {"site_A": 1.0, "parent": -1.0, "O2": 0.5}, "Ef_B": {"site_B": 1.0, "parent": -1.0, "O2": 0.5}}`；母体和参考态只跑一次，自动只取静态子分支能量，并在同化学计量族内做 `<0.1 eV` 置信度检查。
  - `group_modes`（可选顶层字段）：`{"<group>": "mean"}` 可把某组改为取平均。
  - `existing_outcar`（可选分支字段）：给本地已有 OUTCAR 路径，跳过提交直接做 OUTCAR 协议审计并参与本组结算。

### 2. 离线校验与集群只读体检（必做，零副作用）

```powershell
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe scripts\agent_core.py validate-spec --spec server\outputs\<project>\spec_<run_id>.json
# 真实提交前建议先做一次只读集群体检（单节点或 --all 全集群巡检，不建目录、不交作业）
.\.venv\Scripts\python.exe scripts\agent_core.py doctor --node bkzhang
.\.venv\Scripts\python.exe scripts\agent_core.py doctor --all
```

退出判据：退出码 `0` 且 stdout 单行 JSON 的 `"ok": true`（`contract_hash` 非空）。
退出码 `2` → 读取 `errors` 中的 `code`/`message` 修正 spec，**禁止跳过校验直接 `run`**。

### 3. 后台启动「闸门唤醒」循环（DSH）

用 `pwsh` 工具以 **`run_in_background: true`** 启动（不要用同步阻塞前台等几小时）：

```powershell
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe scripts\agent_core.py run --spec server\outputs\<project>\spec_<run_id>.json --poll-interval 60
```

- 启动后告诉用户「已交给确定性内核后台自动跑，热循环不占模型 token；跑完或遇到需您确认的闸门会自动回来汇报」。
- 后台运行期间**不要**用定时 `sleep` 或反复手动 `status` 刷轮次——进程自己按 `poll-interval` 批量查队列，结束时 DSH 会自动投递 Job 完成通知。

### 4. 收到后台 Job 完成通知后：读 `reason` 分派

读取后台 stdout 最后一行 JSON（或 `outputs/<project>/tasks/<task_id>/runs/<run_id>/wake_event.json`，兼容旧 `agent_runs/<run_id>/`）：

- **`reason == "done"`**：
  - 打开同目录 `report.md` / `summary.json`，向用户汇报各组 `value_eV`、**`ranking_confidence` 与 `reasons`**（例如 `<0.1 eV` 间距或 `>1 μB` 磁矩偏移提示必须原样转达，不得只报最漂亮的数字）。
  - 如用户确认结论值得沉淀：可调用 `mcp__matcalc__export_result_note` 写 `candidate` 片段（非仿真 `run` 收尾也已在 `outputs/<project>/reports/` 生成候选 `note_*.md`；**绝不直接写 Vault**）。
- **`reason == "human_gate"`**：
  - `gates` 数组给出全部待决策项：`gate_id` / `kind` / `branch_id` / `question` / `options`。
  - 用 `ask_user_question` **把多个闸门合并成一次提问**（选项 label 取 `gate.options[i].label`，把对应 `choice` 记下来），不要为每个分支单独骚扰用户一次。
  - 注意区分 `choice` 含义：`retry_collect` 表示**只重新下载远端产物、不重算**；`retry_submit` / `retry_once_more` 才会重投计算；`abort` 停止该分支。`submit_failed`（sbatch 拒绝等）与 `collect_failed`（下载失败）**绝不提供自动重试**。
  - 用户回答后逐条执行批准（`--choice` 只能传该闸门 `options` 里出现过的 `choice`）：
    ```powershell
    .\.venv\Scripts\python.exe scripts\agent_core.py approve --project <P> --run <R> --gate <gate_id> --choice approve
    ```
  - 全部处理完后**重新执行第 3 步后台 `run` 命令**继续自主推进（已完成/已缓存分支不会重算）。
- **`reason == "done_with_failures"`**：汇报 `failed_branches` 及对应 `failed_terminal` 原因；用户若要另做修正批次，请换新 `run_id`。
- **`reason` 为 `"budget_walltime"` / `"stalled"` / `"busy"` / `"error"`**：进程已安全退出并写 `wake_event.json`（含错误摘要或占用说明），把 `summary_groups` 与原因读给用户，由用户决定是否重启。`busy` 说明已有另一个进程在跑同一 run（推进级 `advance.lock` 生效）。
- 若用户要求中途停掉某分支或整个 run，用：
  `.\.venv\Scripts\python.exe scripts\agent_core.py abort --project <P> --run <R> --branch <B>`（省略 `--branch` 终止全部未完成分支；会自动对在跑 `job_id` 下发 `scancel`/`qdel`）。

### 5. 手动单步排障、配方编译、MLIP 粗筛与只读看板（可选；同项目多任务均含 `r001` 时可加 `--task <T>` 消歧）

```powershell
.\.venv\Scripts\python.exe scripts\agent_core.py mlip-info --engine mattersim                          # 只读检查本机 MLIP 隔离环境（mattersim/mace）
.\.venv\Scripts\python.exe scripts\agent_core.py mlip-preopt --in-dir <dir> --out-dir <out> --top-k 5  # 批量预弛豫与 Top-K 去重粗筛
.\.venv\Scripts\python.exe scripts\agent_core.py recipe --kind defect_formation --project <P> --poscar <POSCAR> --out <spec.json>  # 一键编译过审 spec（支持 defect_formation/adsorption_sites/dos_band/aimd_arrhenius/convergence_test/neb_barrier）
.\.venv\Scripts\python.exe scripts\agent_core.py dashboard --project <P>                               # 生成离线只读 HTML 看板（含待审批闸门与内联图表）
.\.venv\Scripts\python.exe scripts\agent_core.py analyze-diffusion --xdatcar <seg1> --xdatcar <seg2> --species Li --temp 800 --potim 1.0  # 独立多段 XDATCAR MSD/D/σ 后处理
.\.venv\Scripts\python.exe scripts\agent_core.py run-convergence --bundle <conv_bundle.json> --tol-mev-per-atom 1.0  # 自动执行收敛测试包并输出推荐 ENCUT/k 网格与曲线
.\.venv\Scripts\python.exe scripts\agent_core.py export-bundle --project <P> [--task <T>] --run <R>    # 只读导出可复现归档包与数值接地双语 Methods（排除原始 POTCAR）
.\.venv\Scripts\python.exe scripts\agent_core.py status --project <P> [--task <T>] --run <R>           # 纯本地只读
.\.venv\Scripts\python.exe scripts\agent_core.py plan --project <P> [--task <T>] --run <R>             # 纯本地只读预览下一动作
.\.venv\Scripts\python.exe scripts\agent_core.py anomaly-packet --project <P> [--task <T>] --run <R>   # 只读导出有界异常包（wake_event.json 也会自动附带）
.\.venv\Scripts\python.exe scripts\agent_core.py check-grounding --project <P> [--task <T>] --run <R> --text "<待汇报文案>"  # 数值接地校验
.\.venv\Scripts\python.exe scripts\agent_core.py tick --project <P> [--task <T>] --run <R>             # 推进一轮到当前可推进边界
```

## 能力边界与常见坑

1. **63 工具锁不变**：AgentCore 不是新 MCP 工具，不注册进 `server/main.py`；其它非 DSH 客户端也能直接 `python scripts/agent_core.py` 或 import `matcalc.agent_core.Engine` 使用。
2. **与 `workflows.py` `state.json` 的关系**：AgentCore 不改写既有 `workflows.py` 的 `state.json`，也不猴子补丁 `_STEP_HANDLERS`；它的运行账本在 `outputs/<project>/tasks/<task_id>/runs/<run_id>/ledger.json`（v2 布局，兼容原位读取旧 `agent_runs/`；带 OS 文件锁 + `revision` CAS + 回滚）。`status`/`plan` 只读，只有显式 `tick`/`run` 才推进。
3. **协议审计以 OUTCAR 为准**：INCAR 写得对但远端 POTCAR 拼错、U 错位、把 static 跑成 `NSW>0`、单核裸跑 `vasp_std` 都会在 OUTCAR 反解阶段被抓为 `protocol_violation`，且**绝不自动重投**（重投同参数无意义）。
4. **自动修复白名单**：只自动改 `NELM/ALGO/AMIX/BMIX/AMIX_MAG/BMIX_MAG` 等纯迭代旋钮（最多默认 2 次重试）和用 `CONTCAR` 做离子续算（最多默认 2 轮）；`extra_incar` 也只接受该白名单且不含 `EDIFFG`，从不改 ENCUT/ISMEAR/U/赝势/k 点。每个 attempt 独立目录 `a1/a2/...`，失败现场完整保留。一次性事件闸门消费一次即作废，每次新失败都要重新由人拍板。
5. **集群安全护栏内置**：`hzw` 默认 VASP 隔离（历史批处理 SIGSEGV）；Slurm 自动带 `--mem` 并在需要节点的脚本加 `LD_LIBRARY_PATH`（如 libstdc++ 要求）；Torque 自动 `mpirun -np $NP -machinefile $PBS_NODEFILE`；SSH 超时后重查远端 `.job_id` 与队列精确作业名认领，绝不盲目 `sbatch` 两次；Slurm 远端 `cat` 拼 POTCAR 并核 TITEL 段数，Torque 本地拼 POTCAR 先核每段 TITEL 与目录名一致再上传。
6. **可选 LLM 插座（`sockets.py`）**：`diagnose_with_llm` 的 `incar_patch` 会被剥离一切非白名单键；`draft_summary_prose` 生成的文字必须过数值接地校验，出现未接地数字会整段回退为确定性模板文本。
7. **仿真模式明确隔离**：`SimulatedBackend` 和 `--simulate` / `demo` 只用于测试与演示，输出报告带醒目「非真实 DFT」横幅、账本 `simulated: true`、缓存键 `sim` 前缀与真实缓存隔离。

## 示例

完全离线看一眼端到端闭环（无需集群、无需 key，默认写到系统临时目录，不污染仓库 `outputs/`）：

```powershell
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe scripts\agent_core.py demo --out-dir "$env:TEMP\ac_demo"
```

JSON 输出里 `reason="done"`、`simulated=true`；打开 `report_path` 可看到 SCF 自动重试（`site_vac` attempt 2）与静态子分支结算表。

真实 MP 空位形成能 `spec.json` 骨架（产物落 `outputs/024_like_demo/`）：

```json
{
  "project": "024_like_demo",
  "run_id": "vac_mp_v1",
  "node": "bkzhang",
  "ppn": 16,
  "mem_gb": 16,
  "auto_submit": true,
  "contract": {
    "name": "mp_gga_u", "scheme": "GGA", "align_mp": true,
    "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
    "u_map": {"Mn": 3.9}, "u_source": "mp_official",
    "kpoints_grid": [5, 5, 1], "ispin": 2, "magmom": {"Mn": 4.5}
  },
  "branches": [
    {"id": "parent", "group": "O_vac", "stage": "relax", "coeff": -1.0, "poscar_path": "server/outputs/024_like_demo/structures/parent.vasp"},
    {"id": "vac_site1", "group": "O_vac", "stage": "relax", "coeff": 1.0, "poscar_path": "server/outputs/024_like_demo/structures/vac_site1.vasp"},
    {"id": "O2", "group": "O_vac", "stage": "static", "want_static": false, "coeff": 0.5, "is_reference": true, "poscar_path": "server/outputs/024_like_demo/structures/o2.vasp"}
  ]
}
```

## 相关技能

- [mat-ehull-stability](../mat-ehull-stability/SKILL.md)（0 K 凸包与 MP 热力学初筛）
- [mat-diffusion-aimd](../mat-diffusion-aimd/SKILL.md)（AIMD 扩散系数与 Arrhenius 后处理）

## 附：任务目录 v2 与重复测试收纳（本地 + 远程镜像）

同一个问题多次测试不会散落在各处，而是聚在一个「任务家」里，本地和远程相对路径**逐字一致**：

```text
本地 server/outputs/<project>/tasks/<task_id>/
├── task.json / CURRENT.json       # current_run 与 latest_verified_run 指针（Windows 不依赖软链权限）
└── runs/
    ├── r001/                      # 第 1 次测试（run_label 记录用途）
    │   ├── ledger.json + report.md + summary.json + comparison.csv + manifest.json
    │   └── work/<branch>/         # run 根目录只放账本和报告，分支全部收在 work/ 下
    │       ├── branch_result.json # 一张卡写清采用了哪个 attempt、能量、OUTCAR 位置
    │       └── a1/, a2/           # 不可变 attempt（仅重试才多一层）
    └── r002/ ...

远程 <workroot>/matcalc_agent/<project>/tasks/<task_id>/
├── latest -> runs/r002            # 远端 Linux 软链，登集群直接 cd latest
├── CURRENT.json
└── runs/r002/work/<branch>/a1/    # 与本地相对路径完全相同
```

重复测试里未变化的分支（结构+物理契约相同）直接命中缓存 `reused`，不重算也不重复占远端目录。清理旧测试时**默认只读预览、执行也是 `mv` 进回收站**（本地 `agent_trash/`、远端 `_trash/`），绝不 `rm -rf`：

```powershell
# 只读看这个任务有哪些测试批次
.\.venv\Scripts\python.exe scripts\agent_core.py runs --project <P> --task <T>

# 只读预览清理计划（不带 --apply 不改任何文件；每个被保留的批次都写明保护原因）
.\.venv\Scripts\python.exe scripts\agent_core.py cleanup --project <P> --task <T> --keep-last 3 --min-age-hours 12

# 真正执行：本地移入 agent_trash；加 --remote 同时把远端 run mv 进 _trash（先查队列确认无在跑作业）
.\.venv\Scripts\python.exe scripts\agent_core.py cleanup --project <P> --task <T> --keep-last 3 --apply

# 只想省远端磁盘但保留所有 OUTCAR/报告：只清 WAVECAR/CHGCAR 重文件
.\.venv\Scripts\python.exe scripts\agent_core.py cleanup --project <P> --task <T> --mode vacuum --remote --apply
```

永不清理保护线：`current_run`、`latest_verified_run`、`pinned`（可在 spec 设 `"pinned": true` 钉住重要批次）、`keep_last` 内批次、未满最小年龄、或含任何未终结分支的批次；远端调度器显示仍有活跃作业时本地也一并保留。
