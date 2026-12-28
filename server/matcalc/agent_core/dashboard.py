"""AgentCore 只读任务看板（纯本地静态 HTML + 结构化快照）。

特性：
- 严格只读：扫描 outputs/<project>/tasks/<task>/runs/<run>/（兼容 v1 agent_runs/），绝不写账本、绝不发 SSH；
- 零外部依赖：自包含单文件 HTML（可选将 tdos.png / neb_profile.png 内联为 data URI，离线双击即可看图）；
- 突出行动信息：汇总全部待审批闸门（含可直接复制的 approve 命令）、组/方程能量与置信度、DOS/AIMD/Bader/NEB 表、异常包。
"""
from __future__ import annotations

import base64
import html
import json
import time
from pathlib import Path
from typing import Any, Optional

try:
    from .layout import outputs_root, read_current_pointers
except ImportError:  # pragma: no cover
    from matcalc.agent_core.layout import outputs_root, read_current_pointers


def _safe_json(p: Path) -> Optional[dict[str, Any]]:
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _img_data_uri(p_str: Optional[str], max_bytes: int = 400_000) -> Optional[str]:
    if not p_str:
        return None
    p = Path(p_str)
    if not p.is_file():
        return None
    try:
        raw = p.read_bytes()
        if len(raw) > max_bytes:
            return None
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    except OSError:
        return None


def _summarize_run_dir(project: str, task_id: Optional[str], run_id: str, rdir: Path,
                       layout_ver: int, cur_ptr: dict[str, Any],
                       embed_images: bool = False) -> Optional[dict[str, Any]]:
    led = _safe_json(rdir / "ledger.json")
    if not led:
        return None
    summ = _safe_json(rdir / "summary.json") or {}
    wake = _safe_json(rdir / "wake_event.json") or {}

    branches = led.get("branches") or {}
    counts: dict[str, int] = {}
    stages: set[str] = set()
    nodes_set: set[str] = set()
    if led.get("node"):
        nodes_set.add(str(led["node"]))
    mlip_used = 0
    for b in branches.values():
        s = str(b.get("status") or "?")
        counts[s] = counts.get(s, 0) + 1
        if b.get("stage"):
            stages.add(str(b["stage"]))
        if b.get("node"):
            nodes_set.add(str(b["node"]))
        if b.get("mlip_preopt_result"):
            mlip_used += 1

    gates_map = led.get("gates") or {}
    open_gates = []
    for bid in (led.get("branch_order") or list(branches.keys())):
        b = branches.get(bid) or {}
        if b.get("status") == "waiting_human" and b.get("gate_id") in gates_map:
            g = gates_map[b["gate_id"]]
            t_flag = f" --task {task_id}" if task_id else ""
            opts = g.get("options") or []
            sample_choice = opts[0].get("choice", "approve") if opts else "approve"
            open_gates.append({
                "gate_id": g.get("gate_id"),
                "kind": g.get("kind"),
                "branch_id": bid,
                "question": g.get("question"),
                "options": opts,
                "approve_cmd": (
                    f"python scripts/agent_core.py approve --project {project}{t_flag} "
                    f"--run {run_id} --gate {g.get('gate_id')} --choice {sample_choice}"
                ),
            })

    plots: list[dict[str, str]] = []
    if embed_images:
        for bid, dr in (summ.get("dos_results") or {}).items():
            uri = _img_data_uri(dr.get("tdos_png"))
            if uri:
                plots.append({"label": f"DOS · {bid}", "uri": uri})
        for bid, nr in (summ.get("neb_results") or {}).items():
            uri = _img_data_uri(nr.get("profile_png"))
            if uri:
                plots.append({"label": f"NEB · {bid}", "uri": uri})
        for bid, ar in (summ.get("aimd_results") or {}).items():
            diff = ar.get("diffusion") or {}
            uri = _img_data_uri(diff.get("msd_png")) if isinstance(diff, dict) else None
            if uri:
                plots.append({"label": f"MSD · {bid}", "uri": uri})
        for sp, arr in (summ.get("arrhenius_results") or {}).items():
            uri = _img_data_uri(arr.get("arrhenius_png")) if isinstance(arr, dict) else None
            if uri:
                plots.append({"label": f"Arrhenius · {sp}", "uri": uri})

    groups_compact = {
        k: {
            "complete": g.get("complete"), "value_eV": g.get("value_eV"),
            "ranking_confidence": g.get("ranking_confidence"), "reasons": g.get("reasons") or [],
        }
        for k, g in (summ.get("groups") or {}).items()
    }

    return {
        "project": project,
        "task_id": task_id,
        "run_id": run_id,
        "layout": f"v{layout_ver}",
        "label": led.get("run_label") or "",
        "node": "+".join(sorted(nodes_set)) if len(nodes_set) > 1 else (led.get("node") or ""),
        "nodes": sorted(nodes_set),
        "status": led.get("status") or "unknown",
        "simulated": bool(led.get("simulated")),
        "complete": bool(summ.get("complete", False)),
        "contract_hash": (led.get("contract_hash") or "")[:12],
        "is_current": bool(task_id and cur_ptr.get("current_run") == run_id),
        "is_latest_verified": bool(task_id and cur_ptr.get("latest_verified_run") == run_id),
        "updated_at": float(led.get("updated_at") or led.get("created_at") or 0.0),
        "branch_counts": counts,
        "stages": sorted(stages),
        "mlip_preopt_count": mlip_used,
        "open_gates": open_gates,
        "wake_reason": wake.get("reason"),
        "wake_error": wake.get("error"),
        "anomaly_packets": wake.get("anomaly_packets") or {},
        "groups": groups_compact,
        "dos_results": summ.get("dos_results") or {},
        "aimd_results": summ.get("aimd_results") or {},
        "arrhenius_results": summ.get("arrhenius_results") or {},
        "bader_results": summ.get("bader_results") or {},
        "neb_results": summ.get("neb_results") or {},
        "plots": plots,
        "has_repro_bundle": (rdir / "repro_bundle" / "bundle_manifest.json").is_file(),
        "run_dir": str(rdir.resolve()),
    }


