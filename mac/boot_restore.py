#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""车机重启后开机自动重挂补丁（fixip.sh 异步钩子，带原厂 SHA-256 校验，避免 OTA 后误挂旧副本）。

原理：
  · /home 重启保留，补丁副本仍在 /home/tesla/car-menu/，但 bind-mount 全部消失；
  · --install 在车机 /home/tesla/fixip.sh 的 EAP 自启块（或 exit 0）之前插入幂等自启块，
    通过 setsid 后台异步拉起纯 busybox sh 的 /home/tesla/car-menu/boot_restore.sh
    （不阻塞 udevd，mkdir 原子锁 + PID 锁防重入，并与 eap-keepalive.sh 协同避免竞态）；
  · 进程迁入 /sys/fs/cgroup/memory/apps 与 /sys/fs/cgroup/cpuset/low_prio_ui（cpus=0,2-3），
    彻底避开 audiod 与声卡 irq/25 独占的 CPU 1，降低音频 RT 限流触发休眠前看门狗重启的风险；
  · 重挂前安全关闭 xpin（若内核存在可写 /sys/kernel/security/xpin/enforce）；
  · 安装时采集原厂文件 SHA-256 写入 STOCK_* 常量；每次开机先比对当前 /usr 原件 SHA-256，
    不匹配（例如 OTA 换固件）即跳过该副本，绝不误挂旧补丁，也绝不无条件重启未挂载的服务；
  · remount,bind,exec 失败立即回滚 umount，绝不把 noexec 可执行库留在挂载点上；
  · SR 双文件（libApVizGodot + ap_visualization）成对校验，缺一则回滚不挂半套；
  · 仅对本轮实际新挂成功的副本重启对应服务，随后等待 QtCar 就绪、重建录像标志 / sdv 开关 /
    全屏展开、在 libUtils + summon 生效且未禁用时先停旧 keepalive 再清退避并拉起 EAP，以及自动启动 AllPlay。

子命令：
  --status / --install / --uninstall
