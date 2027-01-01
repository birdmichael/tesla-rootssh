#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""车机重启后一键恢复已安装的补丁与自定义组件（bind-mount / xpin / 标志文件全丢）。

读 /home/tesla/.trs_state.json（/home 重启保留），把记录里启用过的模块按序重放：
  0) 清理旧路径 /var/car-menu（旧版本副本与旧挂载源）
  1) B 区 库补丁组（groups 里的每个 lib 组）——先只写补丁/挂载，不重启
  2) A 区 哨兵回放（mcu 或 live）、摄像头能力全放开（webcam_full）、
     不闪灯（noflash；A 区 apply 已在共享副本上补回，只有单开它时才单跑）
  3) C 区 SR 增强（sr 门限值）
  4) 所有 QtCar 补丁写完后，统一重启本轮实际写入/挂载涉及的服务一次（不再每组重启）
  5) 重建录像标志文件 / 刷新摄像头开关（服务重启后）
  6) EAP 无模块（eap）
  7) 自定义组件（不写状态文件，按车机上是否存在自动恢复）：
     - Tailscale（/home/tailscale-kit）
     - MCU2-Model-Manager / 全屏 UI（/home/thirdparty/apviz-models）
     - AllPlay（/home/allplay-tesla）
  8) B 区 noelon（必须放在 A 区之后：避免 sleep 桩污染 /tmp/hl_run.orig 原版备份）
