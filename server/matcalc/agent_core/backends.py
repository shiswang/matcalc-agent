"""执行后端：SshBackend（真实 Torque/Slurm 双族幂等提交/批量轮询/原子回收）与 SimulatedBackend（离线闭环仿真）。

隔离原则：
- Engine 只调用本文件的窄接口，不直接拼 SSH；
- SSH/SCP 前缀全部来自 server/remote.py 单点（ssh_prefix_for_node）；
- 提交远端用远端 .job_id + 调度器精确作业名双重认领（SSH 超时后绝不盲目重投）；
- 回收先落 .part 暂存目录，OUTCAR 到位并校验非空后才原子改名发布。
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from .. import clusters as _clusters
    from .contract import ProtocolContract
    from .verify import parse_incar
except ImportError:  # pragma: no cover
    from matcalc import clusters as _clusters
    from matcalc.agent_core.contract import ProtocolContract
    from matcalc.agent_core.verify import parse_incar

try:  # remote 位于 server/ 层（agent_core 的上上级包）
    from ... import remote as _remote  # type: ignore[no-redef]
except ImportError:  # pragma: no cover —— 包/脚本直跑回退
    try:
        from server import remote as _remote  # type: ignore[no-redef]
    except ImportError:
        import remote as _remote  # type: ignore[no-redef]


ACTIVE_SLURM_STATES = {"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "SUSPENDED", "REQUEUED", "RESIZING", "SPECIAL_EXIT"}


def _sh_path(p: str) -> str:
    """把远端路径转成安全 bash 片段，且保留 ~ 开头的 home 展开（用 "$HOME" 替代）。"""
    s = str(p)
    if s.startswith("~/"):
        rest = s[2:]
        return '"$HOME"' + "".join("/" + shlex.quote(seg) for seg in rest.split("/") if seg != "")
    if s == "~":
        return '"$HOME"'
    if s.startswith("~"):
        raise ValueError(f"不支持 ~user 形式的远端路径（防建目录与 scp 展开不一致），请写绝对路径或 ~/...: {s!r}")
    return shlex.quote(s)


def _assert_scp_remote_dir(remote_dir: str) -> None:
    s = str(remote_dir)
    if not re.fullmatch(r"[A-Za-z0-9_.~/]+", s) or s[1:].find("~") >= 0:
        raise ValueError(f"远端 scp 目录含非安全字符（空格/引号/$/` 等一律拒绝）: {remote_dir!r}")


def _job_script_name(node_cfg: dict[str, Any]) -> str:
    return "job.sbatch" if str(node_cfg.get("scheduler", "slurm")).lower() == "slurm" else "job.pbs"


def make_job_name(run_id: str, branch_id: str, attempt: int) -> str:
    """跨 run/分支/attempt 唯一的 12 字符调度器作业名（字母开头，只含字母数字）。"""
    h = hashlib.sha256(f"{run_id}|{branch_id}|{attempt}".encode("utf-8")).hexdigest()
    return f"mc{h[:10]}"


def remote_attempt_path(node_cfg: dict[str, Any], project: str, run_id: str, branch_id: str,
                        attempt: int, task_id: Optional[str] = None) -> str:
    """远程 attempt 目录：v2（给 task_id）与本地 tasks/<task>/runs/<run>/work/<branch>/a<N> 完全镜像。"""
    if task_id:
        try:
            from .layout import remote_base_root, remote_branch_dir
        except ImportError:  # pragma: no cover
            from matcalc.agent_core.layout import remote_base_root, remote_branch_dir
        base = remote_base_root(node_cfg)
        return remote_branch_dir(base, project, task_id, run_id, branch_id, attempt=attempt)
    workroot = str(node_cfg.get("workroot") or "~/matcalc").rstrip("/")
    return f"{workroot}/matcalc_agent/{project}/{run_id}/{branch_id}/a{attempt}"


class SshBackend:
    """真实集群后端（构造时不发任何网络请求）。"""
    is_simulated = False

    def __init__(self, timeout: int = 120):
        self.timeout = int(timeout)

    def node_cfg(self, node_name: str) -> dict[str, Any]:
        return dict(_clusters.get_node(node_name))

    def potcar_mode(self, node_name: str) -> str:
        cfg = self.node_cfg(node_name)
        if cfg.get("potcar_mode"):
            return str(cfg["potcar_mode"])
        # Slurm 节点远端赝势库齐全（024 经验：上传大 POTCAR 会撑爆 home 配额），默认远端 cat；Torque 本地拼好上传
        return "remote_cat" if str(cfg.get("scheduler", "slurm")).lower() == "slurm" else "local_upload"

    def script_name(self, node_cfg: dict[str, Any]) -> str:
        return _job_script_name(node_cfg)

    def ensure_local_potcar(self, input_dir: os.PathLike | str,
                            contract: ProtocolContract, species_order: list[str],
                            node_cfg: Optional[dict[str, Any]] = None,
                            use_vasp6: bool = False) -> tuple[bool, str]:
        lib_str = None
        if use_vasp6 and node_cfg and node_cfg.get("local_potcar_lib_vasp6"):
            cand = Path(str(node_cfg["local_potcar_lib_vasp6"]))
            if cand.is_dir():
                lib_str = str(cand)
        lib = Path(lib_str or _clusters.local_potcar_lib())
        segs: list[bytes] = []
        titel_syms: list[str] = []
        for el in species_order:
            variant = contract.potcar_for(el)
            p = lib / variant / "POTCAR"
            if not p.is_file():
                return False, f"本地赝势库缺少目录 {variant}/POTCAR（{lib}）"
            raw = p.read_bytes()
            m = re.search(rb"TITEL\s*=\s*PAW_\S+\s+(\S+)", raw)
            if not m:
                return False, f"POTCAR 段缺 TITEL: {p}"
            tname = m.group(1).decode("utf-8", "replace")
            tsym = tname.split("_")[0]
            if tsym != el:
                return False, f"赝势目录 {variant} 内 TITEL 是 {tname}（{tsym}），与期望元素 {el} 不符"
            if tname != variant:
                return False, f"赝势目录 {variant} 内实际 TITEL 是 {tname}（文件内容与目录名不符）"
            titel_syms.append(tsym)
            segs.append(raw if raw.endswith(b"\n") else raw + b"\n")
        if titel_syms != list(species_order):
            return False, f"POTCAR 物种序 {titel_syms} 与 POSCAR {species_order} 不一致"
        out_path = Path(input_dir) / "POTCAR"
        tmp = out_path.with_name(f"POTCAR.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_bytes(b"".join(segs))
        os.replace(tmp, out_path)
        return True, "ok"

    def _ssh_options(self, node_cfg: dict[str, Any], for_stdin: bool = False) -> list[str]:
        args = list(_remote.ssh_prefix_for_node(node_cfg, scp=False))
        if for_stdin:
            args = [a for a in args if a != "-n"]
            args.append("-T")
        return args

    def _run_remote(self, node_cfg: dict[str, Any], remote_cmd: str, timeout: Optional[int] = None,
                    stdin_script: Optional[str] = None) -> dict[str, Any]:
        to = int(timeout or self.timeout)
        use_stdin = stdin_script is not None
        eff_cmd = remote_cmd
        if stdin_script is not None and remote_cmd == r"tr -d '\r' | bash -s":
            norm = stdin_script.replace("\r\n", "\n").replace("\r", "\n")
            b64 = base64.b64encode(norm.encode("utf-8")).decode("ascii")
            # 常规脚本用 base64 经命令参数直传并保持 ssh -n，根除 Windows OpenSSH 管道写 0 字节的坑
            if len(b64) <= 6000:
                eff_cmd = f"printf '%s' '{b64}' | base64 -d | bash -s"
                use_stdin = False
        cmd = self._ssh_options(node_cfg, for_stdin=use_stdin) + [str(node_cfg["host"]), eff_cmd]
        try:
            kw: dict[str, Any] = {"capture_output": True, "timeout": to}
            if use_stdin and stdin_script is not None:
                kw["input"] = stdin_script.encode("utf-8")
            p = subprocess.run(cmd, **kw)
            return {
                "exit": p.returncode,
                "stdout": (p.stdout or b"").decode("utf-8", "replace"),
                "stderr": (p.stderr or b"").decode("utf-8", "replace"),
            }
        except subprocess.TimeoutExpired:
            return {"exit": 124, "stdout": "", "stderr": f"SSH 超时（>{to}s）"}
        except Exception as e:  # noqa: BLE001
            return {"exit": 1, "stdout": "", "stderr": f"SSH 异常: {e}"}

    def _scp_upload(self, node_cfg: dict[str, Any], local_path: Path, remote_dir: str) -> tuple[int, str]:
        _assert_scp_remote_dir(remote_dir)
        scp = _remote.ssh_prefix_for_node(node_cfg, scp=True)
        dest = f"{node_cfg['host']}:{remote_dir}/{local_path.name}"
        try:
            p = subprocess.run(scp + [str(local_path), dest], capture_output=True, timeout=self.timeout + 60)
            return p.returncode, ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace")[-500:]
        except Exception as e:  # noqa: BLE001
            return 1, str(e)

    def _scp_download(self, node_cfg: dict[str, Any], remote_file: str, local_file: Path) -> tuple[int, str]:
        _assert_scp_remote_dir(remote_file)
        scp = _remote.ssh_prefix_for_node(node_cfg, scp=True)
        src = f"{node_cfg['host']}:{remote_file}"
        try:
            p = subprocess.run(scp + [src, str(local_file)], capture_output=True, timeout=self.timeout + 120)
            return p.returncode, ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace")[-500:]
        except Exception as e:  # noqa: BLE001
            return 1, str(e)

    def upload_inputs(self, node_name: str, input_dir: os.PathLike | str,
                      remote_attempt_dir: str, script_name: str) -> tuple[bool, str]:
        cfg = self.node_cfg(node_name)
        d = Path(input_dir)
        img_dirs = sorted(p for p in d.iterdir() if p.is_dir() and re.fullmatch(r"\d{2}", p.name))
        mkdir_targets = [_sh_path(remote_attempt_dir)] + [_sh_path(f"{remote_attempt_dir}/{p.name}") for p in img_dirs]
        r = self._run_remote(cfg, "mkdir -p " + " ".join(mkdir_targets))
        if r["exit"] != 0:
            return False, f"远端建目录失败: {r['stderr'][:200] or r['stdout'][:200]}"
        files = ["INCAR", "KPOINTS", "POSCAR", script_name]
        if (d / "POTCAR").is_file():
            files.append("POTCAR")
        for fn in files:
            local_p = d / fn
            if not local_p.is_file():
                return False, f"本地待上传文件不存在 {local_p}"
            rc, msg = self._scp_upload(cfg, local_p, remote_attempt_dir)
            if rc != 0:
                return False, f"上传 {fn} 失败 (rc={rc}): {msg}"
        for sub in img_dirs:
            sub_pos = sub / "POSCAR"
            if sub_pos.is_file():
                rc, msg = self._scp_upload(cfg, sub_pos, f"{remote_attempt_dir}/{sub.name}")
                if rc != 0:
                    return False, f"上传 {sub.name}/POSCAR 失败 (rc={rc}): {msg}"
        return True, "ok"

    def submit_job(self, node_name: str, remote_attempt_dir: str, script_name: str,
                   job_name: str, species_variants: list[str], potcar_mode: str,
                   meta: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
        """远端幂等提交：.job_id 文件 + 队列精确作业名认领；支持远端 cat POTCAR 并核 TITEL 数。"""
        cfg = self.node_cfg(node_name)
        scheduler = str(cfg.get("scheduler", "slurm")).lower()
        for v in species_variants:
            if not re.fullmatch(r"[A-Za-z0-9_]+", str(v)):
                return False, f"非法赝势目录名（含特殊字符）: {v!r}"
        rdir = _sh_path(remote_attempt_dir)
        jn = re.sub(r"[^A-Za-z0-9-]", "", job_name)
        lines = [
            "set -u",
            f"D={rdir}",
            'mkdir -p "$D" || { echo "MKDIR_FAIL"; exit 2; }',
            'cd "$D" || exit 2',
            # 远端原子目录锁：同一 attempt 目录的「查重→提交→写 .job_id」严格串行
            "locked=0",
            "i=0",
            "while [ $i -lt 45 ]; do",
            "  if mkdir .submit_lock 2>/dev/null; then locked=1; break; fi",
            "  sleep 1",
            "  i=$((i + 1))",
            "done",
            'if [ "$locked" -ne 1 ]; then echo "SUBMIT_LOCK_BUSY"; exit 9; fi',
            "trap 'rmdir .submit_lock 2>/dev/null || true' EXIT HUP INT TERM",
            'if [ -s .job_id ]; then',
            '  echo "EXISTING $(cat .job_id)"',
            "  exit 0",
            "fi",
        ]
        if scheduler == "slurm":
            lines += [
                f'JN="{jn}"',
                'FOUND=$(squeue -h -o \'%i|%j\' -n "$JN" 2>/dev/null | awk -F\'|\' -v jn="$JN" \'$2 == jn {print $1; exit}\')',
                'if [ -n "$FOUND" ]; then',
                '  printf "%s\\n" "$FOUND" > .job_id.tmp.$$ && mv -f .job_id.tmp.$$ .job_id || { echo "WRITE_JID_FAIL"; exit 8; }',
                '  echo "ADOPTED $FOUND"',
                "  exit 0",
                "fi",
                # sacct 近期记账认领：覆盖 sbatch 后短寿任务迅速离队、.job_id 尚未来得及写就超时的场景
                'FOUND=$(sacct -X -n -P --name="$JN" --format=JobIDRaw,JobName%40 2>/dev/null | awk -F\'|\' -v jn="$JN" \'$2 == jn {print $1; exit}\')',
                'if [ -n "$FOUND" ]; then',
                '  printf "%s\\n" "$FOUND" > .job_id.tmp.$$ && mv -f .job_id.tmp.$$ .job_id || { echo "WRITE_JID_FAIL"; exit 8; }',
                '  echo "ADOPTED $FOUND"',
                "  exit 0",
                "fi",
            ]
        else:
            lines += [
                f'JN="{jn}"',
                'FOUND=$(qstat -a 2>/dev/null | awk -v jn="$JN" \'$4 == jn {print $1; exit}\')',
                'if [ -n "$FOUND" ]; then',
                '  printf "%s\\n" "$FOUND" > .job_id.tmp.$$ && mv -f .job_id.tmp.$$ .job_id || { echo "WRITE_JID_FAIL"; exit 8; }',
                '  echo "ADOPTED $FOUND"',
                "  exit 0",
                "fi",
            ]

        if potcar_mode == "remote_cat":
            lib = cfg.get("remote_potcar_lib") or cfg.get("local_potcar_lib")
            if not lib:
                return False, "SUBMIT_REJECTED: remote_cat 模式但 clusters.json 未配置节点远端赝势库路径"
            lib_sh = _sh_path(str(lib))
            vlist = " ".join(shlex.quote(v) for v in species_variants)
            exp_csv = ",".join(species_variants)
            lines += [
                f"LIB={lib_sh}",
                'TMP_POT="POTCAR.tmp."$$',
                ': > "$TMP_POT"',
                f"for v in {vlist}; do",
                '  if [ ! -s "$LIB/$v/POTCAR" ]; then echo "MISSING_POTCAR $v"; rm -f "$TMP_POT"; exit 3; fi' ,
                '  cat "$LIB/$v/POTCAR" >> "$TMP_POT"',
                "done",
                'NT=$(grep -c TITEL "$TMP_POT" || true)',
                f'if [ "$NT" -ne {len(species_variants)} ]; then echo "TITEL_COUNT_MISMATCH $NT"; rm -f "$TMP_POT"; exit 4; fi',
                # 核对 POTCAR 每段完整变体名与期望 variants 序列完全一致（防裸 Fe 混入 Fe_pv）
                'GOTV=$(awk -v want="' + str(len(species_variants)) + '" \'BEGIN{s="";m=0} /TITEL/{if(m<want){if(m>0)s=s ",";t="";for(i=1;i<=NF;i++){if($i=="="){t=$(i+2);break}};s=s t;m++}} END{print s}\' "$TMP_POT")',
                f'if [ "$GOTV" != "{exp_csv}" ]; then echo "TITEL_VARIANT_MISMATCH $GOTV"; rm -f "$TMP_POT"; exit 4; fi',
                'mv -f "$TMP_POT" POTCAR',
            ]

        sq = shlex.quote(script_name)
        if scheduler == "slurm":
            lines += [
                f'OUT=$(sbatch --parsable {sq} 2>&1) || {{ echo "SBATCH_ERR $OUT"; exit 5; }}',
                'JID=$(printf "%s" "$OUT" | tail -n 1 | tr -d "[:space:]")',
                'JID=${JID%%;*}',
            ]
        else:
            lines += [
                f'OUT=$(qsub {sq} 2>&1) || {{ echo "QSUB_ERR $OUT"; exit 5; }}',
                'JID=$(printf "%s\\n" "$OUT" | tail -n 1 | tr -d "[:space:]")',
            ]
        lines += [
            'if [ -z "$JID" ]; then echo "EMPTY_JOBID $OUT"; exit 6; fi',
            'printf "%s\\n" "$JID" > .job_id.tmp.$$ && mv -f .job_id.tmp.$$ .job_id || { echo "WRITE_JID_FAIL"; exit 7; }',
            'echo "SUBMITTED $JID"',
        ]
        script = "\n".join(lines) + "\n"
        r = self._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=script)
        for raw_ln in (r["stdout"] or "").splitlines():
            ln = raw_ln.strip()
            for tag in ("SUBMITTED", "ADOPTED", "EXISTING"):
                if ln.startswith(tag + " ") and ln.split()[1]:
                    return True, ln.split(None, 1)[1].strip()
        if r["exit"] == 124:
            return False, f"SUBMIT_TIMEOUT_124: {r['stderr'][:200]}"
        err_tail = (r["stderr"] or r["stdout"] or "")[-300:]
        if r["exit"] == 255 and re.search(r"Connection|timed out|reset|kex_exchange", err_tail, re.I):
            return False, f"SUBMIT_TRANSPORT_UNCERTAIN: {err_tail}"
        # 确定性远端拒绝（sbatch 报参数错、缺赝势、TITEL 不符、权限错等）
        out_tail = (r["stdout"] or "")[-200:]
        return False, f"SUBMIT_REJECTED rc={r['exit']}: {(err_tail + ' ' + out_tail).strip()[:300]}"

    def poll_jobs(self, node_name: str, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """一次 SSH 批量查询该节点全部作业（Slurm 用 squeue+sacct，Torque 用 qstat）。"""
        if not items:
            return {}
        cfg = self.node_cfg(node_name)
        scheduler = str(cfg.get("scheduler", "slurm")).lower()
        clean_items = []
        for it in items:
            raw_jid = str(it.get("job_id", ""))
            base_jid = raw_jid.split(".")[0] if "." in raw_jid and scheduler == "slurm" and raw_jid.split(".")[0].isdigit() else raw_jid
            jid = re.sub(r"[^0-9A-Za-z_]" if scheduler == "slurm" else r"[^0-9A-Za-z_.]", "", base_jid)
            clean_items.append((it["branch_id"], raw_jid, jid))
        jids_unique = sorted({c[2] for c in clean_items if c[2]})
        if not jids_unique:
            return {}

        info: dict[str, tuple[str, str]] = {}
        if scheduler == "slurm":
            id_csv = ",".join(jids_unique)
            # 用 -u "$(id -un)" 查当前用户活跃作业，避免已离队作业触发 squeue -j Invalid job id 退出码 1 而阻断 sacct
            script = (
                'SQ=$(squeue -h -o \'%i|%T\' -u "$(id -un)" 2>/dev/null) || { echo "POLL_SQUEUE_FAIL"; exit 21; }\n'
                f'SA=$(sacct -X -n -P -j "{id_csv}" --format=JobIDRaw,State,ExitCode 2>/dev/null) || {{ echo "POLL_SACCT_FAIL"; exit 22; }}\n'
                'printf "%s\\n" "$SQ" | awk -F"|" \'{if(length($1)>0) print "S|" $1 "|" $2 "|"}\'\n'
                'printf "%s\\n" "$SA" | '
                "awk -F'|' '{split($2,a,\" \"); print \"A|\" $1 \"|\" a[1] \"|\" $3}'\n"
            )
            r = self._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=script)
            if r["exit"] != 0:
                # 网络抖动查询失败：全部按 active 处理（下轮再查，绝不误判失败重投）
                return {c[0]: {"state": "POLL_UNREACHABLE", "active": True, "done": False, "failed": False} for c in clean_items}
            sq_map: dict[str, str] = {}
            sacct_map: dict[str, tuple[str, str]] = {}
            for ln in (r["stdout"] or "").splitlines():
                p = ln.strip().split("|")
                if len(p) >= 3 and p[0] == "S":
                    sq_map.setdefault(p[1], p[2])
                elif len(p) >= 4 and p[0] == "A":
                    sacct_map.setdefault(p[1], (p[2], p[3]))
            now = time.time()
            for bid, raw_jid, jid in clean_items:
                if jid in sq_map:
                    st = sq_map[jid].split()[0]
                    if st in ACTIVE_SLURM_STATES:
                        info[bid] = ("S_ACTIVE", st)
                    elif st == "COMPLETED":
                        info[bid] = ("OK", st)
                    else:
                        info[bid] = ("FAIL", st)
                    continue
                if jid in sacct_map:
                    st, ec = sacct_map[jid]
                    if st == "COMPLETED" and ec in ("0:0", "0.0", ""):
                        info[bid] = ("OK", f"{st}|{ec}")
                    elif st in ACTIVE_SLURM_STATES:
                        info[bid] = ("S_ACTIVE", st + "|")
                    else:
                        info[bid] = ("FAIL", f"{st}|{ec}")
                else:
                    # sacct 延迟未入账：若提交未满 120 秒视为仍在运行；否则按离队处理由 OUTCAR 终审
                    it_ref = next((x for x in items if x["branch_id"] == bid), {})
                    sub_ts = float(it_ref.get("submitted_ts") or now)
                    if now - sub_ts < 120:
                        info[bid] = ("S_ACTIVE", "PENDING_ACCOUNTING|")
                    else:
                        # Slurm 有记账系统：超宽限期后两边都查不到不盲目当完成，交人工判断（可选手动重下）
                        info[bid] = ("NOTFOUND", "NOT_FOUND_IN_SCHEDULER|")
            out: dict[str, dict[str, Any]] = {}
            for bid, (kind, payload) in info.items():
                st, _, ec = payload.partition("|")
                if kind == "S_ACTIVE":
                    out[bid] = {"state": st, "active": True, "done": False, "failed": False, "exit_code": ""}
                elif kind == "OK":
                    out[bid] = {"state": "COMPLETED", "active": False, "done": True, "failed": False, "exit_code": ec}
                elif kind == "NOTFOUND":
                    out[bid] = {"state": "NOT_FOUND_IN_SCHEDULER", "active": False, "done": False, "failed": True, "exit_code": ""}
                else:
                    out[bid] = {"state": st or "FAILED", "active": False, "done": False, "failed": True, "exit_code": ec}
            return out

        # Torque/PBS：qstat -f 批量查在队列的 job_state
        id_args = " ".join(shlex.quote(j) for j in jids_unique)
        script = f'for j in {id_args}; do s=$(qstat -f "$j" 2>/dev/null | awk \'/job_state =/ {{print $3; exit}}\'); echo "T|$j|${{s:-GONE}}"; done\n'
        r = self._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=script)
        if r["exit"] != 0:
            return {c[0]: {"state": "POLL_UNREACHABLE", "active": True, "done": False, "failed": False} for c in clean_items}
        tmap: dict[str, str] = {}
        for ln in (r["stdout"] or "").splitlines():
            p = ln.strip().split("|")
            if len(p) == 3 and p[0] == "T":
                tmap[p[1]] = p[2]
        out = {}
        for bid, _raw, jid in clean_items:
            st = tmap.get(jid, "GONE")
            if st in ("Q", "R", "E", "W", "T", "H"):
                out[bid] = {"state": st, "active": True, "done": False, "failed": False, "exit_code": ""}
            else:
                out[bid] = {"state": "GONE", "active": False, "done": True, "failed": False, "exit_code": ""}
        return out

    def collect_outputs(self, node_name: str, remote_dir: str, local_collected_dir: os.PathLike | str,
                        stage: str = "static") -> tuple[bool, str]:
        """下载到 .part 暂存目录，OUTCAR 非空后原子发布目录；已存在目标则拒绝覆盖。"""
        cfg = self.node_cfg(node_name)
        target = Path(local_collected_dir)
        if target.exists():
            return False, f"目标回收目录已存在，拒绝覆盖（不可变 attempt 原则）: {target}"
        staging = target.with_name(f"{target.name}.part.{uuid.uuid4().hex[:8]}")
        staging.mkdir(parents=True, exist_ok=False)
        required = ["OUTCAR"]
        optional = ["vasp.out", "CONTCAR", "OSZICAR", "INCAR", "POSCAR", "KPOINTS"]
        if stage == "dos":
            optional += ["vasprun.xml", "DOSCAR"]
        elif stage == "aimd":
            optional += ["XDATCAR"]
        elif stage == "bader":
            optional += ["ACF.dat", "BCF.dat", "AVF.dat", "bader.out", "chgsum.out", "POTCAR"]
        try:
            if stage == "neb":
                # VASP NEB 的 OUTCAR 位于 01..0N 子目录内，顶层只取控制文件与 vasp.out
                for fn in ("vasp.out", "INCAR", "POSCAR", "KPOINTS", "POTCAR"):
                    rc, _ = self._scp_download(cfg, f"{remote_dir}/{fn}", staging / fn)
                    if rc != 0:
                        (staging / fn).unlink(missing_ok=True)
                n_img = 0
                inc_local = staging / "INCAR"
                if inc_local.is_file():
                    m_im = re.search(r"\bIMAGES\s*=\s*(\d+)", inc_local.read_text(encoding="utf-8", errors="replace"))
                    if m_im:
                        n_img = int(m_im.group(1))
                n_img = max(1, n_img or 5)
                got_any = False
                for idx in range(1, n_img + 1):
                    tag = f"{idx:02d}"
                    sdir = staging / tag
                    sdir.mkdir(parents=True, exist_ok=True)
                    for fn in ("OUTCAR", "CONTCAR", "OSZICAR"):
                        rc, _ = self._scp_download(cfg, f"{remote_dir}/{tag}/{fn}", sdir / fn)
                        if rc != 0:
                            (sdir / fn).unlink(missing_ok=True)
                    if (sdir / "OUTCAR").is_file() and (sdir / "OUTCAR").stat().st_size > 0:
                        got_any = True
                if not got_any:
                    shutil.rmtree(staging, ignore_errors=True)
                    return False, "未下载到任何 NEB image 的非空 OUTCAR（01..0N）"
            else:
                for fn in required + optional:
                    rc, msg = self._scp_download(cfg, f"{remote_dir}/{fn}", staging / fn)
                    if rc != 0:
                        (staging / fn).unlink(missing_ok=True)
                outcar = staging / "OUTCAR"
                if not outcar.is_file() or outcar.stat().st_size == 0:
                    shutil.rmtree(staging, ignore_errors=True)
                    return False, "下载的 OUTCAR 不存在或为 0 字节（可能作业未完成或路径不对）"
            import json as _json
            (staging / "download_complete.json").write_text(_json.dumps({
                "files": sorted(str(p.relative_to(staging)) for p in staging.rglob("*") if p.is_file()),
                "ts": time.time(),
            }, ensure_ascii=False), encoding="utf-8")
            os.rename(staging, target)
            return True, str(target)
        except Exception as e:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            return False, f"回收异常: {e}"

    def cancel_jobs(self, node_name: str, job_ids: list[str]) -> tuple[bool, str]:
        clean = []
        for j in job_ids or []:
            s = str(j).strip()
            if re.fullmatch(r"[0-9A-Za-z_.]+", s):
                clean.append(s)
        if not clean:
            return True, "无可取消的有效作业号"
        cfg = self.node_cfg(node_name)
        cmd_name = "scancel" if str(cfg.get("scheduler", "slurm")).lower() == "slurm" else "qdel"
        remote_cmd = f"{cmd_name} " + " ".join(shlex.quote(x) for x in clean)
        r = self._run_remote(cfg, remote_cmd)
        return (r["exit"] == 0), f"{cmd_name} rc={r['exit']} {(r['stderr'] or r['stdout'] or '')[:200]}"

    def trash_remote_run(self, node_name: str, remote_run_dir: str) -> tuple[bool, str]:
        """把远端整个 run 目录用 mv 移入 <project>/_trash/<task>/（不 rm -rf，可逆可恢复）。

        安全护栏：路径必须含 /runs/ 与项目段，拒绝传入工作根目录等宽泛路径。
        """
        if "/runs/" not in remote_run_dir or "/tasks/" not in remote_run_dir:
            return False, f"拒绝移动非任务批次目录（必须含 /tasks/.../runs/）: {remote_run_dir}"
        _assert_scp_remote_dir(remote_run_dir)
        src = remote_run_dir.rstrip("/")
        before_tasks = src.split("/tasks/")[0]
        task_id = src.split("/tasks/")[1].split("/")[0]
        trash_parent = f"{before_tasks}/_trash/{task_id}"
        dest = f"{trash_parent}/{src.rsplit('/', 1)[-1]}.{int(time.time())}"
        script = "\n".join([
            "set -u",
            f"SRC={_sh_path(src)}",
            f"TP={_sh_path(trash_parent)}",
            f"DEST={_sh_path(dest)}",
            'if [ ! -d "$SRC" ]; then echo "TRASH_ABSENT_OK"; exit 0; fi',
            'mkdir -p "$TP" || { echo "TRASH_MKDIR_FAIL"; exit 5; }',
            'mv "$SRC" "$DEST" || { echo "TRASH_MV_FAIL"; exit 6; }',
            'echo "TRASHED_OK $DEST"',
            "",
        ])
        cfg = self.node_cfg(node_name)
        r = self._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=script)
        ok = r["exit"] == 0 and ("TRASHED_OK" in (r["stdout"] or "") or "TRASH_ABSENT_OK" in (r["stdout"] or ""))
        return ok, ((r["stdout"] or "") + (r["stderr"] or ""))[-300:]

    def maintain_remote_task_links(self, node_name: str, project: str, task_id: str,
                                   current_run: Optional[str] = None,
                                   latest_verified_run: Optional[str] = None) -> tuple[bool, str]:
        """在远端任务家目录维护文本 CURRENT.json 与 latest/latest_verified 软链接（best-effort）。"""
        import json as _json
        try:
            from .layout import remote_run_dir, remote_base_root
        except ImportError:  # pragma: no cover
            from matcalc.agent_core.layout import remote_run_dir, remote_base_root
        cfg = self.node_cfg(node_name)
        tdir = remote_run_dir(remote_base_root(cfg), project, task_id, None)
        cur_payload = _json.dumps({
            "current_run": current_run, "latest_verified_run": latest_verified_run,
            "updated_at": time.time(),
        }, separators=(",", ":"))
        lines = [
            "set -u",
            f"TD={_sh_path(tdir)}",
            'mkdir -p "$TD/runs" || { echo "LINK_MKDIR_FAIL"; exit 5; }',
            'TMPJ="$TD/CURRENT.json.tmp.$$"',
            f"printf '%s\\n' '{cur_payload}' > \"$TMPJ\" && mv -f \"$TMPJ\" \"$TD/CURRENT.json\"",
        ]
        if current_run:
            cur_rel = f"runs/{current_run}"
            lines.append(f'(cd "$TD" && ln -sfn {shlex.quote(cur_rel)} latest) || true')
        if latest_verified_run:
            lv_rel = f"runs/{latest_verified_run}"
            lines.append(f'(cd "$TD" && ln -sfn {shlex.quote(lv_rel)} latest_verified) || true')
        lines.append('echo "LINKS_OK"')
        r = self._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script="\n".join(lines) + "\n")
        ok = r["exit"] == 0 and "LINKS_OK" in (r["stdout"] or "")
        return ok, (r["stdout"] or r["stderr"] or "")[-200:]

    def vacuum_remote_run(self, node_name: str, remote_run_dir: str) -> tuple[bool, str]:
        """远端瘦身：仅删除已确认不在跑的运行目录下的 WAVECAR/CHGCAR 重文件，保留全部 OUTCAR/输入/日志。"""
        if "/runs/" not in remote_run_dir:
            return False, f"拒绝瘦身非运行批次目录: {remote_run_dir}"
        _assert_scp_remote_dir(remote_run_dir)
        script = "\n".join([
            "set -u",
            f"RUN={_sh_path(remote_run_dir.rstrip('/'))}",
            'if [ ! -d "$RUN" ]; then echo "VAC_ABSENT_OK"; exit 0; fi',
            'for d in "$RUN"/work/*/*; do',
            '  [ -d "$d" ] || continue',
            '  rm -f "$d/WAVECAR" "$d/CHGCAR"',
            "done",
            'echo "VAC_OK"',
            "",
        ])
        cfg = self.node_cfg(node_name)
        r = self._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=script)
        ok = r["exit"] == 0 and ("VAC_OK" in (r["stdout"] or "") or "VAC_ABSENT_OK" in (r["stdout"] or ""))
        return ok, ((r["stdout"] or "") + (r["stderr"] or ""))[-200:]

    def doctor(self, node_name: str, use_vasp6: bool = False) -> dict[str, Any]:
        """只读集群体检：不建目录、不交作业、不写账本，一次 SSH 核查通道/时钟/调度器/VASP/赝势库。"""
        try:
            from .policy import DEFAULT_QUARANTINED_VASP_NODES
            from .inputs import node_needs_ld_library
        except ImportError:  # pragma: no cover
            from matcalc.agent_core.policy import DEFAULT_QUARANTINED_VASP_NODES
            from matcalc.agent_core.inputs import node_needs_ld_library

        errors: list[str] = []
        warnings: list[str] = []
        checks: dict[str, Any] = {}
        try:
            cfg = self.node_cfg(node_name)
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False, "node": node_name, "scheduler": None, "potcar_mode": None,
                "quarantined": False, "clock_skew_seconds": None,
                "checks": {}, "errors": [f"节点配置读取失败: {e}"], "warnings": [],
            }

        scheduler = str(cfg.get("scheduler", "slurm")).lower()
        pmode = self.potcar_mode(node_name)
        vq = cfg.get("vasp_quarantined")
        quarantined = (vq is True) or (node_name in DEFAULT_QUARANTINED_VASP_NODES and vq is not False)
        if quarantined:
            warnings.append(f"节点 {node_name} 位于 VASP 批处理隔离名单（历史 SIGSEGV），提交需人工闸门确认")

        exe = (cfg.get("vasp6_exe") if use_vasp6 and cfg.get("vasp6_exe") else None) or str(cfg.get("vasp_exe") or "vasp_std")
        mpirun_cmd = (cfg.get("vasp6_mpirun") if use_vasp6 and cfg.get("vasp6_mpirun") else None) or "mpirun"
        setup = (cfg.get("vasp6_setup") if use_vasp6 and cfg.get("vasp6_setup") else None) or str(cfg.get("vasp_setup") or "")
        workroot = str(cfg.get("workroot") or "~/matcalc").rstrip("/")
        queue = str(cfg.get("queue") or "")
        remote_pot_lib = cfg.get("remote_potcar_lib") or cfg.get("local_potcar_lib")
        checks["require_ld_library"] = node_needs_ld_library(cfg)
        checks["use_vasp6"] = bool(use_vasp6)
        checks["vasp_exe"] = exe

        if pmode == "local_upload":
            try:
                loc_lib = Path(_clusters.local_potcar_lib())
                if loc_lib.is_dir():
                    cnt = sum(1 for p in loc_lib.iterdir() if p.is_dir() and (p / "POTCAR").is_file())
                    checks["local_potcar_count"] = cnt
                    checks["potcar_sample_O"] = (loc_lib / "O" / "POTCAR").is_file()
                    checks["potcar_sample_Na_pv"] = (loc_lib / "Na_pv" / "POTCAR").is_file()
                    if cnt == 0:
                        errors.append(f"本地赝势库目录为空: {loc_lib}")
                else:
                    errors.append(f"本地赝势库目录不存在: {loc_lib}")
            except Exception as e:  # noqa: BLE001
                errors.append(f"读取本地赝势库配置失败: {e}")
        elif not remote_pot_lib:
            errors.append("remote_cat 模式但 clusters.json 未配置节点 remote_potcar_lib / local_potcar_lib")

        lines = [
            "set -u",
            'echo "DOCTOR_OK=1"',
            'echo "HOSTNAME=$(hostname 2>/dev/null || true)"',
            'echo "USER=$(id -un 2>/dev/null || true)"',
            'echo "EPOCH=$(date +%s 2>/dev/null || true)"',
            f"WR={_sh_path(workroot)}",
            'if [ -d "$WR" ]; then echo "WORKROOT_EXIST=1"; DF_TARGET="$WR"; else echo "WORKROOT_EXIST=0"; DF_TARGET="$HOME"; fi',
            'echo "DF_AVAIL=$(df -h "$DF_TARGET" 2>/dev/null | awk \'NR==2 {print $4}\')"',
            # Intel oneAPI setvars.sh / module 脚本会引用未定义变量，必须在 set +u 下加载，否则 bash 直接中止
            "set +u",
            "{",
        ]
        if setup:
            lines.append(f"  {setup}")
        lines += [
            "} >/dev/null 2>&1 || true",
            "set -u",
            f"VEXE={_sh_path(exe)}",
            'if [ -x "$VEXE" ] || command -v "$VEXE" >/dev/null 2>&1; then echo "VASP_OK=1"; else echo "VASP_OK=0"; fi',
            f"MCMD={_sh_path(mpirun_cmd)}",
            'if [ -x "$MCMD" ] || command -v "$MCMD" >/dev/null 2>&1; then echo "MPIRUN_OK=1"; else echo "MPIRUN_OK=0"; fi',
        ]
        if pmode == "remote_cat" and remote_pot_lib:
            lines += [
                f"PLIB={_sh_path(str(remote_pot_lib))}",
                'if [ -d "$PLIB" ]; then',
                '  echo "POTCAR_LIB_EXIST=1"',
                '  PCNT=$(find "$PLIB" -maxdepth 2 -name POTCAR -type f 2>/dev/null | wc -l | tr -d "[:space:]")',
                '  echo "POTCAR_COUNT=$PCNT"',
                '  [ -s "$PLIB/O/POTCAR" ] && echo "POTCAR_SAMPLE_O=1" || echo "POTCAR_SAMPLE_O=0"',
                '  [ -s "$PLIB/Na_pv/POTCAR" ] && echo "POTCAR_SAMPLE_NA_PV=1" || echo "POTCAR_SAMPLE_NA_PV=0"',
                "else",
                '  echo "POTCAR_LIB_EXIST=0"',
                '  echo "POTCAR_COUNT=0"',
                "fi",
            ]
        if scheduler == "slurm":
            lines += [
                'if squeue -h -o \'%i|%T\' -u "$(id -un)" >/dev/null 2>&1; then echo "SQUEUE_OK=1"; else echo "SQUEUE_OK=0"; fi',
                'if sacct -X -n -P -j 0 --format=JobIDRaw,State,ExitCode >/dev/null 2>&1; then echo "SACCT_OK=1"; else echo "SACCT_OK=0"; fi',
            ]
            if queue:
                lines.append(f"echo \"SINFO_SUMMARY=$(sinfo -h -p {shlex.quote(queue)} -o '%P %a %t %C' 2>/dev/null | head -n 5 | tr '\\n' ';')\"")
        else:
            lines += [
                'if qstat -B >/dev/null 2>&1 || qstat >/dev/null 2>&1; then echo "QSTAT_OK=1"; else echo "QSTAT_OK=0"; fi',
                'echo "MEM_AVAIL_GB=$(free -g 2>/dev/null | awk \'/^Mem:/ {print $7}\')"',
            ]

        local_now = time.time()
        r = self._run_remote(cfg, r"tr -d '\r' | bash -s", timeout=30, stdin_script="\n".join(lines) + "\n")
        if r["exit"] != 0:
            errors.append(f"SSH 远端执行失败 (exit={r['exit']}): {(r['stderr'] or r['stdout'] or '')[:240]}")
            return {
                "ok": False, "node": node_name, "scheduler": scheduler, "potcar_mode": pmode,
                "quarantined": quarantined, "clock_skew_seconds": None,
                "checks": checks, "errors": errors, "warnings": warnings,
            }

        kv: dict[str, str] = {}
        for raw_ln in (r["stdout"] or "").splitlines():
            if "=" in raw_ln:
                k, _, v = raw_ln.strip().partition("=")
                if k:
                    kv[k] = v

        if kv.get("DOCTOR_OK") != "1":
            errors.append("远端未回传 DOCTOR_OK=1（疑似 base64/bash 通道异常或被登录脚本截断）")

        checks["hostname"] = kv.get("HOSTNAME")
        checks["user"] = kv.get("USER")
        checks["workroot_exist"] = kv.get("WORKROOT_EXIST") == "1"
        checks["df_avail"] = kv.get("DF_AVAIL")
        checks["vasp_ok"] = kv.get("VASP_OK") == "1"
        checks["mpirun_ok"] = kv.get("MPIRUN_OK") == "1"

        skew: Optional[float] = None
        if kv.get("EPOCH") and kv["EPOCH"].isdigit():
            skew = round(float(int(kv["EPOCH"])) - local_now, 1)
            if abs(skew) > 60:
                warnings.append(f"远端与本机时钟偏差 {skew:+.0f}s（tar 解包须用 -m 忽略 mtime）")

        if not checks["vasp_ok"]:
            errors.append(f"远端未找到可执行 VASP: {exe}")
        if not checks["mpirun_ok"]:
            errors.append(f"远端未找到可执行 mpirun: {mpirun_cmd}")
        if not checks["workroot_exist"]:
            warnings.append(f"远端工作根目录尚未创建（首次提交时会自动 mkdir -p）: {workroot}")

        if pmode == "remote_cat" and remote_pot_lib:
            checks["potcar_lib_exist"] = kv.get("POTCAR_LIB_EXIST") == "1"
            checks["potcar_count"] = int(kv["POTCAR_COUNT"]) if (kv.get("POTCAR_COUNT") or "").isdigit() else 0
            checks["potcar_sample_O"] = kv.get("POTCAR_SAMPLE_O") == "1"
            checks["potcar_sample_Na_pv"] = kv.get("POTCAR_SAMPLE_NA_PV") == "1"
            if not checks["potcar_lib_exist"] or checks["potcar_count"] == 0:
                errors.append(f"远端 POTCAR 库不可用或为空: {remote_pot_lib}")

        if scheduler == "slurm":
            checks["squeue_ok"] = kv.get("SQUEUE_OK") == "1"
            checks["sacct_ok"] = kv.get("SACCT_OK") == "1"
            checks["sinfo_summary"] = kv.get("SINFO_SUMMARY", "")
            if not checks["squeue_ok"]:
                errors.append("Slurm squeue 查询失败")
            if not checks["sacct_ok"]:
                errors.append("Slurm sacct 记账查询失败（无法可靠认领已离队作业）")
        else:
            checks["qstat_ok"] = kv.get("QSTAT_OK") == "1"
            if (kv.get("MEM_AVAIL_GB") or "").isdigit():
                checks["mem_avail_gb"] = int(kv["MEM_AVAIL_GB"])
                if checks["mem_avail_gb"] < 40:
                    warnings.append(f"节点可用内存仅 {checks['mem_avail_gb']} GB，注意控制并发作业数")
            if not checks["qstat_ok"]:
                errors.append("Torque/PBS qstat 查询失败")

        return {
            "ok": not errors, "node": node_name, "scheduler": scheduler, "potcar_mode": pmode,
            "quarantined": quarantined, "clock_skew_seconds": skew,
            "checks": checks, "errors": errors, "warnings": warnings,
        }

    def list_configured_nodes(self) -> tuple[list[str], Optional[str]]:
        """只读列出 clusters.json 中配置的节点别名与默认节点（不返回 host/ssh_key 等敏感连接字段）。"""
        cfg = _clusters.load_clusters()
        nodes = sorted((cfg.get("nodes") or {}).keys())
        return nodes, cfg.get("default_node")

    def doctor_all(self, nodes: Optional[list[str]] = None, use_vasp6: bool = False) -> dict[str, Any]:
        """只读多集群联合体检：逐节点执行 doctor 并汇总可用、隔离与异常节点及推荐路由。"""
        try:
            cfg_nodes, default_node = self.list_configured_nodes()
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False, "any_healthy": False, "default_node": None,
                "total_nodes": 0, "healthy_nodes": [], "quarantined_ok_nodes": [],
                "failed_nodes": [], "recommended_node": None, "nodes": {},
                "error": f"clusters.json 读取失败: {e}",
            }
        targets = [str(n) for n in nodes] if nodes else cfg_nodes
        per_node: dict[str, dict[str, Any]] = {}
        healthy: list[str] = []
        quarantined_ok: list[str] = []
        failed: list[str] = []
        for n in targets:
            res = self.doctor(n, use_vasp6=use_vasp6)
            per_node[n] = res
            if res.get("ok"):
                if res.get("quarantined"):
                    quarantined_ok.append(n)
                else:
                    healthy.append(n)
            else:
                failed.append(n)
        rec_node: Optional[str] = None
        if default_node and default_node in healthy:
            rec_node = default_node
        elif healthy:
            rec_node = healthy[0]
        elif default_node and default_node in quarantined_ok:
            rec_node = default_node
        elif quarantined_ok:
            rec_node = quarantined_ok[0]
        return {
            "ok": (len(failed) == 0 and (len(healthy) + len(quarantined_ok)) > 0),
            "any_healthy": (len(healthy) + len(quarantined_ok)) > 0,
            "default_node": default_node,
            "total_nodes": len(targets),
            "healthy_nodes": healthy,
            "quarantined_ok_nodes": quarantined_ok,
            "failed_nodes": failed,
            "recommended_node": rec_node,
            "nodes": per_node,
        }


# ═══════════════════════ 离线仿真后端 ═══════════════════════

class SimulatedBackend:
    """离线集群仿真：模拟远端文件系统、调度器状态机与 VASP OUTCAR（全部输出标记 simulated=True）。

    behaviors: {branch_id: [第1个attempt结局, 第2个attempt结局, ...]}，结局可取：
      "ok" / "scf_fail" / "ionic_fail" / "u_corrupt" / "crash" / "oom" / "timeout" / "single_core"
      或 dict，如 {"kind": "ok", "mag_offset": 2.5, "finish_polls": 1}。
    """
    is_simulated = True

    def __init__(self, node_cfg: Optional[dict[str, Any]] = None,
                 behaviors: Optional[dict[str, Any]] = None,
                 energy_table: Optional[dict[str, Any]] = None,
                 potcar_mode: str = "local_upload",
                 timeout_once_dirs: Optional[set[str]] = None,
                 node_cfgs: Optional[dict[str, dict[str, Any]]] = None,
                 potcar_modes: Optional[dict[str, str]] = None):
        self._node_cfg = node_cfg or {
            "scheduler": "slurm", "queue": "simq", "max_ppn": 48,
            "vasp_exe": "vasp_std", "vasp_setup": "module load vasp",
            "workroot": "/sim/home", "notes": [],
        }
        self._node_cfgs: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (node_cfgs or {}).items()
        }
        self.behaviors = behaviors or {}
        self.energy_table = energy_table or {}
        self._potcar_mode = potcar_mode
        self._potcar_modes: dict[str, str] = dict(potcar_modes or {})
        self.remote_fs: dict[str, dict[str, bytes]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.jobs_by_dir: dict[str, str] = {}
        self.submit_calls = 0
        self.actual_sbatch_count = 0
        self.poll_calls = 0
        self.cancel_calls = 0
        self.submissions_by_node: dict[str, list[str]] = {}
        self.polls_by_node: dict[str, int] = {}
        self.cancels_by_node: dict[str, list[str]] = {}
        self.trashed_remote_dirs: list[str] = []
        self.vacuumed_remote_dirs: list[str] = []
        self.trashed_by_node: dict[str, list[str]] = {}
        self.vacuumed_by_node: dict[str, list[str]] = {}
        self._seq = 0
        self.timeout_once_dirs = set(timeout_once_dirs or set())
        self.timeout_seen: set[str] = set()
        self.submitted_remote_dirs: list[str] = []
        self._aimd_frame_cursor: dict[str, int] = {}
        self._aimd_init_state: dict[str, Any] = {}

    def script_name(self, node_cfg: dict[str, Any]) -> str:
        return _job_script_name(node_cfg)

    def node_cfg(self, node_name: str) -> dict[str, Any]:
        if node_name in self._node_cfgs:
            base = dict(self._node_cfg)
            base.update(self._node_cfgs[node_name])
            return base
        return dict(self._node_cfg)

    def potcar_mode(self, node_name: str) -> str:
        if node_name in self._potcar_modes:
            return self._potcar_modes[node_name]
        cfg = self._node_cfgs.get(node_name)
        if cfg and cfg.get("potcar_mode"):
            return str(cfg["potcar_mode"])
        return self._potcar_mode

    def ensure_local_potcar(self, input_dir: os.PathLike | str,
                            contract: ProtocolContract, species_order: list[str]) -> tuple[bool, str]:
        d = Path(input_dir)
        lines = [f"TITEL  = PAW_PBE {contract.potcar_for(el)} SIMULATED_PLACEHOLDER" for el in species_order]
        (d / "POTCAR").write_text("# SIMULATED POTCAR PLACEHOLDER - NEVER USE FOR REAL VASP\n" + "\n".join(lines) + "\n",
                                  encoding="utf-8")
        return True, "simulated"

    def upload_inputs(self, node_name: str, input_dir: os.PathLike | str,
                      remote_attempt_dir: str, script_name: str) -> tuple[bool, str]:
        d = Path(input_dir)
        snap: dict[str, bytes] = {}
        for p in d.rglob("*"):
            if p.is_file():
                snap[p.relative_to(d).as_posix()] = p.read_bytes()
        self.remote_fs.setdefault(remote_attempt_dir, {}).update(snap)
        return True, "ok"

    def _outcome_for(self, branch_id: str, attempt: int) -> dict[str, Any]:
        seq = self.behaviors.get(branch_id)
        if not seq:
            return {"kind": "ok"}
        if isinstance(seq, (str, dict)):
            seq = [seq]
        item = seq[min(max(0, int(attempt) - 1), len(seq) - 1)]
        return {"kind": item} if isinstance(item, str) else dict(item)

    def submit_job(self, node_name: str, remote_attempt_dir: str, script_name: str,
                   job_name: str, species_variants: list[str], potcar_mode: str,
                   meta: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
        self.submit_calls += 1
        self.submitted_remote_dirs.append(remote_attempt_dir)
        rfs = self.remote_fs.setdefault(remote_attempt_dir, {})
        if potcar_mode == "remote_cat":
            plines = [f"TITEL  = PAW_PBE {v} SIMULATED" for v in species_variants]
            rfs["POTCAR"] = ("\n".join(plines) + "\n").encode("utf-8")

        # 幂等认领：已有 .job_id 绝不重复 sbatch
        if ".job_id" in rfs:
            return True, rfs[".job_id"].decode("utf-8").strip()

        # 模拟“远端 sbatch 成功但本地 SSH 响应超时”的崩溃窗口
        if remote_attempt_dir in self.timeout_once_dirs and remote_attempt_dir not in self.timeout_seen:
            self.timeout_seen.add(remote_attempt_dir)
            self._seq += 1
            jid = f"{10000 + self._seq}.sim"
            self._register_job(jid, node_name, remote_attempt_dir, job_name, script_name, meta or {})
            rfs[".job_id"] = (jid + "\n").encode("utf-8")
            self.submissions_by_node.setdefault(node_name, []).append(str((meta or {}).get("branch_id", "unknown")))
            return False, "SUBMIT_TIMEOUT_124: simulated dropped response after sbatch accepted"

        self._seq += 1
        jid = f"{10000 + self._seq}.sim"
        self._register_job(jid, node_name, remote_attempt_dir, job_name, script_name, meta or {})
        rfs[".job_id"] = (jid + "\n").encode("utf-8")
        self.actual_sbatch_count += 1
        self.submissions_by_node.setdefault(node_name, []).append(str((meta or {}).get("branch_id", "unknown")))
        return True, jid

    def _register_job(self, jid: str, node_name: str, remote_dir: str, job_name: str, script_name: str,
                      meta: dict[str, Any]) -> None:
        self.jobs[jid] = {
            "job_id": jid, "node": node_name, "job_name": job_name, "remote_dir": remote_dir,
            "branch_id": meta.get("branch_id", "unknown"), "stage": meta.get("stage", "relax"),
            "attempt": int(meta.get("attempt", 1)), "ppn": int(meta.get("ppn", 16)),
            "contract_dict": meta.get("contract") or ProtocolContract().to_dict(),
            "polls": 0, "script_name": script_name,
        }
        self.jobs_by_dir[f"{node_name}:{remote_dir}"] = jid
        self.jobs_by_dir[remote_dir] = jid

    def poll_jobs(self, node_name: str, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        self.poll_calls += 1
        self.polls_by_node[node_name] = self.polls_by_node.get(node_name, 0) + 1
        out: dict[str, dict[str, Any]] = {}
        for it in items:
            bid = it["branch_id"]
            jid = str(it.get("job_id", ""))
            job = self.jobs.get(jid)
            if not job or (job.get("node") and job["node"] != node_name):
                out[bid] = {"state": "MISSING", "active": False, "done": False, "failed": True, "exit_code": "1:0"}
                continue
            job["polls"] += 1
            if job.get("cancelled"):
                out[bid] = {"state": "CANCELLED", "active": False, "done": False, "failed": True, "exit_code": "0:15"}
                continue
            outcome = self._outcome_for(job["branch_id"], job["attempt"])
            job["outcome"] = outcome
            finish_polls = int(outcome.get("finish_polls", 1))
            if job["polls"] < finish_polls:
                out[bid] = {"state": "RUNNING", "active": True, "done": False, "failed": False, "exit_code": ""}
                continue
            kind = outcome.get("kind", "ok")
            if kind in ("oom", "timeout", "slurm_failed"):
                st_map = {"oom": "OUT_OF_MEMORY", "timeout": "TIMEOUT", "slurm_failed": "FAILED"}
                out[bid] = {"state": st_map[kind], "active": False, "done": False, "failed": True, "exit_code": "1:0"}
            else:
                out[bid] = {"state": "COMPLETED", "active": False, "done": True, "failed": False, "exit_code": "0:0"}
        return out

    def collect_outputs(self, node_name: str, remote_dir: str, local_collected_dir: os.PathLike | str,
                        stage: str = "static") -> tuple[bool, str]:
        target = Path(local_collected_dir)
        if target.exists():
            return False, f"目标回收目录已存在: {target}"
        jid = self.jobs_by_dir.get(f"{node_name}:{remote_dir}") or self.jobs_by_dir.get(remote_dir)
        if not jid:
            return False, f"仿真远端目录无作业: {node_name}:{remote_dir}"
        job = self.jobs[jid]
        if job.get("node") and job["node"] != node_name:
            return False, f"节点不匹配: 作业位于 {job['node']}，请求从 {node_name} 回收"
        rfs = self.remote_fs[remote_dir]
        outcar_text = _synth_outcar(job, rfs, self.energy_table, self.behaviors)
        staging = target.with_name(f"{target.name}.part.{uuid.uuid4().hex[:8]}")
        staging.mkdir(parents=True, exist_ok=False)
        try:
            (staging / "OUTCAR").write_text(outcar_text, encoding="utf-8", newline="\n")
            (staging / "vasp.out").write_text(f" running {job['ppn']} mpi-ranks\n(SIMULATED)\n", encoding="utf-8")
            (staging / "OSZICAR").write_text("SIMULATED\n", encoding="utf-8")
            for fn in ("INCAR", "POSCAR", "KPOINTS"):
                if fn in rfs:
                    (staging / fn).write_bytes(rfs[fn])
            if int(job.get("attempt", 1)) >= 1 and job["stage"] in ("relax", "aimd"):
                pos = (rfs.get("POSCAR") or b"").decode("utf-8", "replace")
                cc_txt = _perturbed_contcar(pos, job["branch_id"])
                outcome_cc = job.get("outcome") or {}
                if job["stage"] == "aimd" and outcome_cc.get("with_velocities"):
                    cc_lines = [ln.strip() for ln in cc_txt.splitlines() if ln.strip()]
                    nat_cc = sum(int(x) for x in cc_lines[6].split()) if len(cc_lines) >= 7 else 2
                    vel_blk = "\n" + "\n".join(
                        f"  {0.001*(k+1):.8f}  {-0.0005*(k+1):.8f}  {0.0008*(k+1):.8f}"
                        for k in range(nat_cc)
                    ) + "\n"
                    cc_txt = cc_txt.rstrip("\n") + "\n" + vel_blk
                (staging / "CONTCAR").write_text(cc_txt, encoding="utf-8")
            if job["stage"] == "aimd" or stage == "aimd":
                outcome = job.get("outcome") or {}
                inc_txt = (rfs.get("INCAR") or b"").decode("utf-8", "replace")
                inc_kv = parse_incar(inc_txt)
                nsw_in = int(float(inc_kv.get("NSW", "10").split()[0]))
                n_md = int(outcome.get("md_steps_done", nsw_in))
                t_md = float(outcome.get("md_temp_K", float(inc_kv.get("TEBEG", "300"))))
                potim_fs = float(inc_kv.get("POTIM", "1.0").split()[0])
                osz_lines = [f"  {i} T=  {t_md:6.1f} E= -28.00000 F= -28.00000 E0= -28.00000 EK= 0.10" for i in range(1, n_md + 1)]
                (staging / "OSZICAR").write_text("\n".join(osz_lines) + "\n", encoding="utf-8")
                pos_str = (rfs.get("POSCAR") or b"").decode("utf-8", "replace")
                pos_lines = pos_str.splitlines()
                hdr = "\n".join(pos_lines[:7]) + "\n"
                nat = sum(int(x) for x in pos_lines[6].split()) if len(pos_lines) >= 7 else 2
                if outcome.get("diff_D_A2_ps") is not None:
                    import math as _math
                    import numpy as _np
                    from pymatgen.io.vasp import Poscar as _Poscar
                    d_target = float(outcome["diff_D_A2_ps"])
                    dim_d = int(outcome.get("diff_dim", 3))
                    bid_key = job["branch_id"]
                    if bid_key not in self._aimd_init_state:
                        p_obj = _Poscar.from_str(pos_str)
                        st_obj = p_obj.structure
                        lat_mat = _np.asarray(st_obj.lattice.matrix, dtype=float)
                        lat_inv = _np.linalg.inv(lat_mat)
                        f0 = _np.asarray(st_obj.frac_coords, dtype=float)
                        labs = [s.specie.symbol for s in st_obj]
                        self._aimd_init_state[bid_key] = (f0, lat_inv, labs)
                    f0, lat_inv, labs = self._aimd_init_state[bid_key]
                    mob_sp = str(outcome.get("diff_species") or labs[0])
                    dt_ps = potim_fs / 1000.0
                    g0 = self._aimd_frame_cursor.get(bid_key, 0)
                    frame_chunks: list[str] = []
                    for step_idx in range(n_md):
                        g = g0 + step_idx
                        r_mag = _math.sqrt(max(0.0, 2.0 * dim_d * d_target * (g * dt_ps)))
                        fc_now = f0.copy()
                        for a_idx, el_s in enumerate(labs):
                            if el_s == mob_sp:
                                if dim_d == 1:
                                    u_vec = _np.array([1.0 if a_idx % 2 == 0 else -1.0, 0.0, 0.0])
                                elif dim_d == 2:
                                    ang = 2.0 * _math.pi * (a_idx + 1) / max(1, len(labs))
                                    u_vec = _np.array([_math.cos(ang), _math.sin(ang), 0.0])
                                else:
                                    v_raw = _np.array([1.0 + (a_idx % 3) * 0.3, 0.7 - (a_idx % 2) * 1.4, 0.5 + (a_idx % 4) * 0.25])
                                    u_vec = v_raw / float(_np.linalg.norm(v_raw))
                                df = (r_mag * u_vec) @ lat_inv
                                fc_now[a_idx] = (f0[a_idx] + df) % 1.0
                        c_blk = "\n".join(f"  {row[0]:.8f}  {row[1]:.8f}  {row[2]:.8f}" for row in fc_now) + "\n"
                        frame_chunks.append(f"Direct configuration= {step_idx + 1}\n{c_blk}")
                    self._aimd_frame_cursor[bid_key] = g0 + n_md
                    (staging / "XDATCAR").write_text(hdr + "".join(frame_chunks), encoding="utf-8")
                else:
                    coord_blk = "\n".join("  0.00000000  0.00000000  0.00000000" for _ in range(nat)) + "\n"
                    frames = "".join(f"Direct configuration= {i}\n{coord_blk}" for i in range(1, n_md + 1))
                    (staging / "XDATCAR").write_text(hdr + frames, encoding="utf-8")
            if job["stage"] == "dos" or stage == "dos":
                import json as _json
                outcome = job.get("outcome") or {}
                (staging / "DOSCAR").write_text("  2  2  1  0\n  1.0 1.0 1.0 1.0 0.5\n  1.0E-16\n  CAR\n  SIMULATED DOSCAR\n", encoding="utf-8")
                dmeta = {}
                if outcome.get("dos_gap_eV") is not None:
                    dmeta["band_gap_eV"] = float(outcome["dos_gap_eV"])
                if outcome.get("efermi_eV") is not None:
                    dmeta["efermi_eV"] = float(outcome["efermi_eV"])
                if dmeta:
                    (staging / "dos_meta.json").write_text(_json.dumps(dmeta), encoding="utf-8")
            if job["stage"] == "bader" or stage == "bader":
                pos_txt = (rfs.get("POSCAR") or b"").decode("utf-8", "replace")
                plines = [ln.strip() for ln in pos_txt.splitlines() if ln.strip()]
                sp_ord = plines[5].split() if len(plines) >= 7 else ["Na", "Cl"]
                cnts = [int(x) for x in plines[6].split()] if len(plines) >= 7 else [1, 1]
                z_defaults = {"Na": 7.0, "Li": 3.0, "Cl": 7.0, "O": 6.0, "F": 7.0, "Mn": 13.0, "Fe": 14.0, "Cu": 11.0, "H": 1.0}
                pot_lines = []
                for el in sp_ord:
                    zv = z_defaults.get(el, 6.0)
                    pot_lines += [f"  TITEL  = PAW_PBE {el} SIMULATED", f"  POMASS = 20.0; ZVAL = {zv:.3f}"]
                (staging / "POTCAR").write_text("\n".join(pot_lines) + "\n", encoding="utf-8")
                # 构造电荷守恒的合成 ACF.dat（阳离子失 0.8e、阴离子平摊得电子）
                an_set = {"O", "F", "Cl", "S", "N"}
                expanded = [el for el, c in zip(sp_ord, cnts) for _ in range(c)]
                n_an = sum(1 for el in expanded if el in an_set)
                n_cat = len(expanded) - n_an
                dq_cat = 0.8 if (n_cat > 0 and n_an > 0) else 0.0
                dq_an = -(dq_cat * n_cat / n_an) if n_an > 0 else 0.0
                acf_lines = [
                    "    #         X           Y           Z        CHARGE     MIN DIST   ATOMIC VOL",
                    " --------------------------------------------------------------------------------",
                ]
                tot_q = 0.0
                for idx, el in enumerate(expanded, start=1):
                    zv = z_defaults.get(el, 6.0)
                    q = zv - (dq_an if el in an_set else dq_cat)
                    tot_q += q
                    acf_lines.append(f"  {idx:4d}    {idx*0.5:8.4f}    0.0000    0.0000    {q:10.4f}     1.2000    12.5000")
                acf_lines += [
                    " --------------------------------------------------------------------------------",
                    "  VACUUM CHARGE:               0.0000",
                    "  VACUUM VOLUME:               0.0000",
                    f"  NUMBER OF ELECTRONS:        {tot_q:.4f}",
                ]
                (staging / "ACF.dat").write_text("\n".join(acf_lines) + "\n", encoding="utf-8")
            if job["stage"] == "neb" or stage == "neb":
                outcome = job.get("outcome") or {}
                inc_txt = (rfs.get("INCAR") or b"").decode("utf-8", "replace")
                inc_kv = parse_incar(inc_txt)
                n_img = max(1, int(float(inc_kv.get("IMAGES", "3").split()[0])))
                barrier = float(outcome.get("neb_barrier_eV", 0.55))
                e_base = float(self.energy_table.get(job["branch_id"], -50.0))
                per_img_ppn = max(1, int(job["ppn"]) // n_img)
                for idx in range(1, n_img + 1):
                    tag = f"{idx:02d}"
                    sdir = staging / tag
                    sdir.mkdir(parents=True, exist_ok=True)
                    frac = idx / (n_img + 1)
                    e_img = e_base + barrier * (4.0 * frac * (1.0 - frac))
                    sub_pos = rfs.get(f"{tag}/POSCAR") or rfs.get("POSCAR") or b""
                    sub_rfs = {**rfs, "POSCAR": sub_pos}
                    sub_job = {**job, "ppn": per_img_ppn}
                    sub_et = {**self.energy_table, job["branch_id"]: e_img}
                    img_outcar = _synth_outcar(sub_job, sub_rfs, sub_et, self.behaviors)
                    if outcome.get("kind") == "ionic_fail":
                        img_outcar = img_outcar.replace("0.0001 0.0001 0.0001", "0.2500 0.0000 0.0000")
                    (sdir / "OUTCAR").write_text(img_outcar, encoding="utf-8", newline="\n")
                    (sdir / "CONTCAR").write_text(_perturbed_contcar(sub_pos.decode("utf-8", "replace"), f"{job['branch_id']}_{tag}"), encoding="utf-8")
                    (sdir / "OSZICAR").write_text(f"   1 F= {e_img:.6f} E0= {e_img:.6f}\n", encoding="utf-8")
            (staging / "download_complete.json").write_text('{"simulated": true}', encoding="utf-8")
            os.rename(staging, target)
            return True, str(target)
        except Exception as e:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            return False, str(e)

    def cancel_jobs(self, node_name: str, job_ids: list[str]) -> tuple[bool, str]:
        self.cancel_calls += 1
        for jid in job_ids or []:
            self.cancels_by_node.setdefault(node_name, []).append(str(jid))
            job = self.jobs.get(str(jid))
            if job and (not job.get("node") or job["node"] == node_name):
                job["cancelled"] = True
        return True, "simulated cancelled"

    def trash_remote_run(self, node_name: str, remote_run_dir: str) -> tuple[bool, str]:
        self.trashed_remote_dirs.append(remote_run_dir)
        self.trashed_by_node.setdefault(node_name, []).append(remote_run_dir)
        prefix = remote_run_dir.rstrip("/") + "/"
        for k in list(self.remote_fs.keys()):
            if k.startswith(prefix):
                self.remote_fs[k + ".trashed"] = self.remote_fs.pop(k)
        return True, "simulated trashed"

    def vacuum_remote_run(self, node_name: str, remote_run_dir: str) -> tuple[bool, str]:
        self.vacuumed_remote_dirs.append(remote_run_dir)
        self.vacuumed_by_node.setdefault(node_name, []).append(remote_run_dir)
        prefix = remote_run_dir.rstrip("/") + "/"
        for dkey, fmap in list(self.remote_fs.items()):
            if dkey.startswith(prefix):
                fmap.pop("WAVECAR", None)
                fmap.pop("CHGCAR", None)
        return True, "simulated vacuumed"


def _perturbed_contcar(poscar_text: str, branch_id: str) -> str:
    try:
        from pymatgen.io.vasp import Poscar
        p = Poscar.from_str(poscar_text)
        st = p.structure.copy()
        for i, site in enumerate(st):
            fc = site.frac_coords.copy()
            fc[0] = (fc[0] + 0.001 * ((i % 3) + 1)) % 1.0
            site.frac_coords = fc
        try:
            from ..structures import _to_vasp5_poscar
        except ImportError:
            from matcalc.structures import _to_vasp5_poscar
        return _to_vasp5_poscar(st)
    except Exception:  # noqa: BLE001
        return poscar_text


def _synth_outcar(job: dict[str, Any], rfs: dict[str, bytes],
                  energy_table: dict[str, Any], behaviors: dict[str, Any]) -> str:
    from pymatgen.io.vasp import Poscar
    outcome = job.get("outcome") or {"kind": "ok"}
    kind = outcome.get("kind", "ok")
    pos_text = (rfs.get("POSCAR") or b"").decode("utf-8", "replace")
    st = Poscar.from_str(pos_text).structure
    species_order = [el.symbol for el in st.composition.elements]
    # 按 POSCAR 第 6 行取块序，避免 composition.elements 排序与 POSCAR 块序不同
    plines = [ln.strip() for ln in pos_text.splitlines() if ln.strip()]
    if len(plines) >= 7 and all(x.isalpha() for x in plines[5].split()):
        species_order = plines[5].split()
    comp = st.composition
    counts = [int(round(comp[el])) for el in species_order]
    natoms = sum(counts)

    contract = ProtocolContract.from_dict(job["contract_dict"])
    inc = parse_incar((rfs.get("INCAR") or b"").decode("utf-8", "replace"))
    nsw = int(float(inc.get("NSW", "200").split()[0]))

    variants = [contract.potcar_for(el) for el in species_order]
    if kind == "wrong_potcar_variant":
        variants = [v[:-3] if v.endswith("_pv") else v for v in variants]

    uu = _parse_incar_floats(inc.get("LDAUU", "")) or [float(contract.u_map.get(el, 0.0)) for el in species_order]
    if kind == "u_corrupt":
        if len(uu) >= 2:
            uu = uu[1:] + uu[:1]
        else:
            uu = [u + 2.0 for u in uu]
    uu_str = "  ".join(f"{u:.1f}" for u in uu)
    l_lines = "\n".join(f"   TITEL  = PAW_PBE {v} 06Sep2000" for v in variants)

    ismear = inc.get("ISMEAR", str(contract.ismear))
    sigma = inc.get("SIGMA", str(contract.sigma))
    encut = inc.get("ENCUT", str(contract.encut))
    ivdw = inc.get("IVDW", str(contract.ivdw or 11))
    lmaxmix = inc.get("LMAXMIX", str(contract.u_vectors(species_order)["LMAXMIX"]))

    bid = job["branch_id"]
    et = energy_table.get(bid)
    if et is None and bid.endswith("__static"):
        par_et = energy_table.get(bid[: -len("__static")])
        if isinstance(par_et, dict):
            et = par_et.get("static")
    if isinstance(et, dict):
        target_e = float(et.get(job["stage"], -100.0))
    elif et is not None:
        target_e = float(et)
    else:
        target_e = -100.0 - (sum(ord(c) for c in bid) % 97) * 0.137

    base_mag = _parse_incar_floats(inc.get("MAGMOM", ""))
    if not base_mag or len(base_mag) != natoms:
        base_mag = [3.8 if el in ("Mn", "Fe", "Co", "Ni", "Cr", "V") else 0.0 for el in species_order for _ in range(counts[species_order.index(el)])]
    m_off = float(outcome.get("mag_offset", 0.0))

    lines = [
        f" VASP.6.6.0  (SIMULATED OUTCAR - branch={bid} attempt={job['attempt']})",
        l_lines,
        f" running on {int(job['ppn'])} total cores",
        f"   ISMEAR =  {ismear} ;   SIGMA  =   {sigma}",
        f"   ENCUT  =  {float(str(encut).split()[0]):.1f} eV",
        f"   IVDW   =  {ivdw}",
        f"   LMAXMIX =  {lmaxmix}",
        " k-points           NKPTS =       13 k-points in BZ",
        f"   NSW    =   {nsw}",
    ]
    if inc.get("LDAU", "").upper() == ".TRUE." or any(abs(u) > 1e-9 for u in uu):
        lines.append(f"   LDAUU =  {uu_str}")
    n_blocks = max(1, min(nsw if nsw > 0 else 1, 6))
    scf_fail = kind == "scf_fail"
    ionic_fail = kind == "ionic_fail"
    crash = kind == "crash"
    aimd_partial = kind == "aimd_partial"
    if job.get("stage") == "aimd":
        lines.append("   IBRION =    0")

    for b in range(n_blocks):
        lines.append(f" Iteration   {b + 1}(  1)  trialset 1")
        # scf_fail 让前段收敛而最后一段不收敛（专测末段 Iteration 规则）；ionic_fail 电子全程收敛仅离子未收敛
        if not crash and not (scf_fail and b == n_blocks - 1):
            lines.append(" aborting loop because EDIFF is reached")
        else:
            lines.append(f" DAV:   60    {target_e:.8f}")
        lines += [
            " POSITION                                       TOTAL-FORCE (eV/Angst)",
            " -----------------------------------------------------------------------------------",
        ]
        for a in range(natoms):
            lines.append(f"  {a*1.0:.6f} 0.0000 0.0000   0.0001 0.0001 0.0001")
        lines += [
            " -----------------------------------------------------------------------------------",
            "    total drift:                                0.000       0.000       0.000",
            f"  free  energy   TOTEN  =      {target_e + (n_blocks - 1 - b) * 0.02:.8f} eV",
            f"  energy  without entropy=     {target_e - 0.01:.3f}  energy(sigma->0) =     {target_e:.8f}",
        ]
    if not (scf_fail or crash or ionic_fail):
        lines.append(" reached required accuracy - stopping structural energy minimisation")

    lines += [
        " magnetization (x)",
        " # of ion       s       p       d       tot",
        " ------------------------------------------",
    ]
    for a, m in enumerate(base_mag):
        mm = m + m_off
        lines.append(f" {a + 1:4d}        0.000   0.000   {mm:6.3f}   {mm:6.3f}")
    lines.append(" ---------------------------------------------------------")

    if crash:
        lines.append(" Segmentation fault (core dumped) -- SIMULATED CRASH")
    elif aimd_partial:
        lines.append(" -- SIMULATED WALLTIME INTERRUPT (NO GENERAL TIMING) --")
    else:
        lines.append(" General timing and accounting informations for this job:")
    return "\n".join(lines) + "\n"


def _parse_incar_floats(raw: str) -> list[float]:
    out: list[float] = []
    for tok in (raw or "").split():
        if "*" in tok:
            n_s, v_s = tok.split("*", 1)
            try:
                out.extend([float(v_s)] * int(float(n_s)))
            except ValueError:
                pass
        else:
            try:
                out.append(float(tok))
            except ValueError:
                pass
    return out