def collect_dashboard_data(project: Optional[str] = None,
                           embed_images: bool = False) -> dict[str, Any]:
    """纯只读扫描 outputs 下所有（或指定项目）AgentCore 任务与批次。"""
    root = outputs_root()
    projects: list[str] = []
    if project:
        if (root / project).is_dir():
            projects = [project]
    elif root.is_dir():
        projects = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))

    runs: list[dict[str, Any]] = []
    tasks_seen: set[tuple[str, str]] = set()
    for proj in projects:
        pdir = root / proj
        troot = pdir / "tasks"
        if troot.is_dir():
            for td in sorted(troot.iterdir()):
                if not td.is_dir():
                    continue
                tid = td.name
                rroot = td / "runs"
                if not rroot.is_dir():
                    continue
                cur_ptr = read_current_pointers(proj, tid)
                for rd in sorted(rroot.iterdir()):
                    if not rd.is_dir():
                        continue
                    rec = _summarize_run_dir(proj, tid, rd.name, rd, 2, cur_ptr, embed_images=embed_images)
                    if rec:
                        runs.append(rec)
                        tasks_seen.add((proj, tid))
        aroot = pdir / "agent_runs"
        if aroot.is_dir():
            for rd in sorted(aroot.iterdir()):
                if not rd.is_dir():
                    continue
                rec = _summarize_run_dir(proj, None, rd.name, rd, 1, {}, embed_images=embed_images)
                if rec:
                    runs.append(rec)
                    tasks_seen.add((proj, f"(v1:{rd.name})"))

    runs.sort(key=lambda r: (0 if r["open_gates"] else 1, -float(r["updated_at"]), r["project"], r["run_id"]))
    all_gates = [
        {**g, "project": r["project"], "task_id": r["task_id"], "run_id": r["run_id"]}
        for r in runs for g in r["open_gates"]
    ]
    return {
        "ok": True,
        "generated_at": time.time(),
        "outputs_root": str(root.resolve()),
        "projects": sorted({r["project"] for r in runs}),
        "project_count": len({r["project"] for r in runs}),
        "task_count": len(tasks_seen),
        "run_count": len(runs),
        "open_gates_count": len(all_gates),
        "open_gates": all_gates,
        "runs": runs,
    }