"""
import argparse
import base64
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402

CAR_MENU = "/home/tesla/car-menu"
STATE = "/home/tesla/.trs_state.json"
BOOT_SH = CAR_MENU + "/boot_restore.sh"
BOOT_LOG = CAR_MENU + "/boot_restore.log"
BOOT_PID = "/tmp/boot_restore.pid"
BOOT_LOCK = "/tmp/boot_restore.lock"
FIXIP = "/home/tesla/fixip.sh"
EAP_DIR = "/home/thirdparty/eap-patch"
EAP_PID = "/tmp/eap-keepalive.pid"
ALLPLAY_SH = "/home/allplay-tesla/autostart.sh"
ALLPLAY_LOG = "/home/allplay-tesla/autostart.log"
HOOK_BEGIN = "# === boot-restore autostart (tesla-rootssh) ==="
HOOK_END = "# === end boot-restore autostart ==="
EAP_HOOK_BEGIN = "# === eap-keepalive autostart (tesla-rootssh) ==="

TARGETS = [
    ("libGUI", "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0",
     "/home/tesla/car-menu/libGUI.patch"),
    ("libVAPI", "/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0",
     "/home/tesla/car-menu/libVAPI.patch"),
    ("libUtils", "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0",
     "/home/tesla/car-menu/libUtils.patch"),
    ("libApVizGodot", "/usr/tesla/UI/lib/libApVizGodot.so.1.0.0",
     "/home/tesla/car-menu/libApVizGodot.patch"),
    ("ap_visualization", "/usr/tesla/UI/assets/ap_visualization.zip",
     "/home/tesla/car-menu/ap_visualization.patch"),
    ("QtCarServer", "/usr/tesla/UI/bin/QtCarServer",
     "/home/tesla/car-menu/QtCarServer.patch"),
    ("hermes_run", "/etc/sv/hermes-livestream/run",
     "/home/tesla/car-menu/hermes-livestream.run.patch"),
]


def _q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def _b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def _parse_stock_hashes(script):
    out = {}
    for m in re.finditer(r'^STOCK_([A-Za-z0-9_]+)="([0-9a-f]{64})"$', script or "", re.M):
        out[m.group(1).lower()] = m.group(2)
    return out


def collect_stock_hashes():
    """采集各目标原厂文件 SHA-256；若目标已挂载，则沿用旧 boot_restore.sh 里缓存的 STOCK_*。"""
    ok, out, err = mcu_mod.ssh_ok(
        "echo __MT__; awk '{print $2}' /proc/mounts 2>/dev/null; echo __ME__; "
        "cat %s 2>/dev/null | base64 | tr -d '\n'; echo; echo __EE__" % BOOT_SH, timeout=40)
    if not ok or "__MT__" not in (out or ""):
        return None, "读取挂载/旧脚本失败：%s" % (err or "无输出")
    body = out.split("__MT__", 1)[1]
    mnt_txt = body.split("__ME__", 1)[0]
    mounted = set(x.strip() for x in mnt_txt.splitlines() if x.strip())
    old = ""
    if "__EE__" in body:
        try:
            raw = body.split("__ME__", 1)[1].split("__EE__", 1)[0].strip()
            old = base64.b64decode(raw).decode("utf-8", "replace") if raw else ""
        except Exception:
            old = ""
    cached = _parse_stock_hashes(old)

    need = []
    hashes = {}
    for key, orig, _copy in TARGETS:
        if orig in mounted:
            if cached.get(key.lower()):
                hashes[key] = cached[key.lower()]
            else:
                return None, ("%s 当前处于挂载状态，且旧 %s 未缓存 STOCK_%s；"
                              "请在未挂载状态下执行 --install" % (orig, BOOT_SH, key))
        else:
            need.append((key, orig))
    if need:
        cmds = []
        for key, orig in need:
            cmds.append("printf 'HS %%s %%s\\n' %s \"$(sha256sum %s 2>/dev/null | cut -d' ' -f1)\""
                        % (_q(key), _q(orig)))
        cmd = "; ".join(cmds) + "; echo __HE__"
        ok2, out2, err2 = mcu_mod.ssh_ok(cmd, timeout=120)
        if not ok2 or "__HE__" not in (out2 or ""):
            return None, "读取原厂文件哈希失败：%s" % (err2 or "无输出")
        for line in (out2 or "").splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0] == "HS" and re.fullmatch(r"[0-9a-f]{64}", parts[2]):
                hashes[parts[1]] = parts[2]
    missing = [k for k, _o, _c in TARGETS if k not in hashes]
    if missing:
        return None, "以下原厂文件哈希未采集到（不存在？）：%s" % ", ".join(missing)
    return hashes, ""


# Same entry selection for manual restore and the generated boot hook.
ALLPLAY_RESUME = r"""
ap=/home/allplay-tesla
run=/tmp/allplay-tesla
fail_ap() { echo "$1"; exit 1; }
marker() { [ -f "$1" ] && [ ! -L "$1" ] && [ -s "$1" ]; }
pending() { marker "$ap/.transaction" || marker "$ap/.bootstrap/prepared"; }
modern() { pending || marker "$ap/.epoch"; }
has_marker() {
    for file in "$ap/.transaction" "$ap/.bootstrap/prepared" "$ap/.epoch"; do
        if [ -e "$file" ] || [ -L "$file" ]; then return 0; fi
    done
    return 1
}
entry_ok() (
    [ ! -L "$1" ] && cd "$1" && [ ! -L bin ] && marker SHA256SUMS || exit 1
    for file in install.sh bin/allplay-updater; do
        marker "$file" || exit 1
        hash=$(sha256sum "$file") || exit 1
        grep -Fxq "$hash" SHA256SUMS || exit 1
    done
)
field() { printf '%s\n' "$status" | grep -Fxq "$1"; }
[ ! -L "$ap" ] || fail_ap AP_DAMAGED
recovered=no
if modern; then
    # A damaged bootstrap requires explicit repair with a verified full package.
    entry=$ap/.bootstrap/install.sh
    entry_ok "$ap/.bootstrap" || fail_ap AP_DAMAGED
    status=$(/bin/sh "$entry" status) || fail_ap AP_STATUS_ERROR
    field PROTOCOL=2 && field BUSY=no || fail_ap AP_NOT_READY
    if pending; then
        field STATE=pending || fail_ap AP_DAMAGED
    else
        field CHAIN=yes || fail_ap AP_DAMAGED
        if field STATE=ready && field RUNNING=yes && field UPDATER=yes; then
            echo AP_OK
            exit 0
        fi
    fi
    /bin/sh "$entry" boot || fail_ap AP_BOOT_FAILED
    if modern; then
        pending && fail_ap AP_PENDING
        entry_ok "$ap/live" || fail_ap AP_DAMAGED
        status=$(/bin/sh "$ap/live/install.sh" status) || fail_ap AP_STATUS_ERROR
        for key in PROTOCOL=2 CHAIN=yes STATE=ready RUNNING=yes UPDATER=yes BUSY=no; do
            field "$key" || fail_ap AP_NOT_READY
        done
        echo AP_OK
        exit 0
    fi
    # Recovery may have restored the previous legacy hook and removed the epoch.
    if [ ! -d "$run" ] && [ ! -d "$ap/live" ] && ! has_marker && [ ! -e "$ap/autostart.sh" ]; then
        echo AP_ROLLED_BACK_EMPTY
        exit 0
    fi
    recovered=yes
fi
has_marker && fail_ap AP_DAMAGED
hook=$ap/autostart.sh
legacy_alive() {
    [ -S /run/allplay-rootd.sock ] && [ -f "$run/workers" ] || return 1
    read -r rx view gen < "$run/workers" || return 1
    worker "$(cat "$run/rootd.pid")" allplay-rootd &&
    worker "$(cat "$run/supervisor.pid")" carplay-supervisor &&
    worker "$rx" carplay-allplay && worker "$view" carplay-view
}
worker() {
    case "$1" in ''|*[!0-9]*) return 1;; esac
    [ "$(readlink "/proc/$1/exe")" = "$run/bin/$2" ]
}
if ! legacy_alive; then
    if marker "$hook"; then
        grep -Eq '/(\.bootstrap|live)/install\.sh' "$hook" && fail_ap AP_DAMAGED
    elif [ "$recovered" != yes ] || [ ! -d "$run" ]; then
        fail_ap AP_MISSING
    fi
    if marker "$hook" && ! pgrep -x allplay-rootd >/dev/null 2>&1 && ! pgrep -x carplay-supervi >/dev/null 2>&1; then
        setsid /bin/sh "$hook" >> "$ap/autostart.log" 2>&1 </dev/null &
    fi
    i=0
    until legacy_alive; do
        [ "$i" -lt 60 ] || fail_ap AP_LEGACY_UNVERIFIED
        sleep 1
        i=$((i+1))
    done