"""
import os
import sys
import argparse
import json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402
import car_patch  # noqa: E402
import sr_enhance  # noqa: E402
import eap_mod  # noqa: E402
import trs_state  # noqa: E402

STEP_TIMEOUT_MS = None
SERVICE_ORDER = ["qtcar-carserver", "qtcar-vehicle", "qtcar", "hermes-livestream"]


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def _flat_steps(res):
    return [{"step": s.get("step", ""), "ok": bool(s.get("ok"))} for s in (res.get("steps") or [])]


def _append_steps(steps, res):
    for s in (res.get("steps") or []):
        steps.append({"step": s.get("step", ""), "ok": bool(s.get("ok")),
                      "detail": str(s.get("detail") or "")[:200]})


def _detect_custom():
    """探测车机上已安装的自定义组件。只读，不动任何东西。"""
    cmd = (
        "if [ -f /home/tailscale-kit/bin/tailscaled ]; then echo TAILSCALE=1; else echo TAILSCALE=0; fi; "
        "if [ -f /home/allplay-tesla/.bootstrap/install.sh ] || [ -f /home/allplay-tesla/live/install.sh ] || [ -f /home/allplay-tesla/autostart.sh ]; then echo ALLPLAY=1; else echo ALLPLAY=0; fi; "
        "if [ -f /home/thirdparty/apviz-models/bin/apviz-modelsd ]; then echo MODEL=1; else echo MODEL=0; fi"
    )
    ok, out, _err = mcu_mod.ssh_ok(cmd, timeout=15)
    if not ok:
        return None
    expected = {"TAILSCALE", "ALLPLAY", "MODEL"}
    d = {}
    for line in (out or "").splitlines():
        k, sep, v = line.strip().partition("=")
        if k not in expected:
            continue
        if not sep or v not in ("0", "1") or k.lower() in d:
            return None
        d[k.lower()] = v == "1"
    return d if len(d) == len(expected) else None


def _tail(out, err, n=180):
    s = (out or err or "").strip()
    return s[-n:] if s else ""


def _ordered_services(services):
    s = set(services)
    return [x for x in SERVICE_ORDER if x in s] + sorted(s - set(SERVICE_ORDER))


def _restart_services_once(services):
    """所有补丁写入/挂载完成后，统一重启 QtCar 相关服务一次。"""
    svcs = _ordered_services(services)
    if not svcs:
        return {"ok": True, "msg": "无需重启", "steps": []}
    slist = " ".join(svcs)
    cmd = (
        "for s in %s; do sv restart $s 2>/dev/null || sv start $s 2>/dev/null; sleep 1; done; "
        "sleep 8; "
        "for s in %s; do printf 'SR %%s ' $s; sv status $s 2>/dev/null | head -1; done"
    ) % (slist, slist)
    _rc, out, err = mcu_mod.ssh(cmd, timeout=120)
    by = {}
    for line in (out or "").splitlines():
        if line.startswith("SR "):
            parts = line.split(None, 2)
            if len(parts) >= 3:
                by[parts[1]] = parts[2].strip()
    ok = True
    details = []
    for s in svcs:
        line = by.get(s, "")
        ok = ok and line.startswith("run:")
        details.append("%s=%s" % (s, line[:80] or "无状态"))
    steps = [{"step": "统一重启 QtCar 服务（仅一次）", "ok": ok, "detail": "; ".join(details)[:400]}]
    if ok and "qtcar" in svcs:
        ready, det = _wait_qtcar_ready(45)
        steps.append({"step": "等待 QtCar 显示就绪", "ok": ready, "detail": det})
        ok = ok and ready
    return {"ok": ok, "msg": "服务已统一重启并恢复" if ok else "统一重启后服务状态异常：" + "; ".join(details)[:300],
            "steps": steps}


def _post_restart_cmd(has_mcu, has_live, webcam_full):
    """拼 _restore_post_restart 的车机命令。返回 (命令段列表, {期望输出标记: 含义})。"""
    flags = []
    if has_mcu or webcam_full:
        flags.append(mcu_mod.FLAG)
    if webcam_full:
        flags.append(mcu_mod.FLAG_PHOTO)
    parts = []
    wants = []
    if flags:
        fl = " ".join(flags)
        # 标志文件写失败就短路到不了 FLAGS_OK；chown/chmod 用 || true 不短路后续开关写入
        mk = ["mkdir -p /tmp/dashcam"] + ["printf '\\n' > %s" % f for f in flags]
        parts.append(" && ".join(mk) + " && echo FLAGS_OK")
        parts.append("chown tesla:tesla %s 2>/dev/null || true" % fl)
        parts.append("chmod 770 %s 2>/dev/null || true" % fl)
        wants.append(("FLAGS_OK", "标志文件"))
    if has_mcu or webcam_full:
        parts.append("i=0; m=0; while [ $i -lt 5 ]; do "
                     "/usr/local/bin/sdv FEATURE_CamViewerServiceEnabled true >/dev/null 2>&1 && "
                     "/usr/local/bin/sdv GUI_CamViewerServiceEnabled true >/dev/null 2>&1 "
                     "&& { m=1; break; }; sleep 1; i=$((i+1)); done; echo \"MSG=$m\"")
        wants.append(("MSG=1", "sdv 持久开关"))
    if has_mcu or has_live:
        # CAM_DV 复用 mcu_mod.apply_live 的重试 + lv 回读逻辑（Debug 服务可能刚起）
        parts.append("i=0; c=0; while [ $i -lt 10 ]; do "
                     "/usr/local/bin/sdv %s true >/dev/null 2>&1; sleep 1; "
                     "v=$(/usr/local/bin/lv %s 2>/dev/null); "
                     "case \"$v\" in *true*) c=1; break;; esac; i=$((i+1)); done; "
                     "echo \"CAM=$c\"" % (mcu_mod.CAM_DV, mcu_mod.CAM_DV))
        wants.append(("CAM=1", "CAM_DV 回读"))
    return parts, wants


def _restore_post_restart(has_mcu, has_live, webcam_full):
    """服务重启后再写一次录像标志文件与摄像头 DataValue，避免被重启清理。

    - sdv（含 CAM_DV）带重试 + lv 回读校验；
    - chown/chmod 不短路后续开关写入（|| true）；
    - 各段都跑完，缺任一期望标记都算失败并指明缺哪一项。
    """
    parts, wants = _post_restart_cmd(has_mcu, has_live, webcam_full)
    if not parts:
        return {"ok": True, "msg": "无需刷新摄像头标志", "steps": []}
    cmd = "; ".join(parts + ["echo POST_OK"])
    ok, out, err = mcu_mod.ssh_ok(cmd, timeout=150)
    text = out or ""
    missing = [label for tag, label in wants if tag not in text]
    good = bool(ok and "POST_OK" in text and not missing)
    detail = _tail(out, err)
    if missing:
        detail = ("未通过：%s；" % "、".join(missing) + detail)[-200:]
    steps = [{"step": "刷新摄像头标志/开关（含重试与回读）", "ok": good, "detail": detail}]
    return {"ok": good,
            "msg": "摄像头标志文件与开关已刷新（含回读校验）" if good
                   else "刷新摄像头标志/开关失败：" + detail,
            "steps": steps}


def _wait_qtcar_ready(timeout=60):
    """等 QtCar 的 X 显示真正可用且 PID 连续 2 秒稳定，再进入模型/全屏恢复。

    - 按真实耗时（date +%s）计时，避免每次 xwininfo 变慢时 60 轮超出 ssh 超时；
    - 缺 xwininfo 时退化为 pidof QtCar + /tmp/.X11-unix/X0 socket 检测；
    - 兼容 BusyBox `timeout` 需要 `-t` 的写法，缺 timeout 时直接 xwininfo。
    """
    cmd = r'''
end=$(( $(date +%%s) + %d ))
last=""; stable=0
[ ! -f /home/tesla/.Xauthority ] || export XAUTHORITY=/home/tesla/.Xauthority
HAVE_X=0; command -v xwininfo >/dev/null 2>&1 && HAVE_X=1
TO=""
if command -v timeout >/dev/null 2>&1; then
  if timeout 1 true >/dev/null 2>&1; then TO="timeout 1";
  elif timeout -t 1 true >/dev/null 2>&1; then TO="timeout -t 1"; fi
fi
while [ "$(date +%%s)" -lt "$end" ]; do
  p=$(pidof QtCar 2>/dev/null | awk '{print $1}')
  if [ -n "$p" ] && [ "$p" = "$last" ] && [ -S /tmp/.X11-unix/X0 ]; then
    if [ "$HAVE_X" = 1 ]; then
      if DISPLAY=:0.0 $TO xwininfo -root >/dev/null 2>&1; then
        stable=$((stable+1))
      else
        stable=0
      fi
    else
      stable=$((stable+1))
    fi
  else
    stable=0
  fi
  if [ "$stable" -ge 2 ]; then echo "QTCAR_READY pid=$p"; exit 0; fi
  last=$p
  sleep 1
done
echo QTCAR_TIMEOUT
exit 1
''' % int(timeout)
    rc, out, err = mcu_mod.ssh(cmd, timeout=int(timeout) + 20)
    return (rc == 0 and "QTCAR_READY" in (out or "")), _tail(out, err)


def _restore_tailscale():
    """恢复 Tailscale：幂等（pid 已存活就不重跑 start 脚本）、显式关闭 xpin、
    bind-mount/remount 失败不再被 || true 吞掉。"""
    steps = []
    xok, xdet, _skipped = mcu_mod.xpin_off()
    steps.append({"step": "关闭 xpin（Tailscale 挂载/执行需要）", "ok": xok,
                  "detail": str(xdet)[:160]})
    if not xok:
        return {"ok": False, "msg": "关闭 xpin 失败，未恢复 Tailscale：%s" % xdet, "steps": steps}
    cmd = r'''
set -u
TS=/home/tailscale-kit
if [ ! -f "$TS/bin/tailscaled" ]; then echo TK_MISSING; exit 2; fi
mkdir -p /tmp/tailscale-kit
if ! awk '$2=="/tmp/tailscale-kit"' /proc/mounts 2>/dev/null | grep -q .; then
  if ! mount --bind "$TS" /tmp/tailscale-kit; then echo TK_MOUNT_FAIL; exit 3; fi
fi
if ! mount -o remount,bind,exec,nosuid,nodev /tmp/tailscale-kit; then
  echo TK_REMOUNT_FAIL; exit 3
fi
P=$(cat "$TS/run/tailscaled.pid" 2>/dev/null || cat /tmp/tailscale-kit/run/tailscaled.pid 2>/dev/null)
ALREADY=0
if [ -n "$P" ] && [ "$P" -gt 1 ] 2>/dev/null && kill -0 "$P" 2>/dev/null && \
   { grep -qx 'tailscaled' "/proc/$P/comm" 2>/dev/null || grep -qa 'tailscaled' "/proc/$P/cmdline" 2>/dev/null; }; then
  ALREADY=1
else
  sh /tmp/tailscale-kit/bin/start-tailscaled.sh
  P=$(cat /tmp/tailscale-kit/run/tailscaled.pid 2>/dev/null)
fi
if [ -n "$P" ] && [ "$P" -gt 1 ] 2>/dev/null && kill -0 "$P" 2>/dev/null && \
   { grep -qx 'tailscaled' "/proc/$P/comm" 2>/dev/null || grep -qa 'tailscaled' "/proc/$P/cmdline" 2>/dev/null; }; then
  if [ -d /sys/fs/cgroup/memory/system ]; then
    echo "$P" > /sys/fs/cgroup/memory/system/cgroup.procs 2>/dev/null || true
  fi
  if [ -d /sys/fs/cgroup/cpuset/low_prio_ui ]; then
    echo "$P" > /sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs 2>/dev/null || true
  fi
  echo "TK_OK pid=$P already=$ALREADY cgroup=$(grep memory /proc/$P/cgroup 2>/dev/null)"
  exit 0
fi
echo TK_FAIL
exit 1
'''
    rc, out, err = mcu_mod.ssh(cmd, timeout=80)
    ok = rc == 0 and "TK_OK" in (out or "")
    detail = _tail(out, err)
    if ok and "already=1" in (out or ""):
        msg = "Tailscale 已在运行（进程存活已确认，并已迁入 system cgroup）"
    elif ok:
        msg = "Tailscale 已启动（已迁入 system cgroup）"
    elif "TK_MOUNT_FAIL" in (out or ""):
        msg = "Tailscale 恢复失败：bind-mount /tmp/tailscale-kit 失败：" + detail
    elif "TK_REMOUNT_FAIL" in (out or ""):
        msg = "Tailscale 恢复失败：remount,bind,exec /tmp/tailscale-kit 失败：" + detail
    else:
        msg = "Tailscale 恢复失败：" + detail
    steps.append({"step": "恢复 Tailscale", "ok": ok, "detail": detail})
    return {"ok": ok, "msg": msg, "steps": steps}


def _restore_allplay():
    cmd = r'''
entry=/home/allplay-tesla/.bootstrap/install.sh
[ -f "$entry" ] || entry=/home/allplay-tesla/live/install.sh
if [ -f "$entry" ]; then
  /bin/sh "$entry" boot || exit 1
  status=$(/bin/sh /home/allplay-tesla/live/install.sh status) || exit 1
  for field in STATE=ready RUNNING=yes UPDATER=yes BUSY=no; do
    printf '%s\n' "$status" | grep -Fxq "$field" || { echo AP_NOT_READY; exit 1; }
  done
  echo AP_OK
  exit 0
fi
if [ -e /home/allplay-tesla/.transaction ] || [ -e /home/allplay-tesla/.epoch ]; then echo AP_DAMAGED; exit 1; fi
AP=/home/allplay-tesla/autostart.sh
if [ ! -f "$AP" ]; then echo AP_MISSING; exit 2; fi
alive() {
  pgrep -x allplay-rootd >/dev/null 2>&1 && pgrep -x carplay-supervi >/dev/null 2>&1
}
if alive; then echo AP_LEGACY_UNVERIFIED; exit 1; fi
if [ -w /sys/kernel/security/xpin/enforce ]; then
  echo 0 > /sys/kernel/security/xpin/enforce 2>/dev/null || true
fi
if [ -d /sys/fs/cgroup/memory/apps ]; then
  echo $$ > /sys/fs/cgroup/memory/apps/cgroup.procs 2>/dev/null || true
fi
if [ -d /sys/fs/cgroup/cpuset/low_prio_ui ]; then
  echo $$ > /sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs 2>/dev/null || true
fi
setsid /bin/sh "$AP" >> /home/allplay-tesla/autostart.log 2>&1 </dev/null &
i=0
while [ "$i" -lt 60 ]; do
  if alive; then echo AP_LEGACY_UNVERIFIED; exit 1; fi
  sleep 1
  i=$((i+1))
done
echo AP_TIMEOUT
exit 1
'''
    rc, out, err = mcu_mod.ssh(cmd, timeout=540)
    ok = rc == 0 and (out or "").strip().splitlines()[-1:] == ["AP_OK"]
    detail = _tail(out, err)
    if ok:
        msg = "AllPlay 已启动，运行和更新服务均正常"
    elif "AP_LEGACY_UNVERIFIED" in (out or ""):
        msg = "旧版 AllPlay 进程存在，无法确认服务健康，请在⑦页检查安装。"
    else:
        msg = "AllPlay 恢复失败（可能仍在等待 QtCar 显示就绪，请稍后重试）：" + detail
    return {"ok": ok, "msg": msg, "steps": [{"step": "恢复 AllPlay", "ok": ok, "detail": detail}]}


_CURRENT_STATIC_FS = False


def _restore_model():
    """等 QtCar 就绪 → 注册图标 → 启动进程 → 按 state.json 恢复全屏运行时。

    - 缺 mcu2ctl helper（用户自行安装的上游 MCU2-Model-Manager）不再硬失败：
      注册与启动照常执行，仅在全屏 UI 需要开启时跳过并明确警告；
    - 返回 qtcar_restarted=True 表示 action_register() 的 register.sh 重启过 QtCar，
      调用方据此在注册完成后再补跑 _restore_post_restart()，避免标志/开关被二次重启清掉。
    """
    import model_manager as mm
    steps = []
    warnings = []

    def _ret(ok, msg, restarted=False):
        return {"ok": ok, "msg": msg, "steps": steps, "warnings": warnings,
                "qtcar_restarted": bool(restarted)}

    ready, detail = _wait_qtcar_ready(60)
    steps.append({"step": "等待 QtCar 就绪", "ok": ready, "detail": detail})
    if not ready:
        return _ret(False, "等待 QtCar 就绪超时，未恢复车辆模型/全屏")

    st = mm._status_dict()
    if not st.get("ok"):
        steps.append({"step": "读取车辆模型状态", "ok": False, "detail": str(st.get("msg") or "")[:200]})
        return _ret(False, "读取车辆模型状态失败：" + str(st.get("msg") or ""))
    if not st.get("installed"):
        return _ret(False, "未检测到已安装的 MCU2-Model-Manager，未恢复车辆模型/全屏")

    qtcar_restarted = False

    if not st.get("registered"):
        r = mm.action_register()
        _append_steps(steps, r)
        if not r.get("ok"):
            return _ret(False, "注册「车辆模型」应用栏图标失败：" + str(r.get("msg") or ""),
                        qtcar_restarted)
        qtcar_restarted = True   # register.sh 会重启 QtCar
        ready, detail = _wait_qtcar_ready(45)
        steps.append({"step": "注册后等待 QtCar 就绪", "ok": ready, "detail": detail})
        if not ready:
            return _ret(False, "注册图标后等待 QtCar 就绪超时", qtcar_restarted)
        st = mm._status_dict()

    if not st.get("running"):
        r = mm.action_start()
        _append_steps(steps, r)
        if not r.get("ok"):
            return _ret(False, "启动车辆模型进程失败：" + str(r.get("msg") or ""),
                        qtcar_restarted)
        st = mm._status_dict()

    want_fs = bool(st.get("fullscreen_state"))
    kind = st.get("fullscreen_kind") or ""
    static_fs = bool(_CURRENT_STATIC_FS)
    if want_fs and static_fs:
        steps.append({"step": "恢复全屏 UI", "ok": True,
                      "detail": "已由 B 区全屏 UI 静态补丁接管，跳过 mcu2ctl 运行态写入"})
    elif want_fs and not st.get("fullscreen_runtime"):
        if not st.get("helper"):
            w = ("缺少 mcu2ctl 全屏控制组件（helper），已跳过全屏 UI 恢复"
                 "（应用注册与启动不受影响）")
            warnings.append(w)
            steps.append({"step": "恢复全屏 UI", "ok": True, "detail": w})
        elif kind == "unsupported":
            steps.append({"step": "恢复全屏 UI", "ok": True, "detail": "当前固件不支持全屏 UI，安全跳过"})
        else:
            r = mm.action_fullscreen(True)
            _append_steps(steps, r)
            if not r.get("ok"):
                return _ret(False, "恢复全屏 UI 失败：" + str(r.get("msg") or ""),
                            qtcar_restarted)

    st = mm._status_dict()
    want_fs = bool(st.get("fullscreen_state"))
    fs_kind = st.get("fullscreen_kind") or ""
    has_helper = bool(st.get("helper"))
    fs_ok = ((not want_fs) or static_fs or bool(st.get("fullscreen_runtime"))
             or fs_kind == "unsupported" or not has_helper)
    ok = bool(st.get("ok") and st.get("running") and st.get("registered") and fs_ok)
    if ok:
        if want_fs and not has_helper:
            msg = "车辆模型已启动并注册（缺少 mcu2ctl 全屏控制组件，已跳过全屏 UI）"
        elif want_fs and st.get("fullscreen_runtime"):
            msg = "车辆模型已启动并注册，全屏 UI 已恢复"
        elif want_fs and fs_kind == "unsupported":
            msg = "车辆模型已启动并注册（当前固件不支持全屏 UI，已跳过）"
        else:
            msg = "车辆模型已启动并注册（全屏 UI 未开启）"
    else:
        msg = "车辆模型恢复未完成：running=%s registered=%s fullscreen=%s/%s" % (
            st.get("running"), st.get("registered"), st.get("fullscreen_runtime"), want_fs)
    steps.append({"step": "校验车辆模型与全屏状态", "ok": ok,
                  "detail": "running=%s registered=%s fullscreen_runtime=%s state=%s" % (
                      st.get("running"), st.get("registered"), st.get("fullscreen_runtime"), want_fs)})
    return _ret(ok, msg, qtcar_restarted)


def restore():
    steps = []
    if not mcu_mod.tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做 U 盘 Root + 启动服务）", "steps": steps}

    st = trs_state.get(strict=True)
    if st is None:
        return {"ok": False, "msg": "恢复记录读取失败或内容损坏，已停止，未执行恢复", "steps": steps}
    custom = _detect_custom()
    if custom is None:
        return {"ok": False, "msg": "自定义组件状态读取失败或不完整，未执行恢复", "steps": steps}
    if not st and not any(custom.values()):
        return {"ok": False, "msg": "没有已安装记录（/home/tesla/.trs_state.json 不存在，也未检测到自定义组件）",
                "steps": steps}

    groups = st.get("groups") or []
    has_mcu = bool(st.get("mcu"))
    has_live = bool(st.get("live"))
    has_noelon = ("noelon" in groups) or bool(st.get("noelon"))
    warnings = []
    if has_noelon and (has_mcu or has_live):
        warn = ("冲突提示：状态同时记录了 noelon（会禁用 hermes-livestream）与 "
                "哨兵回放/实时哨兵，实时画面可能被 noelon 桩脚本挡住，建议二选一。")
        warnings.append(warn)
        steps.append({"step": "冲突检查（noelon 与实时哨兵）", "ok": True, "detail": warn})

    # 旧版本恢复记录里可能存在本版本已移除的组（如 fsd-cn 适配早期过渡版的
    # extras / media）：不能默默跳过当作「已恢复」，必须明确报告未恢复并保留原记录，
    # 让用户知道有项目没被重放（避免误以为恢复完成）。这一步放在任何清理之前：
    # 记录若全是未知组，就不该先动旧目录（可能什么都恢复不了，却已清理了旧文件）。
    unknown_groups = [gid for gid in groups
                      if gid != "noelon" and gid not in car_patch.KINDS]
    if unknown_groups:
        steps.append({"step": "识别恢复记录里的未知/已移除组", "ok": False,
                      "detail": "未恢复的旧版本记录组：" + "、".join(unknown_groups)
                                + "（本版本已无该补丁组，可能是旧版本遗留记录；未执行恢复，原记录已保留）"})

    # 是否还有可恢复的项目（已知库组 / mcu / live / webcam_full / noflash / sr / eap /
    # noelon / 自定义组件）。全部是未知/已移除组时不做任何清理与恢复。
    known_groups = [gid for gid in groups if gid in car_patch.KINDS or gid == "noelon"]
    has_restorable = bool(
        known_groups or has_mcu or has_live or has_noelon
        or st.get("webcam_full") or st.get("noflash") or st.get("sr") or st.get("eap")
        or any(custom.values()))
    if unknown_groups and not has_restorable:
        # 记录里只有本版本已移除/未知的组：什么都不会恢复 → 不动旧目录、不写任何东西
        return {"ok": False,
                "msg": "没有可恢复的项目：旧版本记录里的组本版本均已移除（%s），未做任何清理或写入，原记录已保留"
                       % "、".join(unknown_groups),
                "steps": steps, "modules": [], "warnings": warnings,
                "failed_modules": [], "skipped_modules": [],
                "unrestored_groups": unknown_groups}

    # 清理旧路径 /var/car-menu（老版本副本 + 旧挂载源），释放 /var 空间并避免挂载错位
    try:
        lg = mcu_mod.legacy_cleanup()
    except Exception as e:  # noqa: BLE001
        lg = {"ok": False, "mounts": [], "removed": False, "detail": str(e)}
    if lg.get("mounts") or lg.get("removed") or not lg.get("ok"):
        steps.append({"step": "清理旧路径 /var/car-menu", "ok": bool(lg.get("ok")),
                      "detail": (lg.get("detail") or "")[:200]})

    results = []
    modules = []        # 实际成功的模块名（失败/安全跳过的不计入）
    failed_modules = []
    skipped_modules = []
    need_services = set()

    def run_step(name, fn):
        try:
            r = fn()
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "msg": str(e)}
        failed_steps = [step.get("step", "未知步骤") for step in (r.get("steps") or [])
                        if step.get("ok") is False]
        ok = r.get("ok") is True and not failed_steps
        d = ("未完成：" + "、".join(failed_steps)) if failed_steps else (r.get("msg") or "")
        # 按实际成功写入/挂载的模块动态收集受影响服务（全跳过组不会触发重启）
        for s in (r.get("services") or []):
            if s:
                need_services.add(s)
        # 构建下整组安全跳过（例如 fsd-cn 的 summon 全部条目未适配）不算恢复失败
        if not ok and r.get("all_skipped") and not failed_steps:
            steps.append({"step": name, "ok": True, "detail": ("本构建安全跳过：" + d)[:200]})
            warnings.append("%s 在当前构建安全跳过（未写入）" % name)
            skipped_modules.append(name)
            results.append(r)
            return r
        if r.get("skipped"):
            subs = car_patch._skipped_summary(r["skipped"])
            warnings.append("%s 安全跳过 %d 项：%s" % (name, len(r["skipped"]), subs))
        if ok:
            modules.append(name)
        else:
            failed_modules.append(name)
        steps.append({"step": name, "ok": ok, "detail": d[:200]})
        results.append(r)
        return r

    # 1) B 区库补丁组（批处理：先只写/挂载，不重启，整轮统一重启一次）
    #    顺序：先 summon —— PR40 之后 drivemodes（写 FEATURE_autoshiftDREnabled）
    #    和 EAP 都要求 summon 的「配置变化不自动重启」已挂载；trs_state 记录顺序可能把
    #    drivemodes 排在 summon 前面，照单重放会被预检拦下，所以固定把 summon 提前。
    _order = sorted([g for g in groups if g != "noelon" and g in car_patch.KINDS],
                    key=lambda g: (0 if g == "summon" else 1, groups.index(g)))
    for gid in _order:
        run_step("B区 " + _title(gid), (lambda g=gid: car_patch.apply_lib(g, restart=False)))
    # 2) A 区（defer_restart 让 sdv / CAM_DV 等延后到统一重启后再写，避免服务未起误报）
    if has_mcu:
        # mcu_mod.apply() 第 9 步已经调 apply_live()，live 不用再单独跑一遍
        run_step("A区 哨兵回放",
                 lambda: mcu_mod.apply(do_restart=False, defer_restart=True))
    elif has_live:
        run_step("A区 实时哨兵", lambda: _live(do_restart=False, defer_restart=True))
    if st.get("webcam_full"):
        run_step("摄像头能力全放开",
                 lambda: mcu_mod.apply_webcam_full(do_restart=False, defer_restart=True))
    if st.get("noflash") and not has_mcu:
        # A 区 apply() 共享副本被重置时会自己补回不闪灯字节（第 4b 步），所以 mcu 在就不用单跑；
        # 单开「能力全放开」/ 只单开不闪灯时，共享副本是新建的，得单独打一次。
        run_step("不闪灯",
                 lambda: mcu_mod.apply_noflash(do_restart=False, defer_restart=True))
    if st.get("sr"):
        run_step("C区 SR 增强", lambda: sr_enhance.apply(side=int(st["sr"])))
    # 3) 统一重启一次：只重启本轮确实有模块写入/挂载的服务
    if need_services:
        run_step("统一重启 QtCar 服务", lambda: _restart_services_once(need_services))
    post_needed = has_mcu or has_live or bool(st.get("webcam_full"))
    if post_needed:
        run_step("刷新摄像头标志/开关",
                 lambda: _restore_post_restart(has_mcu, has_live, bool(st.get("webcam_full"))))
    if "fullscreen" in groups:
        run_step("展开全屏 UI", _restore_fullscreen_expand)
    if st.get("eap"):
        run_step("EAP 无模块", lambda: eap_mod.apply())

    # 4) 自定义组件：按车机上是否安装自动恢复，不要求写入 .trs_state.json
    if custom.get("tailscale"):
        run_step("自定义 Tailscale", _restore_tailscale)
    model_restarted = False
    if custom.get("model"):
        global _CURRENT_STATIC_FS
        _CURRENT_STATIC_FS = ("fullscreen" in groups)
        try:
            r = run_step("自定义 车辆模型/全屏", _restore_model)
        finally:
            _CURRENT_STATIC_FS = False
        for w in (r.get("warnings") or []):
            warnings.append(w)
        if r.get("qtcar_restarted"):
            model_restarted = True
    if custom.get("allplay"):
        run_step("自定义 AllPlay", _restore_allplay)
    # 模型注册（register.sh）会重启 QtCar：重启后标志文件/开关与全屏展开状态可能被清掉，补跑一次刷新
    if model_restarted and post_needed:
        run_step("刷新摄像头标志/开关（模型注册重启 QtCar 后）",
                 lambda: _restore_post_restart(has_mcu, has_live, bool(st.get("webcam_full"))))
    if model_restarted and "fullscreen" in groups:
        run_step("展开全屏 UI（模型注册重启 QtCar 后）", _restore_fullscreen_expand)
    # 5) noelon 必须在 A 区（mcu/live）之后：apply_live 首次会把
    #    /etc/sv/hermes-livestream/run 备份到 /tmp/hl_run.orig，noelon 先挂 sleep 桩
    #    会被当成原版备份，导致 A 区 RunSandbox 校验失败。
    if has_noelon:
        run_step("B区 禁用后台服务", lambda: car_patch.apply_noelon())

    bad = [s["step"] for s in steps if not s["ok"]]
    if unknown_groups:
        msg = ("未完全恢复：%d 个模块已恢复，但旧版本记录里有 %d 个本版本已移除的组未恢复：%s（原记录已保留）"
               % (len(modules), len(unknown_groups), "、".join(unknown_groups)))
        other_bad = [b for b in bad if b != "识别恢复记录里的未知/已移除组"]
        if other_bad:
            msg += "；失败步骤：" + "、".join(other_bad)
    else:
        msg = ("已恢复 %d 个模块" % len(modules) if not bad
               else "有 %d 个模块失败：%s" % (len(bad), ", ".join(bad)))
    if warnings:
        msg += "；" + " ".join(warnings)
    return {"ok": not bad, "steps": steps, "msg": msg,
            "modules": modules, "warnings": warnings,
            "failed_modules": failed_modules, "skipped_modules": skipped_modules,
            "unrestored_groups": unknown_groups}


def _live(do_restart=True, defer_restart=False):
    st, ok = mcu_mod.apply_live(do_restart=do_restart, defer_restart=defer_restart)
    return {"ok": ok, "steps": st, "msg": "实时哨兵已恢复" if ok else "实时哨兵恢复失败",
            "services": [mcu_mod.HERMES_SVC] if ok else []}


def _restore_fullscreen_expand():
    """B 区 fullscreen 静态补丁生效后，通知 QtCar 自动展开全屏面板。"""
    ok, detail = car_patch.set_fullscreen_cluster(True)
    return {
        "ok": True,
        "msg": ("全屏 UI 已自动展开" if ok else "全屏静态补丁已生效（当前未立即展开：%s）" % detail),
        "steps": [{"step": "展开全屏 UI（GUI_clusterStateRequest）", "ok": ok, "detail": detail}],
    }


def _title(gid):
    return car_patch.TITLES.get(gid, gid)


def _custom_status():
    """--status 时附带只读的自定义组件探测结果。"""
    if not mcu_mod.tunnel_up():
        return None
    return _detect_custom()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--restore", action="store_true")
    a = ap.parse_args()
    if a.status:
        raw = trs_state.get(strict=True)
        if raw is None:
            emit({"ok": False, "msg": "无法读取有效的恢复记录"})
            return
        st_sum = {
            "mcu": bool(raw.get("mcu")), "webcam_full": bool(raw.get("webcam_full")),
            "live": bool(raw.get("live")), "eap": bool(raw.get("eap")),
            "noflash": bool(raw.get("noflash")),
            "groups": raw.get("groups") or [], "sr": int(raw.get("sr") or 0),
        }
        custom = _custom_status()
        if custom is None:
            emit({"ok": False, "msg": "自定义组件状态读取失败或不完整"})
            return
        emit({"ok": True, "state": st_sum, "raw": raw, "custom": custom})
    elif a.restore:
        emit(restore())
    else:
        emit({"ok": False, "msg": "需要 --status / --restore 之一"})


if __name__ == "__main__":
    main()