def _esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def render_dashboard_html(data: dict[str, Any]) -> str:
    """将 collect_dashboard_data 快照渲染为自包含离线只读 HTML 看板。"""
    runs = data.get("runs") or []
    gates = data.get("open_gates") or []
    gen_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(data.get("generated_at") or time.time())))

    gate_cards = []
    for g in gates:
        opts = " · ".join(f"<code>{_esc(o.get('choice'))}</code> ({_esc(o.get('label'))})" for o in (g.get("options") or []))
        gate_cards.append(
            f"<div class='gate-card'>"
            f"<div class='gate-head'><span class='badge badge-warn'>{_esc(g.get('kind'))}</span> "
            f"<strong>{_esc(g.get('project'))} / {_esc(g.get('task_id') or '-')} / {_esc(g.get('run_id'))}</strong> "
            f"· 分支 <code>{_esc(g.get('branch_id'))}</code></div>"
            f"<div class='gate-q'>{_esc(g.get('question'))}</div>"
            f"<div class='gate-opts'>可选: {opts}</div>"
            f"<pre class='cmd'>{_esc(g.get('approve_cmd'))}</pre>"
            f"</div>"
        )
    gates_html = "".join(gate_cards) or "<p class='muted'>当前无待审批闸门。</p>"

    run_cards = []
    for r in runs:
        st_cls = "badge-warn" if r["open_gates"] else ("badge-ok" if r["complete"] else ("badge-err" if r["status"] == "error" else "badge-run"))
        badges = [f"<span class='badge {st_cls}'>{_esc(r['status'])}</span>"]
        if r["is_current"]:
            badges.append("<span class='badge badge-info'>current</span>")
        if r["is_latest_verified"]:
            badges.append("<span class='badge badge-ok'>latest_verified</span>")
        if r["simulated"]:
            badges.append("<span class='badge badge-sim'>SIMULATED</span>")
        if r["mlip_preopt_count"]:
            badges.append(f"<span class='badge badge-info'>MLIP×{r['mlip_preopt_count']}</span>")
        if r.get("has_repro_bundle"):
            badges.append("<span class='badge badge-ok'>repro_bundle</span>")

        cnt_txt = ", ".join(f"{k}:{v}" for k, v in sorted((r.get("branch_counts") or {}).items()))
        # 组能量表
        grp_rows = []
        for gname, g in (r.get("groups") or {}).items():
            val = "N/A" if g.get("value_eV") is None else f"{float(g['value_eV']):.6f}"
            conf = g.get("ranking_confidence") or "-"
            c_cls = "badge-ok" if conf == "high" else "badge-warn"
            grp_rows.append(
                f"<tr><td><code>{_esc(gname)}</code></td><td class='num'>{val}</td>"
                f"<td><span class='badge {c_cls}'>{_esc(conf)}</span></td>"
                f"<td>{_esc('; '.join(g.get('reasons') or []))}</td></tr>"
            )
        grp_html = (
            "<table><thead><tr><th>组/方程</th><th>能量 (eV)</th><th>置信度</th><th>提示</th></tr></thead>"
            f"<tbody>{''.join(grp_rows)}</tbody></table>"
        ) if grp_rows else ""

        # 扩展表征摘要（DOS / AIMD / Bader / NEB）
        ext_blocks = []
        if r["dos_results"]:
            drows = "".join(
                f"<tr><td><code>{_esc(bid)}</code></td><td class='num'>{_esc(d.get('band_gap_eV'))}</td>"
                f"<td class='num'>{_esc(d.get('efermi_eV'))}</td><td>{'✓' if d.get('has_vasprun') else '✗'}</td></tr>"
                for bid, d in r["dos_results"].items()
            )
            ext_blocks.append(f"<h4>DOS</h4><table><thead><tr><th>分支</th><th>带隙(eV)</th><th>E_F(eV)</th><th>vasprun</th></tr></thead><tbody>{drows}</tbody></table>")
        if r["aimd_results"]:
            arows_list = []
            for bid, a in r["aimd_results"].items():
                diff = a.get("diffusion") if isinstance(a.get("diffusion"), dict) else {}
                d_txt = "" if diff.get("D_cm2_per_s") is None else f"{float(diff['D_cm2_per_s']):.2e}"
                s_txt = "" if diff.get("sigma_mS_per_cm") is None else f"{float(diff['sigma_mS_per_cm']):.3g}"
                arows_list.append(
                    f"<tr><td><code>{_esc(bid)}</code></td><td>{_esc(a.get('ensemble'))}</td>"
                    f"<td class='num'>{_esc(a.get('completed_steps'))}/{_esc(a.get('target_steps'))}</td>"
                    f"<td class='num'>{_esc(a.get('mean_temp_K'))}</td><td class='num'>{len(a.get('xdatcar_segments') or [])}</td>"
                    f"<td class='num'>{_esc(d_txt)}</td><td class='num'>{_esc(s_txt)}</td></tr>"
                )
            ext_blocks.append(
                "<h4>AIMD</h4><table><thead><tr><th>分支</th><th>系综</th><th>步数</th><th>平均温度(K)</th>"
                f"<th>轨迹段</th><th>D(cm²/s)</th><th>σ(mS/cm)</th></tr></thead><tbody>{''.join(arows_list)}</tbody></table>"
            )
        if r.get("arrhenius_results"):
            arr_rows = []
            for sp, arr in r["arrhenius_results"].items():
                if not isinstance(arr, dict) or not arr.get("ok"):
                    continue
                arr_rows.append(
                    f"<tr><td><code>{_esc(sp)}</code></td><td class='num'>{_esc(arr.get('distinct_temps_count'))}</td>"
                    f"<td class='num'>{_esc(arr.get('Ea_eV'))}</td><td class='num'>{_esc(arr.get('fit_R2'))}</td>"
                    f"<td class='num'>{_esc(arr.get('sigma_extrap_mS_per_cm'))}</td></tr>"
                )
            if arr_rows:
                ext_blocks.append(
                    "<h4>Arrhenius</h4><table><thead><tr><th>物种</th><th>温度点</th><th>Ea(eV)</th>"
                    f"<th>R²</th><th>σ@300K(mS/cm)</th></tr></thead><tbody>{''.join(arr_rows)}</tbody></table>"
                )
        if r["bader_results"]:
            brows_list = []
            for bid, b in r["bader_results"].items():
                sp_parts = [f"{k}:{v.get('mean_dq', 0.0):+.3f}" for k, v in (b.get("species_stats") or {}).items()]
                brows_list.append(
                    f"<tr><td><code>{_esc(bid)}</code></td><td class='num'>{_esc(b.get('n_atoms'))}</td>"
                    f"<td class='num'>{_esc(b.get('total_dq_sum'))}</td>"
                    f"<td>{_esc(', '.join(sp_parts))}</td></tr>"
                )
            brows = "".join(brows_list)
            ext_blocks.append(f"<h4>Bader</h4><table><thead><tr><th>分支</th><th>原子数</th><th>ΣΔq(e)</th><th>物种均电荷</th></tr></thead><tbody>{brows}</tbody></table>")
        if r["neb_results"]:
            nrows = "".join(
                f"<tr><td><code>{_esc(bid)}</code></td><td class='num'>{_esc(n.get('n_images'))}</td>"
                f"<td>{_esc(n.get('saddle_image'))}</td><td class='num'>{_esc(n.get('forward_barrier_eV'))}</td>"
                f"<td class='num'>{_esc(n.get('reverse_barrier_eV'))}</td><td class='num'>{_esc(n.get('max_force_eV_A'))}</td></tr>"
                for bid, n in r["neb_results"].items()
            )
            ext_blocks.append(f"<h4>CI-NEB</h4><table><thead><tr><th>分支</th><th>图像</th><th>鞍点</th><th>正向势垒(eV)</th><th>逆向势垒(eV)</th><th>最大受力</th></tr></thead><tbody>{nrows}</tbody></table>")

        plots_html = ""
        if r["plots"]:
            imgs = "".join(
                f"<figure><img src='{p['uri']}' alt='{_esc(p['label'])}'/><figcaption>{_esc(p['label'])}</figcaption></figure>"
                for p in r["plots"]
            )
            plots_html = f"<div class='plots'>{imgs}</div>"

        anom_html = ""
        if r["anomaly_packets"]:
            anom_json = html.escape(json.dumps(r["anomaly_packets"], ensure_ascii=False, indent=2))
            anom_html = f"<details><summary>异常证据包（{len(r['anomaly_packets'])}）</summary><pre class='anom'>{anom_json}</pre></details>"

        search_key = f"{r['project']} {r['task_id'] or ''} {r['run_id']} {r['label']} {r['node']} {r['status']}".lower()
        run_cards.append(
            f"<section class='run-card' data-search='{_esc(search_key)}' data-status='{_esc(r['status'])}' data-gated='{1 if r['open_gates'] else 0}'>"
            f"<div class='run-head'><div><strong>{_esc(r['project'])}</strong> / {_esc(r['task_id'] or '(v1)')} / "
            f"<code>{_esc(r['run_id'])}</code>"
            + (f" <span class='muted'>({_esc(r['label'])})</span>" if r["label"] else "")
            + f"</div><div class='badges'>{''.join(badges)}</div></div>"
            f"<div class='meta'>节点: <code>{_esc(r['node'])}</code> · 指纹: <code>{_esc(r['contract_hash'])}</code> · "
            f"阶段: {_esc(','.join(r['stages']))} · 分支: {_esc(cnt_txt)}</div>"
            f"{grp_html}{''.join(ext_blocks)}{plots_html}{anom_html}"
            f"</section>"
        )

    runs_html = "".join(run_cards) or "<p class='muted'>未发现任何 AgentCore 运行记录。</p>"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>MatCalcAgent · AgentCore 任务看板</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --line:#334155; --txt:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--txt); line-height:1.5; }}
  header {{ padding:20px 28px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }}
  header h1 {{ margin:0; font-size:20px; }}
  main {{ max-width:1280px; margin:0 auto; padding:20px 24px 48px; }}
  .stats {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:12px; margin-bottom:20px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .stat .k {{ font-size:12px; color:var(--muted); }}
  .stat .v {{ font-size:26px; font-weight:700; margin-top:4px; }}
  .toolbar {{ display:flex; gap:10px; flex-wrap:wrap; margin:16px 0; }}
  .toolbar input, .toolbar select {{ background:var(--card); color:var(--txt); border:1px solid var(--line); border-radius:8px; padding:8px 12px; font-size:14px; }}
  .toolbar input {{ flex:1; min-width:220px; }}
  .run-card, .gate-card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin-bottom:14px; }}
  .gate-card {{ border-left:4px solid var(--warn); }}
  .run-head {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; }}
  .badges {{ display:flex; gap:6px; flex-wrap:wrap; }}
  .badge {{ font-size:12px; padding:2px 8px; border-radius:999px; font-weight:600; }}
  .badge-ok {{ background:#14532d; color:#86efac; }}
  .badge-warn {{ background:#78350f; color:#fde68a; }}
  .badge-err {{ background:#7f1d1d; color:#fca5a5; }}
  .badge-run {{ background:#1e3a8a; color:#93c5fd; }}
  .badge-info {{ background:#0c4a6e; color:#7dd3fc; }}
  .badge-sim {{ background:#4c1d95; color:#ddd6fe; }}
  .meta {{ font-size:12px; color:var(--muted); margin:6px 0 10px; }}
  .muted {{ color:var(--muted); }}
  table {{ width:100%; border-collapse:collapse; margin:8px 0 12px; font-size:13px; }}
  th, td {{ border-bottom:1px solid var(--line); padding:6px 8px; text-align:left; }}
  th {{ color:var(--muted); font-weight:600; }}
  td.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  code {{ background:#0b1220; padding:1px 5px; border-radius:4px; font-size:12px; }}
  pre.cmd, pre.anom {{ background:#0b1220; padding:10px 12px; border-radius:8px; overflow-x:auto; font-size:12px; }}
  .plots {{ display:flex; gap:14px; flex-wrap:wrap; margin-top:10px; }}
  .plots figure {{ margin:0; background:#fff; color:#0f172a; padding:6px; border-radius:8px; max-width:360px; }}
  .plots img {{ max-width:100%; display:block; }}
  .plots figcaption {{ font-size:12px; text-align:center; margin-top:4px; }}
  h2 {{ font-size:16px; margin:20px 0 10px; }}
  h4 {{ font-size:13px; margin:10px 0 4px; color:var(--accent); }}
</style>
</head>
<body>
<header>
  <h1>MatCalcAgent · AgentCore 任务看板（只读）</h1>
  <div class="muted">生成时间: {_esc(gen_ts)} · 根目录: <code>{_esc(data.get('outputs_root'))}</code></div>
</header>
<main>
  <div class="stats">
    <div class="stat"><div class="k">项目数</div><div class="v">{int(data.get('project_count', 0))}</div></div>
    <div class="stat"><div class="k">任务家数</div><div class="v">{int(data.get('task_count', 0))}</div></div>
    <div class="stat"><div class="k">运行批次</div><div class="v">{int(data.get('run_count', 0))}</div></div>
    <div class="stat"><div class="k">待审批闸门</div><div class="v" style="color:var(--warn)">{int(data.get('open_gates_count', 0))}</div></div>
  </div>
  <h2>待审批闸门（Human Gates）</h2>
  {gates_html}
  <h2>运行批次总览</h2>
  <div class="toolbar">
    <input id="q" type="search" placeholder="筛选项目 / task_id / run_id / 节点 / 标签..." oninput="filterRuns()" />
    <select id="st" onchange="filterRuns()">
      <option value="">全部状态</option>
      <option value="__gated">仅看有闸门</option>
      <option value="running">running</option>
      <option value="paused_gate">paused_gate</option>
      <option value="done">done</option>
      <option value="error">error</option>
    </select>
  </div>
  <div id="runs">{runs_html}</div>
</main>
<script>
function filterRuns() {{
  const q = (document.getElementById('q').value || '').trim().toLowerCase();
  const st = document.getElementById('st').value;
  document.querySelectorAll('.run-card').forEach(el => {{
    const okQ = !q || (el.dataset.search || '').includes(q);
    const okS = !st || (st === '__gated' ? el.dataset.gated === '1' : el.dataset.status === st);
    el.style.display = (okQ && okS) ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""


def write_dashboard_html(project: Optional[str] = None,
                         out_path: Optional[str] = None,
                         embed_images: bool = True) -> dict[str, Any]:
    """生成并落盘只读 HTML 看板（不修改任何账本或计算状态）。"""
    data = collect_dashboard_data(project=project, embed_images=embed_images)
    html_str = render_dashboard_html(data)
    if out_path:
        dest = Path(out_path)
    elif project:
        dest = outputs_root() / project / "dashboard.html"
    else:
        dest = outputs_root() / "dashboard.html"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html_str, encoding="utf-8", newline="\n")
    return {
        "ok": True,
        "html_path": str(dest.resolve()),
        "project_count": data["project_count"],
        "task_count": data["task_count"],
        "run_count": data["run_count"],
        "open_gates_count": data["open_gates_count"],
    }