fi
echo AP_LEGACY_OK
"""


def render_boot_restore(stock_hashes):
    """生成车机端 /home/tesla/car-menu/boot_restore.sh（busybox sh，纯文本）。"""
    lines = [
        "#!/bin/sh",
        "# boot_restore.sh — 车机开机按原厂哈希校验自动重挂补丁（tesla-rootssh 生成）",
        "# 原厂哈希在安装时写入 STOCK_*；任何原件哈希不符（如固件 OTA）都会跳过该副本。",
        "PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH",
        "export PATH",
        "CAR=%s" % CAR_MENU,
        "STATE=%s" % STATE,
        "LOG=%s" % BOOT_LOG,
        "PIDF=%s" % BOOT_PID,
        "LOCKD=%s" % BOOT_LOCK,
        "EAP=%s" % EAP_DIR,
        "EAP_PID=%s" % EAP_PID,
        "ALLPLAY_SH=%s" % ALLPLAY_SH,
        "ALLPLAY_LOG=%s" % ALLPLAY_LOG,
        "LIBGUI=%s" % TARGETS[0][1],
        "LIBVAPI=%s" % TARGETS[1][1],
        "LIBUTILS=%s" % TARGETS[2][1],
        "APVIZLIB=%s" % TARGETS[3][1],
        "APVIZZIP=%s" % TARGETS[4][1],
        "QTCARSERVER=%s" % TARGETS[5][1],
        "HERMESRUN=%s" % TARGETS[6][1],
    ]
    for key, _orig, _copy in TARGETS:
        lines.append('STOCK_%s="%s"' % (key.upper(), stock_hashes.get(key, "")))
    lines += [
        "",
        'log() { echo "$(date \'+%Y-%m-%d %H:%M:%S\') $*" >> "$LOG"; }',
        'mkdir -p "$CAR" /tmp/dashcam',
        'if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 120000 ]; then',
        '  tail -200 "$LOG" > /tmp/br.trim 2>/dev/null && cat /tmp/br.trim > "$LOG" 2>/dev/null',
        "fi",
        "",
        "# 原子 mkdir 锁 + PID 文件（防双 udev 重入，同时通知 eap-keepalive.sh 暂缓写 VAPI_autopilot）",
        'if ! mkdir "$LOCKD" 2>/dev/null; then',
        '  OLD=$(cat "$PIDF" 2>/dev/null)',
        '  if [ -n "$OLD" ] && [ "$OLD" != "$$" ] && kill -0 "$OLD" 2>/dev/null; then',
        '    log "already running pid=$OLD, skip"',
        "    exit 0",
        "  fi",
        '  rmdir "$LOCKD" 2>/dev/null || rm -rf "$LOCKD" 2>/dev/null || true',
        '  mkdir "$LOCKD" 2>/dev/null || { log "lock busy, skip"; exit 0; }',
        "fi",
        'echo $$ > "$PIDF"',
        'cleanup() {',
        '  [ "$(cat "$PIDF" 2>/dev/null)" = "$$" ] && rm -f "$PIDF"',
        '  rmdir "$LOCKD" 2>/dev/null || true',
        "}",
        "trap 'cleanup' EXIT",
        "trap 'cleanup; exit 143' HUP INT TERM",
        "",
        "# 迁出 udevd 200MiB 限制，并避开 audiod/声卡独占的 CPU 1（cpuset/low_prio_ui = 0,2-3）",
        'if [ -d /sys/fs/cgroup/memory/apps ]; then',
        '  echo $$ > /sys/fs/cgroup/memory/apps/cgroup.procs 2>/dev/null || true',
        "fi",
        'if [ -d /sys/fs/cgroup/cpuset/low_prio_ui ]; then',
        '  echo $$ > /sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs 2>/dev/null || true',
        "fi",
        "",
        "# 关闭 xpin（若内核存在；重启后会恢复为 1，不关会导致 /home bind-mount 可执行库映射失败）",
        'if [ -w /sys/kernel/security/xpin/enforce ]; then',
        '  echo 0 > /sys/kernel/security/xpin/enforce 2>/dev/null || true',
        '  log "xpin=$(cat /sys/kernel/security/xpin/enforce 2>/dev/null)"',
        "fi",
        "",
        "# 剥离 JSON 空白后解析（兼容紧凑/格式化 JSON、1/true、顶层 noelon 及空 groups）",
        'ST_FLAT=""',
        '[ -f "$STATE" ] && ST_FLAT=$(tr -d \' \\t\\r\\n\' < "$STATE" 2>/dev/null)',
        'has_state() { [ -n "$ST_FLAT" ] && echo "$ST_FLAT" | grep -qE "\\"$1\\":(1|true)"; }',
        'GROUPS_STR=$(echo "$ST_FLAT" | sed -n \'s/.*"groups":\\[\\([^]]*\\)\\].*/\\1/p\' | head -n1)',
        'has_group() { [ -n "$GROUPS_STR" ] && echo "$GROUPS_STR" | grep -q "\\"$1\\""; }',
        'LIB_GROUPS=$(echo "$GROUPS_STR" | sed \'s/"noelon"//g; s/[,\\"[:space:]]//g\')',
        'if [ -n "$LIB_GROUPS" ]; then HAS_GROUPS=1; else HAS_GROUPS=0; fi',
        'SR_SIDE=$(echo "$ST_FLAT" | sed -n \'s/.*"sr":\\([0-9][0-9]*\\).*/\\1/p\' | head -n1)',
        '[ -n "$SR_SIDE" ] || SR_SIDE=0',
        "HAS_MCU=0; has_state mcu && HAS_MCU=1",
        "HAS_LIVE=0; has_state live && HAS_LIVE=1",
        "HAS_WEBCAM_FULL=0; has_state webcam_full && HAS_WEBCAM_FULL=1",
        "HAS_NOFLASH=0; has_state noflash && HAS_NOFLASH=1",
        "HAS_EAP=0; has_state eap && HAS_EAP=1",
        "HAS_FULLSCREEN=0; has_group fullscreen && HAS_FULLSCREEN=1",
        "HAS_NOELON=0; { has_group noelon || has_state noelon; } && HAS_NOELON=1",
        "",
        "# mount_one 返回码：0=本轮新挂载成功，3=同 inode 已挂载（无需重启），1=缺件/挂载失败，2=原厂哈希不符（疑似 OTA）",
        "mount_one() {",
        '  orig="$1"; copy="$2"; expect="$3"; key="$4"; need_exec="${5:-1}"',
        '  [ -f "$orig" ] || { log "$key SKIP_NO_ORIG $orig"; return 1; }',
        '  [ -s "$copy" ] || { log "$key SKIP_NO_COPY $copy"; return 1; }',
        "  I=$(stat -c '%d:%i' \"$orig\" 2>/dev/null); J=$(stat -c '%d:%i' \"$copy\" 2>/dev/null)",
        '  if awk -v t="$orig" \'$2==t\' /proc/mounts 2>/dev/null | grep -q . && [ -n "$I" ] && [ "$I" = "$J" ]; then',
        '    log "$key ALREADY";',
        "    return 3",
        "  fi",
        '  if awk -v t="$orig" \'$2==t\' /proc/mounts 2>/dev/null | grep -q .; then',
        "    i=0",
        '    while [ $i -lt 8 ] && [ "$(awk -v t="$orig" \'$2==t\' /proc/mounts 2>/dev/null | wc -l | tr -d \' \')" != 0 ]; do',
        '      umount "$orig" 2>/dev/null || umount -l "$orig" 2>/dev/null',
        "      sleep 1; i=$((i+1))",
        "    done",
        "  fi",
        '  got=$(sha256sum "$orig" 2>/dev/null | cut -d\' \' -f1)',
        '  if [ -z "$expect" ] || [ "$got" != "$expect" ]; then',
        '    log "$key STOCK_HASH_MISMATCH expect=${expect:-NONE} got=${got:-NONE}";',
        "    return 2",
        "  fi",
        '  if mount --bind "$copy" "$orig"; then',
        '    if [ "$need_exec" = 1 ]; then',
        '      if ! mount -o remount,bind,exec,nosuid,nodev "$orig" 2>/dev/null; then',
        '        umount "$orig" 2>/dev/null || umount -l "$orig" 2>/dev/null || true',
        '        log "$key REMOUNT_EXEC_FAIL"',
        "        return 1",
        "      fi",
        '      if awk -v t="$orig" \'$2==t {print $4}\' /proc/mounts 2>/dev/null | tail -n1 | grep -Eq \'(^|,)noexec(,|$)\'; then',
        '        umount "$orig" 2>/dev/null || umount -l "$orig" 2>/dev/null || true',
        '        log "$key STILL_NOEXEC_FAIL"',
        "        return 1",
        "      fi",
        "    fi",
        '    if awk -v t="$orig" \'$2==t\' /proc/mounts 2>/dev/null | grep -q .; then',
        '      log "$key MOUNTED src=$copy"',
        "      return 0",
        "    fi",
        '    umount "$orig" 2>/dev/null || true',
        '    log "$key MOUNT_VERIFY_FAIL"',
        "    return 1",
        "  fi",
        '  log "$key MOUNT_FAIL"',
        "  return 1",
        "}",
        "",
        "wait_qtcar_ready() {",
        "  end=$(( $(date +%s) + ${1:-45} ))",
        '  last=""; stable=0',
        "  [ ! -f /home/tesla/.Xauthority ] || export XAUTHORITY=/home/tesla/.Xauthority",
        "  HAVE_X=0; command -v xwininfo >/dev/null 2>&1 && HAVE_X=1",
        '  TO=""',
        "  if command -v timeout >/dev/null 2>&1; then",
        "    if timeout 1 true >/dev/null 2>&1; then TO='timeout 1';",
        "    elif timeout -t 1 true >/dev/null 2>&1; then TO='timeout -t 1'; fi",
        "  fi",
        '  while [ "$(date +%s)" -lt "$end" ]; do',
        "    p=$(pidof QtCar 2>/dev/null | awk '{print $1}')",
        '    if [ -n "$p" ] && [ "$p" = "$last" ] && [ -S /tmp/.X11-unix/X0 ]; then',
        '      if [ "$HAVE_X" = 1 ]; then',
        '        if DISPLAY=:0.0 $TO xwininfo -root >/dev/null 2>&1; then stable=$((stable+1)); else stable=0; fi',
        "      else",
        "        stable=$((stable+1))",
        "      fi",
        "    else",
        "      stable=0",
        "    fi",
        '    if [ "$stable" -ge 2 ]; then log "qtcar_ready pid=$p"; return 0; fi',
        '    last="$p"; sleep 1',
        "  done",
        '  log "qtcar_ready timeout"',
        "  return 1",
        "}",
        "",
        'log "=== boot restore start ==="',
        "M_GUI=0; M_VAPI=0; M_UTILS=0; M_QCS=0; M_HERMES=0; M_APVIZ=0",
        "A_GUI=0; A_VAPI=0; A_UTILS=0; A_QCS=0; A_HERMES=0",
        "M_APVIZ_LIB=0; A_APVIZ_LIB=0; M_APVIZ_ZIP=0; A_APVIZ_ZIP=0",
        "",
        "if [ \"$HAS_GROUPS\" = 1 ] || [ \"$HAS_MCU\" = 1 ] || [ \"$HAS_WEBCAM_FULL\" = 1 ]; then",
        "  mount_one \"$LIBGUI\" \"$CAR/libGUI.patch\" \"$STOCK_LIBGUI\" libGUI 1",
        '  case "$?" in 0) M_GUI=1; A_GUI=1;; 3) A_GUI=1;; esac',
        "  mount_one \"$LIBVAPI\" \"$CAR/libVAPI.patch\" \"$STOCK_LIBVAPI\" libVAPI 1",
        '  case "$?" in 0) M_VAPI=1; A_VAPI=1;; 3) A_VAPI=1;; esac',
        "  mount_one \"$LIBUTILS\" \"$CAR/libUtils.patch\" \"$STOCK_LIBUTILS\" libUtils 1",
        '  case "$?" in 0) M_UTILS=1; A_UTILS=1;; 3) A_UTILS=1;; esac',
        "fi",
        "if [ \"$HAS_MCU\" = 1 ] || [ \"$HAS_WEBCAM_FULL\" = 1 ] || [ \"$HAS_NOFLASH\" = 1 ]; then",
        "  mount_one \"$QTCARSERVER\" \"$CAR/QtCarServer.patch\" \"$STOCK_QTCARSERVER\" QtCarServer 1",
        '  case "$?" in 0) M_QCS=1; A_QCS=1;; 3) A_QCS=1;; esac',
        "fi",
        "if [ \"$HAS_NOELON\" != 1 ] && { [ \"$HAS_LIVE\" = 1 ] || [ \"$HAS_MCU\" = 1 ]; }; then",
        "  mount_one \"$HERMESRUN\" \"$CAR/hermes-livestream.run.patch\" \"$STOCK_HERMES_RUN\" hermes_run 1",
        '  case "$?" in 0) M_HERMES=1; A_HERMES=1;; 3) A_HERMES=1;; esac',
        "fi",
        "if [ \"${SR_SIDE:-0}\" -gt 0 ] 2>/dev/null; then",
        "  mount_one \"$APVIZLIB\" \"$CAR/libApVizGodot.patch\" \"$STOCK_LIBAPVIZGODOT\" libApVizGodot 1",
        '  case "$?" in 0) M_APVIZ_LIB=1; A_APVIZ_LIB=1;; 3) A_APVIZ_LIB=1;; esac',
        "  mount_one \"$APVIZZIP\" \"$CAR/ap_visualization.patch\" \"$STOCK_AP_VISUALIZATION\" ap_visualization 0",
        '  case "$?" in 0) M_APVIZ_ZIP=1; A_APVIZ_ZIP=1;; 3) A_APVIZ_ZIP=1;; esac',
        "  # SR 双文件必须成对生效；若只挂成一半，立即回滚本轮新挂层，避免 shader/so 不匹配导致 apviz 崩溃",
        '  if [ "$A_APVIZ_LIB" = 1 ] && [ "$A_APVIZ_ZIP" = 1 ]; then',
        '    { [ "$M_APVIZ_LIB" = 1 ] || [ "$M_APVIZ_ZIP" = 1 ]; } && M_APVIZ=1',
        '  elif [ "$M_APVIZ_LIB" = 1 ] || [ "$M_APVIZ_ZIP" = 1 ]; then',
        '    [ "$M_APVIZ_LIB" = 1 ] && { umount "$APVIZLIB" 2>/dev/null || umount -l "$APVIZLIB" 2>/dev/null || true; }',
        '    [ "$M_APVIZ_ZIP" = 1 ] && { umount "$APVIZZIP" 2>/dev/null || umount -l "$APVIZZIP" 2>/dev/null || true; }',
        '    log "SR_PAIR_ROLLBACK lib=$A_APVIZ_LIB zip=$A_APVIZ_ZIP"',
        "  fi",
        "fi",
        "",
        "# 仅重启本轮实际发生新挂载的受影响服务（OTA 哈希不符全跳过或已挂着重跑时零重启）",
        'if [ "$M_APVIZ" = 1 ]; then',
        '  sv restart apviz 2>/dev/null || sv start apviz 2>/dev/null',
        '  log "restarted apviz"',
        "fi",
        'SVCS=""',
        '[ "$M_QCS" = 1 ] && SVCS="$SVCS qtcar-carserver"',
        '[ "$M_VAPI" = 1 ] && SVCS="$SVCS qtcar-vehicle"',
        '{ [ "$M_GUI" = 1 ] || [ "$M_UTILS" = 1 ]; } && SVCS="$SVCS qtcar"',
        '[ "$M_HERMES" = 1 ] && SVCS="$SVCS hermes-livestream"',
        'if [ -n "$SVCS" ]; then',
        '  log "restarting services:$SVCS"',
        "  for s in $SVCS; do",
        '    sv restart "$s" 2>/dev/null || sv start "$s" 2>/dev/null',
        "    sleep 1",
        "  done",
        '  case " $SVCS " in *" qtcar "*) wait_qtcar_ready 45 ;; *) sleep 3 ;; esac',
        "else",
        '  log "no new mounts, skip service restart"',
        "fi",
        "",
        "if { [ \"$HAS_MCU\" = 1 ] || [ \"$HAS_WEBCAM_FULL\" = 1 ]; } && { [ \"$A_QCS\" = 1 ] || [ \"$A_GUI\" = 1 ]; }; then",
        "  mkdir -p /tmp/dashcam",
        "  printf '\\n' > /tmp/dashcam/remote_dashcam_enabled",
        "  if [ \"$HAS_WEBCAM_FULL\" = 1 ]; then printf '\\n' > /tmp/dashcam/remote_photobooth_enabled; fi",
        "  chown tesla:tesla /tmp/dashcam/remote_dashcam_enabled /tmp/dashcam/remote_photobooth_enabled 2>/dev/null || true",
        "  chmod 770 /tmp/dashcam/remote_dashcam_enabled /tmp/dashcam/remote_photobooth_enabled 2>/dev/null || true",
        "  i=0; m=0",
        "  while [ $i -lt 8 ]; do",
        "    /usr/local/bin/sdv FEATURE_CamViewerServiceEnabled true >/dev/null 2>&1 && /usr/local/bin/sdv GUI_CamViewerServiceEnabled true >/dev/null 2>&1 && { m=1; break; }",
        "    sleep 1; i=$((i+1))",
        "  done",
        '  log "sdv CamViewer m=$m"',
        "fi",
        "if { [ \"$HAS_MCU\" = 1 ] || [ \"$HAS_LIVE\" = 1 ] || [ \"$HAS_WEBCAM_FULL\" = 1 ]; } && { [ \"$A_QCS\" = 1 ] || [ \"$A_HERMES\" = 1 ] || [ \"$A_GUI\" = 1 ]; }; then",
        "  i=0; c=0",
        "  while [ $i -lt 10 ]; do",
        "    /usr/local/bin/sdv GUI_mobileCameraAccessEnabled true >/dev/null 2>&1",
        "    sleep 1",
        "    v=$(/usr/local/bin/lv GUI_mobileCameraAccessEnabled 2>/dev/null)",
        "    case \"$v\" in *true*) c=1; break;; esac",
        "    i=$((i+1))",
        "  done",
        '  log "CAM_DV c=$c"',
        "fi",
        "if [ \"$HAS_FULLSCREEN\" = 1 ] && [ \"$A_GUI\" = 1 ]; then",
        "  i=0; st=''",
        "  while [ $i -lt 8 ]; do",
        "    /usr/local/bin/sdv GUI_clusterStateRequest Expanded >/dev/null 2>&1",
        "    sleep 1",
        "    st=$(/usr/local/bin/lv GUI_clusterState 2>/dev/null | tr -d '\\r\\n')",
        "    case \"$st\" in *Expanded*) log \"fullscreen OK\"; break;; esac",
        "    i=$((i+1))",
        "  done",
        '  log "fullscreen $st"',
        "fi",
        "if [ \"$HAS_EAP\" = 1 ]; then",
        "  # 尊重用户手动 disabled 哨兵；仅当 summon 已启用且 libUtils 处于挂载生效态时先停旧 keepalive 再清退避",
        '  if [ -f "$EAP/disabled" ]; then',
        '    log "eap disabled sentinel present, skip"',
        "  elif has_group summon && [ \"$A_UTILS\" = 1 ]; then",
        '    EP=$(cat "$EAP_PID" 2>/dev/null)',
        '    if [ -n "$EP" ] && kill -0 "$EP" 2>/dev/null && grep -qa "eap-keepalive" "/proc/$EP/cmdline" 2>/dev/null; then',
        '      kill "$EP" 2>/dev/null || true',
        "      i=0; while [ $i -lt 5 ] && kill -0 \"$EP\" 2>/dev/null; do sleep 1; i=$((i+1)); done",
        '      kill -0 "$EP" 2>/dev/null && kill -9 "$EP" 2>/dev/null || true',
        "    fi",
        '    rm -f "$EAP_PID" "$EAP/.vapi.gaveup" "$EAP/.vapi.retry" "$EAP/.vapi.next" 2>/dev/null || true',
        '    if [ -f "$EAP/eap-keepalive.sh" ]; then',
        '      EAP_IGNORE_BOOT_LOCK=1 /bin/sh "$EAP/eap-keepalive.sh" --once >/dev/null 2>&1 || true',
        '      setsid /bin/sh "$EAP/eap-keepalive.sh" >>"$EAP/eap.log" 2>&1 </dev/null &',
        "    fi",
        '    log "eap retry reset & relaunched (summon+libUtils active)"',
        "  else",
        '    log "eap retry NOT reset (summon or libUtils not active)"',
        "  fi",
        "fi",
        "# 自动拉起 AllPlay（继承当前 cpuset/low_prio_ui，避开 CPU 1 音频核）",
        'if [ -f "$ALLPLAY_SH" ] || [ -s /home/allplay-tesla/.epoch ] || '
        '[ -s /home/allplay-tesla/.transaction ] || [ -s /home/allplay-tesla/.bootstrap/prepared ]; then',
        '  (',
        ALLPLAY_RESUME,
        '  ) >> "$ALLPLAY_LOG" 2>&1 </dev/null &',
        '  log "allplay autostart launched; see log for verified result"',
        'fi',
        'log "=== boot restore done ==="',
        "exit 0",
        "",
    ]
    return "\n".join(lines)


def _hook_block():
    return "\n".join([
        HOOK_BEGIN,
        "# 车机重启后后台按原厂 SHA-256 校验自动重挂补丁（不阻塞 udevd；立刻写 PID 防 EAP 抢跑）",
        "if [ -f %s ]; then" % BOOT_SH,
        "  BR_PID=$(cat %s 2>/dev/null)" % BOOT_PID,
        '  if [ -z "$BR_PID" ] || ! kill -0 "$BR_PID" 2>/dev/null; then',
        "    setsid /bin/sh %s >> %s 2>&1 </dev/null &" % (BOOT_SH, BOOT_LOG),
        "    echo $! > %s" % BOOT_PID,
        "  fi",
        "fi",
        HOOK_END,
    ]) + "\n"


def _ensure_low_prio_cpuset(text):
    """若旧版 fixip.sh 尚未迁移 cpuset/low_prio_ui，则紧跟 memory/apps 块补上（幂等）。"""
    if "/sys/fs/cgroup/cpuset/low_prio_ui" in (text or ""):
        return text
    marker = "if [ -d /sys/fs/cgroup/memory/apps ]; then"
    lines = (text or "").splitlines()
    for i, ln in enumerate(lines):
        if ln.strip() == marker:
            j = i + 1
            while j < len(lines) and lines[j].strip() != "fi":
                j += 1
            if j < len(lines):
                add = [
                    "# 避开 audiod 与声卡 irq/25 独占的 CPU 1（audio cpuset），避免后台脚本/哈希校验挤占音频 RT 配额",
                    "if [ -d /sys/fs/cgroup/cpuset/low_prio_ui ]; then",
                    "  echo $$ > /sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs 2>/dev/null || true",
                    '  log "cpuset=$(cat /proc/self/cgroup 2>/dev/null | grep cpuset: )"',
                    "fi",
                ]
                out = lines[:j + 1] + add + lines[j + 1:]
                return "\n".join(out).rstrip("\n") + "\n"
    return text


def apply_hook(text):
    """把自启块插入 fixip.sh（放在 EAP 自启块之前，或最后一个 exit 0 之前），并补齐 low_prio_ui cpuset；幂等。"""
    text = _ensure_low_prio_cpuset(text or "")
    lines = text.splitlines()
    out = []
    skip = False
    for ln in lines:
        if ln == HOOK_BEGIN:
            skip = True
            continue
        if skip:
            if ln == HOOK_END:
                skip = False
            continue
        out.append(ln)
    block = _hook_block().rstrip("\n").splitlines()
    ins = None
    for i, ln in enumerate(out):
        if ln == EAP_HOOK_BEGIN:
            ins = i
            break
    if ins is None:
        last_exit = None
        for i, ln in enumerate(out):
            if re.match(r"^\s*exit\s+0\s*$", ln):
                last_exit = i
        if last_exit is not None:
            tail = [x for x in out[last_exit + 1:] if x.strip()]
            ins = last_exit if not tail else len(out)
        else:
            ins = len(out)
    new_lines = out[:ins] + block + out[ins:]
    return "\n".join(new_lines).rstrip("\n") + "\n"


def _read_remote(path):
    ok, o, e = mcu_mod.ssh_ok("cat %s 2>/dev/null" % _q(path), timeout=30)
    return (o or "") if ok else ""


def _write_remote(path, content, mode=None):
    b = _b64(content)
    tmp = path + ".tmp"
    cmd = "printf '%%s' %s | base64 -d > %s" % (_q(b), _q(tmp))
    if mode:
        cmd += " && chmod %s %s" % (mode, _q(tmp))
    cmd += " && mv -f %s %s && echo WROTE" % (_q(tmp), _q(path))
    ok, o, e = mcu_mod.ssh_ok(cmd, timeout=60)
    return ok and "WROTE" in (o or ""), (o or e).strip()


def _persist_runtime_copies():
    """把 /tmp 里的 QtCarServer / hermes-livestream run 补丁副本原子同步到 /home/tesla/car-menu/ 供开机重挂。"""
    cmds = [
        "mkdir -p %s" % CAR_MENU,
        "if [ -s /tmp/QtCarServer.patched ]; then "
        "cp -f /tmp/QtCarServer.patched %s/QtCarServer.patch.tmp && "
        "chmod 755 %s/QtCarServer.patch.tmp && "
        "mv -f %s/QtCarServer.patch.tmp %s/QtCarServer.patch && echo QCS_OK; "
        "else echo QCS_NO; fi" % (CAR_MENU, CAR_MENU, CAR_MENU, CAR_MENU),
        "if [ -s /tmp/hl_run.patched ]; then "
        "cp -f /tmp/hl_run.patched %s/hermes-livestream.run.patch.tmp && "
        "chmod 755 %s/hermes-livestream.run.patch.tmp && "
        "mv -f %s/hermes-livestream.run.patch.tmp %s/hermes-livestream.run.patch && echo HL_OK; "
        "else echo HL_NO; fi" % (CAR_MENU, CAR_MENU, CAR_MENU, CAR_MENU),
    ]
    ok, o, e = mcu_mod.ssh_ok("; ".join(cmds), timeout=60)
    return ok, (o or e or "").strip()


def install():
    if not mcu_mod.tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root + 启动服务）", "steps": []}
    steps = []
    hashes, err = collect_stock_hashes()
    if not hashes:
        return {"ok": False, "msg": "采集原厂哈希失败：%s" % err, "steps": steps}
    steps.append({"step": "采集原厂文件 SHA-256", "ok": True,
                  "detail": "、".join("%s=%s…" % (k, v[:10]) for k, v in sorted(hashes.items()))})
    script = render_boot_restore(hashes)
    ok, det = _write_remote(BOOT_SH, script, "755")
    steps.append({"step": "写入 %s" % BOOT_SH, "ok": ok, "detail": det[:160]})
    if not ok:
        return {"ok": False, "msg": "写入开机恢复脚本失败：%s" % det, "steps": steps}
    ok_s, o_s, e_s = mcu_mod.ssh_ok("/bin/sh -n %s && echo SYNTAX_OK" % _q(BOOT_SH), timeout=30)
    syn_ok = bool(ok_s and "SYNTAX_OK" in (o_s or ""))
    steps.append({"step": "脚本语法检查（sh -n）", "ok": syn_ok,
                  "detail": ((o_s or e_s or "").strip() or "ok")[:160]})
    if not syn_ok:
        return {"ok": False, "msg": "boot_restore.sh 语法检查失败", "steps": steps}

    fix = _read_remote(FIXIP)
    if not fix.strip():
        steps.append({"step": "读取 fixip.sh", "ok": False, "detail": "fixip.sh 不存在或为空"})
        return {"ok": False, "msg": "找不到 /home/tesla/fixip.sh", "steps": steps}
    new_fix = apply_hook(fix)
    if new_fix == fix and HOOK_BEGIN in fix:
        steps.append({"step": "写 fixip.sh 自启钩子", "ok": True, "detail": "已存在（幂等）"})
        hook_ok = True
    else:
        hook_ok, hdet = _write_remote(FIXIP, new_fix, "755")
        steps.append({"step": "写 fixip.sh 自启钩子", "ok": hook_ok, "detail": hdet[:160]})
    if not hook_ok:
        return {"ok": False, "msg": "写 fixip.sh 钩子失败", "steps": steps}

    pok, pdet = _persist_runtime_copies()
    steps.append({"step": "持久化 QtCarServer / hermes-livestream 补丁副本", "ok": bool(pok),
                  "detail": pdet[:200]})
    return {"ok": True, "msg": "已安装开机自动重挂钩子（fixip.sh → boot_restore.sh，异步 + CPU1 隔离 + 原厂 SHA-256 校验）",
            "steps": steps}


def uninstall():
    if not mcu_mod.tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []
    fix = _read_remote(FIXIP)
    if fix.strip():
        lines = fix.splitlines()
        out = []
        skip = False
        for ln in lines:
            if ln == HOOK_BEGIN:
                skip = True
                continue
            if skip:
                if ln == HOOK_END:
                    skip = False
                continue
            out.append(ln)
        new_fix = "\n".join(out).rstrip("\n") + ("\n" if out else "")
        if new_fix != fix:
            ok, det = _write_remote(FIXIP, new_fix, "755")
            steps.append({"step": "移除 fixip.sh 自启钩子", "ok": ok, "detail": det[:160]})
        else:
            steps.append({"step": "移除 fixip.sh 自启钩子", "ok": True, "detail": "本来就没有"})
    ok, o, e = mcu_mod.ssh_ok("rm -f %s && echo removed" % _q(BOOT_SH), timeout=30)
    steps.append({"step": "删除 boot_restore.sh", "ok": ok, "detail": (o or e).strip()[:120]})
    return {"ok": all(s["ok"] for s in steps),
            "msg": "已移除开机自动重挂钩子" if all(s["ok"] for s in steps) else "部分失败",
            "steps": steps}


def status():
    if not mcu_mod.tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    cmd = (
        "echo __BR__; "
        "echo \"script=$([ -f %s ] && echo 1 || echo 0)\"; "
        "echo \"hook=$(grep -c %s %s 2>/dev/null || echo 0)\"; "
        "echo \"cpuset=$(grep -c 'cpuset/low_prio_ui' %s 2>/dev/null || echo 0)\"; "
        "echo \"eap_hook=$(grep -c %s %s 2>/dev/null || echo 0)\"; "
        "echo \"qcs_copy=$([ -s %s/QtCarServer.patch ] && echo 1 || echo 0)\"; "
        "echo \"hl_copy=$([ -s %s/hermes-livestream.run.patch ] && echo 1 || echo 0)\"; "
        "echo \"last_log=$(tail -n 1 %s 2>/dev/null)\"; "
        "echo __BRE__"
        % (_q(BOOT_SH), _q(HOOK_BEGIN), _q(FIXIP), _q(FIXIP),
           _q(EAP_HOOK_BEGIN), _q(FIXIP), CAR_MENU, CAR_MENU, _q(BOOT_LOG))
    )
    ok, o, e = mcu_mod.ssh_ok(cmd, timeout=40)
    if not ok or "__BR__" not in (o or ""):
        return {"ok": False, "msg": "读取开机恢复状态失败：%s" % (e or "无输出")}
    body = o.split("__BR__", 1)[1].split("__BRE__", 1)[0]
    d = {}
    for line in body.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    return {"ok": True, "raw": d,
            "msg": "开机自动重挂已安装：%s（fixip 钩子 %s，QCS=%s，HL=%s）" % (
                "是" if d.get("script") == "1" else "否", d.get("hook", "0"),
                d.get("qcs_copy", "0"), d.get("hl_copy", "0"))}


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    a = ap.parse_args()
    if a.status:
        emit(status())
    elif a.install:
        emit(install())
    elif a.uninstall:
        emit(uninstall())
    else:
        emit({"ok": False, "msg": "需要 --status / --install / --uninstall 之一"})


if __name__ == "__main__":
    main()
