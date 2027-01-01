#!/usr/bin/env python3
"""MCU2-Model-Manager integration for Tesla RootSSH.

Wraps DooperJ/MCU2-Model-Manager v0.2.0 (GPL-3.0) on a rooted Model 3 Intel
MCU2. The upstream app stays the owner of model browsing, downloads, previews,
and switching. This backend installs that release, starts/stops it, registers
its app icon, restores the factory 3D model, and controls the same runtime
Fullscreen UI switch the upstream Settings page uses.

All car writes go through the existing reverse-SSH tunnel on 127.0.0.1:2200.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
VERSION = "0.2.0"
PACKAGE_NAME = "MCU2-Model-Manager-%s.tar.gz" % VERSION
PACKAGE_SHA256 = "f066b702d8d5874c4458eb096802361344b6ef42cfae7ac42537e3e788ed45df"
HELPER_NAME = "mcu2ctl"

HOME_DIR = "/home/thirdparty/apviz-models"
RUN_DIR = "/run/thirdparty/apviz-models"
WEBAPP_DIR = "/usr/tesla/UI/assets/web-apps/tesla.apvizmodels"
STATE_JSON = HOME_DIR + "/data/state/state.json"
MODEL_PACKAGE = "/usr/tesla/UI/assets/ap_visualization.zip"


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False))


def asset_dir():
    candidates = [
        os.path.join(ROOT, "mcu2"),
        os.path.join(ROOT, "..", "assets", "mcu2"),
    ]
    for p in candidates:
        if os.path.isdir(p):
            return os.path.abspath(p)
    return os.path.abspath(candidates[0])


def q(s):
    return shlex.quote(str(s))


def _ssh_input(cmd, data, timeout=240, *, host_file=None):
    """Run ssh and feed binary stdin; used for scp-less package upload."""
    if host_file is None:
        trust = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + mcu_mod.KNOWN_HOSTS]
    else:
        # The read-only probe records the peer. The subsequent upload must match it.
        trust = ["-F", "none", "-o", "StrictHostKeyChecking=" + ("yes" if data else "accept-new"),
                 "-o", 'UserKnownHostsFile="' + host_file.as_posix() + '"',
                 "-o", "GlobalKnownHostsFile=" + mcu_mod.KNOWN_HOSTS,
                 "-o", "UpdateHostKeys=no", "-o", "ControlPath=none"]
    args = [
        mcu_mod._ssh_exe(), *trust, "-i", mcu_mod.ssh_key_path(), "-p", mcu_mod.SSH_PORT,
        "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
        mcu_mod.TARGET, cmd,
    ]
    try:
        p = subprocess.run(args, input=data, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as exc:
        # Keep package receipts already received before a post-check timeout.
        return 124, exc.stdout or b"", b"timeout"
    except Exception as exc:
        return 1, b"", str(exc).encode("utf-8", "replace")


def _sha256_local(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _parse_json(text):
    """Return the last JSON object printed by a helper, tolerating ssh banners."""
    text = (text or "").strip()
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    try:
        return json.loads(text)
    except Exception:
        return None


def _probe_raw():
    cmd = r'''
H=%(home)s
R=%(run)s
W=%(web)s
printf 'ARCH=%%s\n' "$(uname -m)"
printf 'INSTALLED=%%s\n' "$([ -f "$H/bin/apviz-modelsd" ] && echo 1 || echo 0)"
printf 'HELPER=%%s\n' "$([ -f "$H/bin/mcu2ctl" ] && echo 1 || echo 0)"
RUNNING=0
if [ -f "$R/pid" ]; then
  P=$(cat "$R/pid" 2>/dev/null)
  if [ -n "$P" ] && [ "$P" -gt 1 ] 2>/dev/null && kill -0 "$P" 2>/dev/null && \
     grep -qaE 'apviz-modelsd|keep\.sh' "/proc/$P/cmdline" 2>/dev/null; then
    RUNNING=1
  fi
fi
printf 'RUNNING=%%s\n' "$RUNNING"
printf 'REGISTERED=%%s\n' "$([ -d "$W" ] && echo 1 || echo 0)"
printf 'MODEL_MOUNTED=%%s\n' "$(awk '$2=="%(model)s"{n=1} END{print n+0}' /proc/mounts 2>/dev/null)"
printf 'MODEL_LAYERS=%%s\n' "$(awk -v t="%(model)s" '$5==t{n++} END{print n+0}' /proc/self/mountinfo 2>/dev/null)"
printf 'MODEL_MOUNT_SRC=%%s\n' "$(awk -v t="%(model)s" '$5==t{src=$4} END{print src}' /proc/self/mountinfo 2>/dev/null)"
printf 'VERSION=%%s\n' "$(cat "$H/.mcu2mm-version" 2>/dev/null)"
printf 'STATE_B64=%%s\n' "$(base64 "$H/data/state/state.json" 2>/dev/null | tr -d '\n')"
printf 'APVIZ_SVC=%%s\n' "$(sv status apviz 2>/dev/null | head -n 1)"
printf 'QTCAR_PID=%%s\n' "$(pidof QtCar 2>/dev/null | awk '{print $1}')"
''' % {
        "home": q(HOME_DIR),
        "run": q(RUN_DIR),
        "web": q(WEBAPP_DIR),
        "model": MODEL_PACKAGE,
    }
    rc, out, err = mcu_mod.ssh(cmd, timeout=30)
    if rc != 0:
        return None, (err.strip() or out.strip() or "rc=%d" % rc)
    vals = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    return vals, ""


def _run_helper(args, timeout=30):
    """Copy helper from /home to executable /run, then run it."""
    cmd = (
        "if [ -w /sys/kernel/security/xpin/enforce ]; then echo 0 > /sys/kernel/security/xpin/enforce 2>/dev/null || true; fi; "
        "mkdir -p %(run)s; "
        "if [ ! -x %(run)s/mcu2ctl ] || ! cmp -s %(home)s/bin/mcu2ctl %(run)s/mcu2ctl 2>/dev/null; then "
        "cp -f %(home)s/bin/mcu2ctl %(run)s/mcu2ctl.new && "
        "chmod 755 %(run)s/mcu2ctl.new && "
        "mv -f %(run)s/mcu2ctl.new %(run)s/mcu2ctl || exit 1; "
        "fi; "
        "%(run)s/mcu2ctl %(args)s"
    ) % {
        "run": q(RUN_DIR),
        "home": q(HOME_DIR),
        "args": args,
    }
    rc, out, err = mcu_mod.ssh(cmd, timeout=timeout)
    return rc, out, err


def _is_sr_zip_mount(mount_src):
    """区分 ap_visualization.zip 的挂载源是不是 C 区 SR 增强（而非自定义 3D 模型）。"""
    s = (mount_src or "").strip()
    if not s:
        return False
    return (s.endswith("/car-menu/ap_visualization.patch")
            or s.endswith("/car-menu/ap_visualization.new"))


def _state_from_probe(vals):
    state = {}
    b64 = vals.get("STATE_B64") or ""
    if b64:
        try:
            raw = base64.b64decode(b64)
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict):
                state = obj
        except Exception:
            state = {}
    return state


def _status_dict():
    if not mcu_mod.tunnel_up():
        return {"ok": False, "tunnel": False, "msg": "SSH 隧道未连通：先到 ① 页完成 U 盘 Root 并启动服务。"}
    vals, err = _probe_raw()
    if vals is None:
        return {"ok": False, "tunnel": False, "msg": "读取车机状态失败：%s" % err}

    state = _state_from_probe(vals)
    installed = vals.get("INSTALLED") == "1"
    helper = vals.get("HELPER") == "1"
    running = vals.get("RUNNING") == "1"
    registered = vals.get("REGISTERED") == "1"
    raw_mounted = vals.get("MODEL_MOUNTED") == "1"
    mount_src = vals.get("MODEL_MOUNT_SRC") or ""
    sr_zip_mounted = raw_mounted and _is_sr_zip_mount(mount_src)
    mounted = raw_mounted and not sr_zip_mounted
    # 文件名或活动记录不足以认定挂载归属。清理前必须能确认唯一来源。
    model_source = (mount_src.startswith(("/thirdparty/apviz-models/", "/home/thirdparty/apviz-models/"))
                    and "/../" not in mount_src)
    clear_allowed = ((vals.get("MODEL_MOUNTED") == "0" and not mount_src and vals.get("MODEL_LAYERS") == "0")
                     or (mounted and model_source and vals.get("MODEL_LAYERS") == "1"))
    arch = vals.get("ARCH") or ""
    version = vals.get("VERSION") or ("0.2.0" if installed else "")
    fs = {"ok": False, "kind": "unknown", "state": bool(state.get("fullscreen_ui")),
          "runtime": False, "expanded": False, "message": "未安装全屏控制组件"}
    if helper:
        hrc, ho, _he = _run_helper("fullscreen status", timeout=30)
        h = _parse_json(ho)
        if h is not None:
            fs = {
                "ok": bool(h.get("ok")),
                "kind": h.get("kind") or "unsupported",
                "state": bool(state.get("fullscreen_ui")),
                "runtime": bool(h.get("runtime")),
                "expanded": bool(h.get("expanded")),
                "message": h.get("message") or "",
                "pid": h.get("pid"),
                "base": h.get("base") or "",
            }
            # A helper status is authoritative for the saved flag only if
            # state.json was not readable through the probe.
            if not state and "state" in h:
                fs["state"] = bool(h.get("state"))
        else:
            fs["message"] = (ho or _he or "helper status 无输出").strip()[-300:]

    active = state.get("active") or ""
    if installed:
        if not arch or arch != "x86_64":
            msg = "已安装，但车机架构是 %s，不是 x86_64；MCU2-Model-Manager 不应在这台车机上运行。" % (arch or "未知")
        elif not running:
            msg = "已安装 v%s，车辆模型进程当前未启动。车机重启后需重新 Root，再启动并注册图标。" % version
        elif not registered:
            msg = "已安装且进程运行中，但应用栏图标尚未注册；请点「注册到应用栏」（会重启 QtCar，停车操作）。"
        elif mounted and not mount_src and not active:
            msg = "已检测到资源覆盖，无法确认来源，已禁止清理。"
        elif mounted:
            msg = "已安装并运行，当前显示自定义模型%s。" % (("：" + active) if active else "")
        elif sr_zip_mounted:
            msg = "已安装并运行，当前显示原厂 3D 模型（ap_visualization.zip 正由 C 区 SR 增强挂载）。"
        else:
            msg = "已安装并运行，当前显示原厂 3D 模型。"
    else:
        msg = "尚未安装 MCU2-Model-Manager。仅支持 Model 3 Intel MCU2（Atom），已验证固件 2026.26.200.11 / 2025.45.32.1。"

    return {
        "ok": True,
        "tunnel": True,
        "arch": arch,
        "installed": installed,
        "helper": helper,
        "running": running,
        "registered": registered,
        "model_mounted": mounted and bool(model_source or active),
        "clear_allowed": clear_allowed,
        "sr_zip_mounted": sr_zip_mounted,
        "version": version,
        "active_model": active,
        "fullscreen_kind": fs.get("kind") or "unknown",
        "fullscreen_state": bool(fs.get("state")),
        "fullscreen_runtime": bool(fs.get("runtime")),
        "fullscreen_expanded": bool(fs.get("expanded")),
        "fullscreen_message": fs.get("message") or "",
        "fullscreen_ok": bool(fs.get("ok")),
        "state": state,
        "apviz": vals.get("APVIZ_SVC") or "",
        "qtcar_pid": vals.get("QTCAR_PID") or "",
        "msg": msg,
    }


def _fail(msg, steps=None, **extra):
    out = {"ok": False, "msg": msg, "steps": steps or []}
    out.update(extra)
    return out


def _step(steps, name, ok, detail=""):
    steps.append({"step": name, "ok": bool(ok), "detail": detail})


def _ensure_tunnel(steps):
    if not mcu_mod.tunnel_up():
        _step(steps, "检查 SSH 隧道", False, "未连通，请先到 ① 页完成 U 盘 Root")
        return False
    _step(steps, "检查 SSH 隧道", True, "127.0.0.1:2200 已连通")
    return True


def _manager_alive():
    cmd = (
        "P=$(cat %(run)s/pid 2>/dev/null); "
        "[ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null && echo __MM_ALIVE__ || true"
    ) % {"run": q(RUN_DIR)}
    rc, out, err = mcu_mod.ssh(cmd, timeout=15)
    return rc == 0 and "__MM_ALIVE__" in (out or "")


def _start_manager():
    """Run upstream start.sh; tolerate its 1 s pid check on a slow car."""
    rc, out, err = mcu_mod.ssh("sh %s/scripts/start.sh" % q(HOME_DIR), timeout=60)
    detail = (out or err).strip()[-300:]
    if rc == 0:
        return True, detail
    for _ in range(4):
        time.sleep(0.6)
        if _manager_alive():
            return True, "start.sh 返回 %d，但进程随后已启动" % rc
    return False, detail or "start.sh 返回 %d，进程未启动" % rc


def _upload(local, remote, timeout=240):
    with open(local, "rb") as fh:
        data = fh.read()
    rc, out, err = _ssh_input("mkdir -p /tmp/model-manager && cat > %s" % q(remote), data, timeout=timeout)
    if rc != 0:
        return False, (err or out).decode("utf-8", "replace")[-400:]
    return True, "%d 字节" % len(data)


def _remote_sha(remote):
    rc, out, err = mcu_mod.ssh("sha256sum %s 2>/dev/null | awk '{print $1}'" % q(remote), timeout=30)
    if rc != 0:
        return ""
    m = re.search(r"\b[0-9a-fA-F]{64}\b", out or "")
    return m.group(0).lower() if m else ""


def action_install():
    steps = []
    if not _ensure_tunnel(steps):
        return _fail("SSH 隧道未连通", steps)
    adir = asset_dir()
    pkg = os.path.join(adir, PACKAGE_NAME)
    helper = os.path.join(adir, HELPER_NAME)
    if not os.path.isfile(pkg):
        _step(steps, "检查本地安装包", False, "缺少 %s" % pkg)
        return _fail("缺少内置 MCU2-Model-Manager 安装包，请重新构建 App", steps)
    if not os.path.isfile(helper):
        _step(steps, "检查本地全屏辅助程序", False, "缺少 %s" % helper)
        return _fail("缺少内置 mcu2ctl 辅助程序，请重新构建 App", steps)
    try:
        got_sha = _sha256_local(pkg)
    except Exception as exc:
        return _fail("读取安装包失败：%s" % exc, steps)
    if got_sha != PACKAGE_SHA256:
        _step(steps, "校验本地安装包", False, "SHA-256 不符：%s" % got_sha)
        return _fail("安装包校验失败，拒绝上传", steps)
    _step(steps, "校验本地安装包", True, "SHA-256 一致（v%s）" % VERSION)

    rc, arch_out, arch_err = mcu_mod.ssh("uname -m", timeout=15)
    arch = (arch_out or "").strip().splitlines()[-1] if (arch_out or "").strip() else ""
    if rc != 0 or arch != "x86_64":
        _step(steps, "检查车机架构", False, "需要 x86_64，读到：%s" % (arch or (arch_err or "未知").strip()[-80:]))
        return _fail("目标车机不是 x86_64，MCU2-Model-Manager 仅适用于 Intel MCU2，已中止（未上传）", steps)
    _step(steps, "检查车机架构", True, "x86_64")

    remote_pkg = "/tmp/model-manager/MCU2-Model-Manager-%s.tar.gz" % VERSION
    remote_helper = "/tmp/model-manager/mcu2ctl"
    ok, detail = _upload(pkg, remote_pkg)
    _step(steps, "上传安装包", ok, detail)
    if not ok:
        return _fail("上传安装包失败", steps)
    if _remote_sha(remote_pkg) != PACKAGE_SHA256:
        _step(steps, "核对车机上的安装包", False, "远端 SHA-256 不一致")
        return _fail("上传后校验失败", steps)
    _step(steps, "核对车机上的安装包", True, "SHA-256 一致")
    ok, detail = _upload(helper, remote_helper)
    _step(steps, "上传全屏控制组件", ok, detail)
    if not ok:
        return _fail("上传全屏控制组件失败", steps)
    local_helper_sha = _sha256_local(helper)
    if _remote_sha(remote_helper) != local_helper_sha:
        _step(steps, "核对车机上的全屏控制组件", False, "远端 SHA-256 不一致")
        return _fail("全屏控制组件上传后校验失败", steps)
    _step(steps, "核对车机上的全屏控制组件", True, "SHA-256 一致")

    cmd = r'''
set -e
rm -rf /tmp/model-manager/extract
mkdir -p /tmp/model-manager/extract
cd /tmp/model-manager/extract
tar -xzf %(pkg)s
if [ -f %(home)s/scripts/stop.sh ]; then sh %(home)s/scripts/stop.sh >/dev/null 2>&1 || true; fi
sh MCU2-Model-Manager/install.sh
cp -f /tmp/model-manager/mcu2ctl %(home)s/bin/mcu2ctl
chmod 644 %(home)s/bin/mcu2ctl
printf '%(version)s\n' > %(home)s/.mcu2mm-version
rm -rf %(web)s %(run)s/mcu2ctl /tmp/model-manager 2>/dev/null || true
''' % {
        "pkg": q(remote_pkg), "home": q(HOME_DIR), "version": VERSION, "web": q(WEBAPP_DIR),
        "run": q(RUN_DIR),
    }
    rc, out, err = mcu_mod.ssh(cmd, timeout=180)
    if rc != 0:
        _step(steps, "运行上游 install.sh", False, (err or out).strip()[-500:])
        return _fail("安装失败", steps)
    _step(steps, "运行上游 install.sh", True, "安装到 %s" % HOME_DIR)
    return {
        "ok": True,
        "msg": "MCU2-Model-Manager v%s 已安装，全屏控制组件已就位。下一步点「启动应用」，再点「注册到应用栏」；模型浏览/下载/切换在车机上的「车辆模型」App 里进行。" % VERSION,
        "steps": steps,
    }


def action_start():
    steps = []
    if not _ensure_tunnel(steps):
        return _fail("SSH 隧道未连通", steps)
    installed = mcu_mod.ssh(
        "[ -f %s ] && echo __INSTALLED__" % q(HOME_DIR + "/bin/apviz-modelsd"), timeout=15)
    if installed[0] != 0 or "__INSTALLED__" not in (installed[1] or ""):
        _step(steps, "检查安装状态", False, "尚未安装 MCU2-Model-Manager")
        return _fail("尚未安装，请先点「安装 / 更新 v0.2.0」", steps)
    ok, detail = _start_manager()
    _step(steps, "启动车辆模型进程", ok, detail)
    if not ok:
        return _fail("启动失败：%s" % detail, steps)
    return {"ok": True, "msg": "车辆模型进程已启动。模型浏览、下载、切换和自定义仓库请在车机上的「车辆模型」App 里操作。", "steps": steps}


def action_stop():
    steps = []
    if not _ensure_tunnel(steps):
        return _fail("SSH 隧道未连通", steps)
    rc, out, err = mcu_mod.ssh("sh %s/scripts/stop.sh" % q(HOME_DIR), timeout=30)
    _step(steps, "停止车辆模型进程", rc == 0, (out or err).strip()[-200:])
    return {"ok": rc == 0, "msg": "车辆模型进程已停止；屏幕上的模型保持不变。" if rc == 0 else "停止失败", "steps": steps}


def action_register():
    steps = []
    if not _ensure_tunnel(steps):
        return _fail("SSH 隧道未连通", steps)
    cmd = "test -f %s/scripts/register.sh && sh %s/scripts/register.sh" % (q(HOME_DIR), q(HOME_DIR))
    rc, out, err = mcu_mod.ssh(cmd, timeout=90)
    detail = (out or err).strip()[-300:]
    _step(steps, "注册应用栏图标并等待 QtCar", rc == 0, detail)
    if rc != 0:
        return _fail("注册失败：%s" % detail, steps)
    return {"ok": True, "msg": "「车辆模型」图标已注册。期间车机屏幕黑屏约 10 秒；回到应用菜单即可打开。", "steps": steps}


def action_factory():
    steps = []
    if not _ensure_tunnel(steps):
        return _fail("SSH 隧道未连通", steps)
    st = _status_dict()
    if not st.get("ok"):
        return _fail(st.get("msg") or "读取车机状态失败", steps)
    if not st.get("installed") or not st.get("helper"):
        return _fail("尚未安装本页打包的 v%s（含 mcu2ctl 控制组件）" % VERSION, steps)
    if st.get("sr_zip_mounted") and not st.get("model_mounted"):
        return _fail(
            "当前挂载在 ap_visualization.zip 上的是 C 区 SR 增强资源包，并非自定义 3D 模型；"
            "已中止以免误卸 SR 增强（如需卸除 SR 增强请到「车机补丁 → C 区」点回滚）。",
            steps,
        )
    if not st.get("clear_allowed"):
        return _fail("挂载来源无法确认或有多层覆盖，已停止清理，保留现有资源", steps)
    was_running = bool(st.get("running"))
    if was_running:
        rc, out, err = mcu_mod.ssh("sh %s/scripts/stop.sh" % q(HOME_DIR), timeout=30)
        _step(steps, "停止车辆模型进程", rc == 0, (out or err).strip()[-200:])
        if rc != 0:
            return _fail("停止应用失败，未恢复原厂模型", steps)
    rc, out, err = _run_helper("factory", timeout=60)
    h = _parse_json(out)
    if rc != 0 or not h or not h.get("ok"):
        if was_running and rc != 124:
            mcu_mod.ssh("sh %s/scripts/start.sh" % q(HOME_DIR), timeout=60)
        _step(steps, "恢复原厂模型", False, (h or {}).get("message") or (err or out).strip()[-300:])
        if rc == 124:
            return _fail("恢复原厂模型超时：为避免和车机上仍在运行的 helper 竞争，未自动重启车辆模型进程；请等待后刷新状态。", steps)
        return _fail("恢复原厂模型失败", steps)
    _step(steps, "恢复原厂模型", True, "已卸载模型覆盖并重启 apviz")
    return {"ok": True, "msg": "已恢复原厂模型，车辆模型进程保持停止；如需再用请点「启动应用」。", "steps": steps}


def action_fullscreen(on):
    steps = []
    if not _ensure_tunnel(steps):
        return _fail("SSH 隧道未连通", steps)
    st = _status_dict()
    if not st.get("ok"):
        return _fail(st.get("msg") or "读取车机状态失败", steps)
    if not st.get("installed") or not st.get("helper"):
        return _fail("尚未安装本页打包的 v%s（含 mcu2ctl 控制组件）" % VERSION, steps)
    if st.get("fullscreen_kind") == "unsupported":
        return _fail("当前车机固件未识别到全屏 UI 开关，未修改任何内容", steps)
    if on and not st.get("registered"):
        return _fail("请先点「注册到应用栏」并等 QtCar 重启完成，再开启全屏 UI（避免图标/进程状态不同步）。", steps)
    was_running = bool(st.get("running"))
    if was_running:
        rc, out, err = mcu_mod.ssh("sh %s/scripts/stop.sh" % q(HOME_DIR), timeout=30)
        _step(steps, "暂停车辆模型进程（同步全屏状态）", rc == 0, (out or err).strip()[-200:])
        if rc != 0:
            return _fail("暂停车辆模型进程失败，未切换全屏", steps)
    rc, out, err = _run_helper("fullscreen " + ("on" if on else "off"), timeout=45)
    h = _parse_json(out)
    ok = rc == 0 and bool(h and h.get("ok"))
    detail = (h or {}).get("message") or (err or out).strip()[-300:]
    _step(steps, "切换全屏 UI（%s）" % ("开" if on else "关"), ok, detail)
    restart_ok = True
    restart_detail = ""
    timed_out = rc == 124
    if was_running and not timed_out:
        restart_ok, restart_detail = _start_manager()
        _step(steps, "恢复车辆模型进程", restart_ok, restart_detail)
    if not ok:
        if timed_out:
            return _fail("切换全屏 UI 超时：helper 可能仍短暂占用车机，未自动重启车辆模型进程。请等待几秒后刷新状态，再决定是否重试。", steps)
        return _fail("切换全屏 UI 失败：%s" % detail, steps)
    if not restart_ok:
        return _fail("全屏 UI 已切换，但恢复车辆模型进程失败：%s" % (restart_detail or "start.sh 返回非零"),
                     steps, helper=h or {})
    warn = (h or {}).get("warning") or ""
    kind = (h or {}).get("kind") or st.get("fullscreen_kind") or ""
    if on and kind == "byhand":
        msg = "已开启全屏 UI 解锁。这个固件不会自动展开，请在车机上手动拖动左侧栏展开。"
    elif on:
        msg = "全屏 UI 已开启。原生车辆模型界面会展开；挂挡行驶时自动收回左侧栏。"
    elif kind == "byhand":
        msg = "已关闭全屏 UI 解锁。这个固件没有自动收回指令；如果画面仍展开，请手动拖回左侧栏或重启 QtCar。"
    else:
        msg = "全屏 UI 已关闭，模型界面已收回并还原运行态。"
    if was_running:
        msg += "（切换时临时重启了车辆模型进程）"
    if warn:
        msg += "\n提示：" + warn
    return {"ok": True, "msg": msg, "steps": steps, "helper": h or {}}


def main():
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--install", action="store_true")
    g.add_argument("--start", action="store_true")
    g.add_argument("--stop", action="store_true")
    g.add_argument("--register", action="store_true")
    g.add_argument("--factory", action="store_true")
    g.add_argument("--fullscreen", choices=["on", "off"], default=None)
    a = p.parse_args()
    try:
        if a.status:
            emit(_status_dict())
        elif a.install:
            emit(action_install())
        elif a.start:
            emit(action_start())
        elif a.stop:
            emit(action_stop())
        elif a.register:
            emit(action_register())
        elif a.factory:
            emit(action_factory())
        elif a.fullscreen:
            emit(action_fullscreen(a.fullscreen == "on"))
    except Exception as exc:
        emit({"ok": False, "msg": "内部错误：%s" % exc})


if __name__ == "__main__":
    main()
