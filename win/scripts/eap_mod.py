#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Intel MCU2 无 EAP 模块 → 车机侧 DataValue 开关法启用 EAP（参考用户提供的
《EAP-无模块实现说明》, 2026-12-27, 固件 2026.26.200.11）。

不做任何证书 / .so / Secured Config 修改：
  1) sdv VAPI_autopilot 2（Enhanced，无模块时的关键值）
  2) 一组 EAP FEATURE_* 开关置位
  3) 常驻 keepalive 每 5 秒核对并写回（网关上报会回落到 Basic）
  4) 开机自启：挂在 /home/tesla/fixip.sh 末尾（车机重启后 /home 仍在）

故意不碰 FEATURE_fullSelfDriving 等 FSD 专属开关（实测会 DAS_autopilotState=Unavailable）。

子命令：
  --status / --apply / --revert / --install-autostart / --remove-autostart
"""
import os
import sys
import json
import argparse
import base64
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402

EAP_DIR = "/home/thirdparty/eap-patch"
EAP_SH = EAP_DIR + "/eap-keepalive.sh"
EAP_CONF = EAP_DIR + "/eap.conf"
EAP_ORIG = EAP_DIR + "/original.properties"
EAP_LOG = EAP_DIR + "/eap.log"
EAP_PID = "/tmp/eap-keepalive.pid"
EAP_DISABLED = EAP_DIR + "/disabled"
FIXIP = "/home/tesla/fixip.sh"
HOOK_BEGIN = "# === eap-keepalive autostart (tesla-rootssh) ==="
HOOK_END = "# === end eap-keepalive autostart ==="
SDV = "/usr/local/bin/sdv"
LDVS = "/usr/local/bin/ldvs"

# AMD 2026.26.300.12: writing VAPI_autopilot triggers CarConfigChangeProcessRestarter.
# Patch only the exact known build; the library is stripped and exports restartProcess.
AMD30012_LIB = "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0"
# 独立副本：不与 B 区 summon 组的共享 /home/tesla/car-menu/libUtils.patch 混用
# （summon 组整份 cp 重置/回滚删副本时会动那份文件；EAP 补丁只是 restartProcess 首字节 c3）
AMD30012_COPY = "/home/tesla/car-menu/libUtils.eap.patch"
AMD30012_ORIG_SHA = "0f23fb29509982e93ddf5154e62deef08fbb36fe612ca1d5972e29c869e6d849"
AMD30012_PATCHED_SHA = "677d92e1b98523e7076478f5a71621f867171877a432b98a476e2fa6ad6d1fa1"
AMD30012_RESTART_OFF = 4704928  # 0x47caa0; symbol CarConfigChangeProcessRestarter::restartProcess at VMA 0x47daa0

# 必须保持的 EAP 开关（true/false 由 value 决定）
EAP_FEATURES = [
    ("FEATURE_dasLaneSupportSystemEnabled", "true"),
    ("FEATURE_dasDriveOnNavEnabled", "true"),
    ("FEATURE_dasDriveOnNavMapsOkay", "true"),
    ("FEATURE_enableTeslaLanePositionAlgo", "true"),
    ("FEATURE_useWayLaneProb", "true"),
    ("FEATURE_actuallySmartSummonEnabled", "true"),
    ("FEATURE_teslaAutoparkDisabled", "false"),
]
# 仅 AMD 300.12 需要：200.11 的车机授权是 Basic（ldvs 读到 VAPI_autopilotBase,Basic），
# 写 Enhanced 会被网关抹回并触发 CarConfigChangeProcessRestarter —— 就是 PR40 修掉的
# 重启循环；且 apply 的回读校验会在 200.11 上恒失败、把整个 EAP 回滚掉。只在 300.12 路径带。
EAP_FEATURES_AMD30012 = [
    ("VAPI_autopilotBase", "Enhanced"),
]
# 可选开关（eap.conf 打开才保持；默认关）
EAP_OPTIONAL = [
    ("no_confirm_ulc", "FEATURE_dasNoConfirmULCEnabled", "true"),
    ("speed_limit_from_signs", "FEATURE_enableSpeedLimitFromSigns", "true"),
]

# keepalive 脚本（纯 /bin/sh，无 bash-ism；车机 /bin/sh 是 busybox）
KEEPALIVE = """#!/bin/sh
# eap-keepalive.sh — 每 5 秒核对并保持 EAP 开关 / VAPI_autopilot（无模块时用）
# 由 tesla-rootssh 部署；不碰 FSD 专属开关，不改任何 /usr 文件。
D="%EAP_DIR%"
LOG="$D/eap.log"
CONF="$D/eap.conf"
ORIG="$D/original.properties"
PIDF="%EAP_PID%"
SNAP="/tmp/eap.snap.$$"
ORIGTMP="/tmp/eap.orig.$$"
SDV="/usr/local/bin/sdv"
LDVS="%LDVS%"
EAP_KEY_RE='^(%EAP_ALL_KEYS%),'
[ -f "$D/disabled" ] && exit 0

trim() {
  [ -f "$LOG" ] || return 0
  [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 200000 ] || return 0
  tail -200 "$LOG" > /tmp/eap.log.trim 2>/dev/null && cat /tmp/eap.log.trim > "$LOG" 2>/dev/null
}

record_orig() {
  [ -s "$ORIG" ] && return 0
  # 先写临时文件；只有真的读到内容才落盘（ldvs 读空时不能留下 0 字节的 original.properties，
  # 否则 revert 无法还原原值；每 5 秒的 keepalive 也会一直白写）
  TMP="$ORIGTMP"
  : > "$TMP"
  if [ -s "$SNAP" ]; then
    while IFS=, read -r k v _rest; do
      case "$k" in
        %EAP_RESTORE_CASE%) echo "$k=$v" >> "$TMP" ;;
      esac
    done < "$SNAP"
  else
    "$LDVS" 2>/dev/null | grep -E "$EAP_KEY_RE" \\
        | while IFS=, read -r k v _rest; do
            case "$k" in
              %EAP_RESTORE_CASE%) echo "$k=$v" >> "$TMP" ;;
            esac
          done
  fi
  if [ -s "$TMP" ]; then
    mv -f "$TMP" "$ORIG"
    log "recorded original -> $ORIG"
  else
    rm -f "$TMP" "$ORIG"
    log "record_orig skipped: ldvs returned empty"
  fi
}

log() { echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"; }

# 从本轮快照纯 sh 读取 key，零额外 fork / 零重复 LDVS IPC
getdv() {  # key -> _dv
  _dv=""
  [ -s "$SNAP" ] || return 1
  while IFS=, read -r _k _v _rest; do
    if [ "$_k" = "$1" ]; then
      _dv="$_v"
      return 0
    fi
  done < "$SNAP"
  return 1
}

# original.properties 是原始值备份：没有备份文件、文件为空、缺该键、或该键值为空，
# 都算「没有可还原的原值」→ 不写 sdv（改了就还原不了），revert 也会报未恢复。
# （旧版备份只记当时管理的 10 键，后来新增的键没有记录，同样按缺键处理。）
orig_has_key() {  # key -> 0 = 有非空原值可还原
  [ -f "$ORIG" ] || return 1
  [ -s "$ORIG" ] || return 1
  while IFS='=' read -r _ok _ov; do
    [ "$_ok" = "$1" ] || continue
    [ -n "$_ov" ] || return 1
    return 0
  done < "$ORIG"
  return 1
}

setdv() {  # key value
  if [ -s "$SNAP" ]; then
    getdv "$1"
    cur="$_dv"
  else
    cur=$("$LDVS" 2>/dev/null | grep -E "^$1," | head -1 | cut -d, -f2)
  fi
  [ "$cur" = "$2" ] && return 0
  orig_has_key "$1" || { log "skip $1: no original value in $ORIG"; return 0; }
  "$SDV" "$1" "$2" >/dev/null 2>&1
}

# VAPI_autopilot 写 Enhanced 会触发 libQtCarUtils 的「配置变化 → 重启进程」
# (CarConfigChangeProcessRestarter)。车本身授权是 Basic（VAPI_autopilotBase=Basic）时
# 写进去又会被抹回，5 秒后 keepalive 再写 → 无限重启循环（issue #16：~19 秒一轮、
# 4 分 52 秒 16 次）。所以这里按退避重试，连续被抹回 5 次就停手并留日志。
VAPI_N="$D/.vapi.retry"     # 已写次数（连续被抹回）
VAPI_NEXT="$D/.vapi.next"   # 下次允许重写的时间（epoch 秒）
VAPI_GAVEUP="$D/.vapi.gaveup"

vapi_guard() {  # $1 = 当前读到的 VAPI_autopilot 值
  v=$1; n=$(cat "$VAPI_N" 2>/dev/null); case "$n" in ''|*[!0-9]*) n=0;; esac
  now=$(date +%s)
  next=$(cat "$VAPI_NEXT" 2>/dev/null); case "$next" in ''|*[!0-9]*) next=0;; esac
  case "$v" in
    Enhanced|SelfDriving|2|3)
      # 保持住了 Enhanced 且已过退避窗 → 清零重试计数（只认真正的稳定，不认刚写完那一下）
      if [ "$n" -gt 0 ] && [ "$now" -ge "$next" ]; then
        echo 0 > "$VAPI_N"; rm -f "$VAPI_NEXT" "$VAPI_GAVEUP"
        log "VAPI_autopilot 已保持 Enhanced，清零重试计数"
      fi
      return 0 ;;
  esac
  [ -f "$VAPI_GAVEUP" ] && return 0
  [ "$now" -lt "$next" ] && return 0    # 退避窗口内：先不写，避免又触发重启
  # 已经写过一次仍被回落：不再自动重写。对未知固件，重复写入会重复触发
  # CarConfigChangeProcessRestarter；需要人工检查固件适配后再重新 apply。
  if [ "$n" -ge 1 ]; then
    : > "$VAPI_GAVEUP"
    log "VAPI_autopilot 首次写入后仍被抹回 $v：停手，不再自动重写以避免 QtCar 重启循环"
    return 0
  fi
  "$SDV" VAPI_autopilot 2 >/dev/null 2>&1
  n=$((n + 1)); echo "$n" > "$VAPI_N"
  case "$n" in
    1) dly=30;; 2) dly=60;; 3) dly=120;; *) dly=300;;
  esac
  echo $((now + dly)) > "$VAPI_NEXT"
  log "set VAPI_autopilot 2 (was $v)；第 $n 次，${dly}s 后再试"
}

once() {
  # boot_restore.sh 正在挂载补丁（含 summon）期间暂停本轮，避免未挂好前抢写 VAPI_autopilot 触发重启
  if [ "${EAP_IGNORE_BOOT_LOCK:-0}" != "1" ]; then
    BR_PID=$(cat /tmp/boot_restore.pid 2>/dev/null)
    if [ -n "$BR_PID" ] && kill -0 "$BR_PID" 2>/dev/null; then
      return 0
    fi
  fi
  # 每轮只调一次 ldvs 抓快照（精确过滤 EAP 管理的键，避免扫描全车数百个 FEATURE_* 拖高 CPU）
  "$LDVS" 2>/dev/null | grep -E "$EAP_KEY_RE" > "$SNAP"
  if [ ! -s "$SNAP" ]; then
    rm -f "$SNAP"
    # QtCarDvServer 刚重启/尚未就绪时跳过本轮，避免空读误消耗 VAPI 退避次数或无效刷 sdv
    return 0
  fi
  record_orig
  # 1) VAPI_autopilot：仅在读到非空值时执行退避守护，避免半就绪空读误耗退避次数
  getdv VAPI_autopilot
  v="$_dv"
  [ -n "$v" ] && vapi_guard "$v"
  # 2) 必选 EAP 开关
  for kv in %EAP_FEATURES%; do
    k=${kv%%=*}; val=${kv#*=}
    setdv "$k" "$val"
  done
  # 3) 可选开关（eap.conf 里 =true 才应用）
  if [ -f "$CONF" ]; then
    while IFS='=' read -r ck cv; do
      [ "$cv" = "true" ] || continue
      case "$ck" in
        no_confirm_ulc) setdv FEATURE_dasNoConfirmULCEnabled true;;
        speed_limit_from_signs) setdv FEATURE_enableSpeedLimitFromSigns true;;
      esac
    done < "$CONF"
  fi
  rm -f "$SNAP"
  trim
}

case "$1" in
  --once)
    trap 'rm -f "$SNAP" "$ORIGTMP"' EXIT
    trap 'rm -f "$SNAP" "$ORIGTMP"; exit 143' HUP INT TERM
    once ;;
  *)
    if [ -f "$PIDF" ]; then
      P=$(cat "$PIDF" 2>/dev/null)
      if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then exit 0; fi
    fi
    echo $$ > "$PIDF"
    if [ -d /sys/fs/cgroup/cpuset/low_prio_ui ]; then
      echo $$ > /sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs 2>/dev/null || true
    fi
    trap 'rm -f "$PIDF" "$SNAP" "$ORIGTMP"' EXIT
    trap 'rm -f "$PIDF" "$SNAP" "$ORIGTMP"; exit 143' HUP INT TERM
    while true; do
      [ -f "$D/disabled" ] && exit 0
      once
      sleep 5
    done ;;
esac
"""


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def ssh_ok(cmd, timeout=90):
    return mcu_mod.ssh_ok(cmd, timeout)


def tunnel_up():
    return mcu_mod.tunnel_up()


def _q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def _b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def _amd30012_prepare():
    """Patch and mount only the exact AMD 300.12 library; verify every stage."""
    xpin_state = EAP_DIR + "/.amd30012.xpin"
    cmd = (
        "H=$(sha256sum %s 2>/dev/null | awk '{print $1}'); "
        "if [ \"$H\" = '%s' ]; then "
        "mkdir -p /home/tesla/car-menu %s || exit 10; "
        "if [ \"$(sha256sum %s 2>/dev/null | awk '{print $1}')\" != '%s' ]; then "
        "cp -f %s %s || exit 11; "
        "printf '\\303' | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null || exit 12; "
        "fi; "
        "elif [ \"$H\" != '%s' ]; then echo OTHER; exit 0; fi; "
        "C=$(sha256sum %s 2>/dev/null | awk '{print $1}'); "
        "[ \"$C\" = '%s' ] || { echo PATCH_COPY_BAD; exit 13; }; "
        "chmod 755 %s || exit 14; "
        "if [ ! -f %s ]; then X=$(cat /sys/kernel/security/xpin/enforce 2>/dev/null); "
        "case \"$X\" in 0|1) echo \"$X\" > %s;; esac; fi; "
        "echo 0 > /sys/kernel/security/xpin/enforce 2>/dev/null || exit 15; "
        "if ! awk -v t='%s' '$2==t{found=1} END{exit !found}' /proc/mounts; then "
        "mount --bind %s %s || exit 16; "
        "mount -o remount,bind,exec,nosuid,nodev %s 2>/dev/null || exit 17; fi; "
        "M=$(awk -v t='%s' '$2==t{print $1}' /proc/mounts); "
        "[ \"$M\" = '%s' ] || { echo MOUNT_VERIFY_FAILED; exit 18; }; "
        "T=$(sha256sum %s 2>/dev/null | awk '{print $1}'); "
        "[ \"$T\" = '%s' ] || { echo TARGET_HASH_BAD; exit 19; }; echo AMD30012"
    ) % (AMD30012_LIB, AMD30012_ORIG_SHA, EAP_DIR, AMD30012_COPY, AMD30012_PATCHED_SHA,
         AMD30012_LIB, AMD30012_COPY, AMD30012_COPY, AMD30012_RESTART_OFF,
         AMD30012_PATCHED_SHA, AMD30012_COPY, AMD30012_PATCHED_SHA, AMD30012_COPY,
         xpin_state, xpin_state, AMD30012_LIB, AMD30012_COPY, AMD30012_LIB, AMD30012_LIB,
         AMD30012_LIB, AMD30012_COPY, AMD30012_LIB, AMD30012_PATCHED_SHA)
    ok, out, err = ssh_ok(cmd, timeout=60)
    return ok and (out or '').strip().endswith("AMD30012"), (out or err).strip()


def _amd30012_abort_prepare():
    """Undo a partial prepare: unmount only our copy and restore saved xpin state."""
    xpin_state = EAP_DIR + "/.amd30012.xpin"
    cmd = (
        "SRC=$(awk -v t='%s' '$2==t{print $1}' /proc/mounts); "
        "if [ \"$SRC\" = '%s' ]; then umount '%s' 2>/dev/null || umount -l '%s' 2>/dev/null || exit 24; fi; "
        "X=$(cat %s 2>/dev/null); case \"$X\" in 0|1) echo \"$X\" > /sys/kernel/security/xpin/enforce 2>/dev/null || exit 25;; esac; "
        "rm -f %s; R=$(sha256sum %s 2>/dev/null | awk '{print $1}'); "
        "[ \"$R\" = '%s' ] || { echo PREPARE_CLEANUP_VERIFY_FAILED; exit 26; }; echo PREPARE_CLEANUP_OK"
    ) % (AMD30012_LIB, AMD30012_COPY, AMD30012_LIB, AMD30012_LIB, xpin_state,
         xpin_state, AMD30012_LIB, AMD30012_ORIG_SHA)
    ok, out, err = ssh_ok(cmd, timeout=60)
    return ok and "PREPARE_CLEANUP_OK" in (out or ""), (out or err).strip()


def _amd30012_restore():
    """Remove the AMD restartProcess bind mount, restoring xpin only for AMD30012."""
    cmd = (
        "H=$(sha256sum %s 2>/dev/null | awk '{print $1}'); "
        "if [ \"$H\" = '%s' ]; then "
        "n=0; while awk -v t='%s' '$2==t{found=1} END{exit !found}' /proc/mounts; do "
        "umount '%s' 2>/dev/null || umount -l '%s' 2>/dev/null || break; "
        "n=$((n+1)); [ \"$n\" -gt 10 ] && break; done; "
        "rm -f %s; X=$(cat %s 2>/dev/null); case \"$X\" in 0|1) echo \"$X\" > /sys/kernel/security/xpin/enforce 2>/dev/null;; esac; rm -f %s; "
        "R=$(sha256sum %s 2>/dev/null | awk '{print $1}'); [ \"$R\" = '%s' ] || { echo RESTORE_VERIFY_FAILED; exit 20; }; "
        "echo AMD30012; else echo OTHER; fi"
    ) % (AMD30012_LIB, AMD30012_PATCHED_SHA, AMD30012_LIB, AMD30012_LIB, AMD30012_LIB, AMD30012_COPY,
         EAP_DIR + "/.amd30012.xpin", EAP_DIR + "/.amd30012.xpin", AMD30012_LIB, AMD30012_ORIG_SHA)
    ok, out, err = ssh_ok(cmd, timeout=60)
    return ok, (out or err).strip()


def _features_list(is_amd30012=True):
    # 默认带 AMD 300.12 项：apply() 会按真实构建传 is_amd30012（200.11 不带、避免被网关
    # 抹回触发重启循环）；直接渲染 keepalive（测试/工具）默认看到完整开关清单。
    return EAP_FEATURES + (EAP_FEATURES_AMD30012 if is_amd30012 else [])


def _features_str(is_amd30012=True):
    return " ".join("%s=%s" % (k, v) for k, v in _features_list(is_amd30012))


def _all_eap_keys(is_amd30012=True):
    keys = ["VAPI_autopilot"]
    keys.extend(k for k, _ in _features_list(is_amd30012))
    keys.extend(k for _opt, k, _ in EAP_OPTIONAL)
    return keys


def _keepalive_rendered(is_amd30012=True):
    keys_pat = "|".join(_all_eap_keys(is_amd30012))
    return (KEEPALIVE.replace("%EAP_DIR%", EAP_DIR)
            .replace("%EAP_PID%", EAP_PID)
            .replace("%LDVS%", LDVS)
            .replace("%EAP_FEATURES%", _features_str(is_amd30012))
            .replace("%EAP_ALL_KEYS%", keys_pat)
            .replace("%EAP_RESTORE_CASE%", keys_pat))


def status():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）"}
    cmd = (
        "echo __B__;"
        "echo \"eapdir=$([ -d %s ] && echo yes || echo no)\";"
        "echo \"ka=$([ -f %s ] && echo yes || echo no)\";"
        "echo \"dis=$([ -f %s ] && echo yes || echo no)\";"
        "echo \"hook=$(grep -c '%s' %s 2>/dev/null || echo 0)\";"
        "echo \"pid=$(cat %s 2>/dev/null)\";"
        "P=$(cat %s 2>/dev/null); [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null && echo running=yes || echo running=no;"
        "%s 2>/dev/null | awk -F, '"
        "$1==\"VAPI_autopilot\"{v=$2} "
        "$1==\"GUI_actuallySmartSummonAvailable\"{s=$2} "
        "$1==\"GUI_useAutopark2\"{a=$2} "
        "$1==\"VAPI_autopilotBase\"{b=$2} "
        "END{printf \"vapi=%%s\\nsummon=%%s\\nautopark=%%s\\nvbase=%%s\\n\",v,s,a,b}';"
        "echo \"vretry=$(cat %s/.vapi.retry 2>/dev/null)\";"
        "echo \"vgaveup=$([ -f %s/.vapi.gaveup ] && echo yes || echo no)\";"
        "echo __E__"
    ) % (EAP_DIR, EAP_SH, EAP_DISABLED, "eap-keepalive", FIXIP,
         EAP_PID, EAP_PID, LDVS, EAP_DIR, EAP_DIR)
    ok, o, e = ssh_ok(cmd, timeout=40)
    if not ok or "__B__" not in (o or ""):
        return {"ok": False, "msg": "读取车机状态失败：%s" % (e or "无输出")}
    body = o.split("__B__", 1)[1].split("__E__", 1)[0]
    d = {}
    for line in body.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    vapi = (d.get("vapi") or "").strip()
    nretry = (d.get("vretry") or "").strip()
    flags = {
        "eap_dir": d.get("eapdir") == "yes",
        "eap_installed": d.get("ka") == "yes",
        "eap_running": d.get("running") == "yes",
        "eap_hook": (d.get("hook") or "0").strip() not in ("", "0"),
        "eap_disabled": d.get("dis") == "yes",
        "eap_enhanced": vapi in ("Enhanced", "SelfDriving", "2", "3"),
        "eap_summon": (d.get("summon") or "") == "true",
        "eap_autopark": (d.get("autopark") or "") == "true",
        # VAPI_autopilot 被网关反复抹回 → keepalive 已按退避停手（避免 QtCar 重启循环）
        "eap_vapi_gaveup": (d.get("vgaveup") or "") == "yes",
        "eap_vapi_retry": int(nretry) if nretry.isdigit() else 0,
    }
    out = {"ok": True, "flags": flags, "raw": d}
    if flags["eap_vapi_gaveup"]:
        out["msg"] = ("VAPI_autopilot 被网关反复抹回 Basic，keepalive 已按退避停手（写一次就会触发 "
                      "QtCar 重启，避免循环重启）。要彻底解决：先开 B 区 summon「配置变化不自动重启」"
                      "再重开 EAP，或直接停用 EAP。")
    return out


def _install_autostart_hook():
    """在 /home/tesla/fixip.sh 最后一行 exit 0 之前插入 EAP keepalive 启动块（若无末行 exit 0 则追加，幂等）。

    注意：fixip.sh 末行是 `exit 0` —— 直接 `>>` 追加会落在 exit 0 之后永远执行不到，
    必须插在最后一个 `exit 0` 之前（用 awk 一行插入；块内容经 base64 传输避免转义坑）。
    """
    block = (
        "%s\n"
        "# 不含 disabled 就拉起 eap-keepalive（无 EAP 模块 → sdv 开关法）\n"
        "if [ ! -f %s/disabled ] && [ -f %s ]; then\n"
        "  PID=$(cat %s 2>/dev/null)\n"
        "  if [ -z \"$PID\" ] || ! kill -0 \"$PID\" 2>/dev/null; then\n"
        "    setsid /bin/sh %s >>%s 2>&1 </dev/null &\n"
        "  fi\n"
        "fi\n"
        "%s\n"
        % (HOOK_BEGIN, EAP_DIR, EAP_SH, EAP_PID, EAP_SH, EAP_LOG, HOOK_END)
    )
    awk_prog = (
        "{ lines[NR]=$0; if ($0 ~ /^[[:space:]]*exit[[:space:]]+0[[:space:]]*$/) le=NR } "
        "END { "
        "tail=(le>0); "
        "for (i=le+1; i<=NR; i++) if (lines[i] !~ /^[[:space:]]*$/) { tail=0; break } "
        "if (tail) { "
        "  for (i=1; i<le; i++) print lines[i]; "
        "  while ((getline h < bf) > 0) print h; close(bf); "
        "  for (i=le; i<=NR; i++) print lines[i]; "
        "} else { "
        "  for (i=1; i<=NR; i++) print lines[i]; "
        "  while ((getline h < bf) > 0) print h; close(bf); "
        "} }"
    )
    cmd = (
        "if [ -f %s ] && grep -qF %s %s; then echo already; "
        "elif [ -f %s ]; then "
        "printf '%%s' %s | base64 -d > /tmp/eap.hook.tmp "
        "&& awk -v bf=/tmp/eap.hook.tmp %s %s > /tmp/fixip.sh.tmp "
        "&& cat /tmp/fixip.sh.tmp > %s "
        "&& rm -f /tmp/fixip.sh.tmp /tmp/eap.hook.tmp "
        "&& echo inserted; "
        "else printf '#!/bin/sh\\n' > %s && printf '%%s' %s | base64 -d >> %s && chmod 755 %s && echo appended; fi"
        % (FIXIP, _q(HOOK_BEGIN), FIXIP, FIXIP, _q(_b64(block)),
           _q(awk_prog), FIXIP, FIXIP, FIXIP, _q(_b64(block)), FIXIP, FIXIP)
    )
    ok, o, e = ssh_ok(cmd, timeout=30)
    return ok, (o or e).strip()


def _remove_autostart_hook():
    ok, o, e = ssh_ok(
        "if [ -f %s ]; then awk -v b='%s' -v e='%s' "
        "'$0==b{st=1;next} $0==e{st=0;next} st==0{print}' %s > /tmp/fixip.sh.tmp "
        "&& cat /tmp/fixip.sh.tmp > %s && rm -f /tmp/fixip.sh.tmp && echo removed; fi"
        % (FIXIP, HOOK_BEGIN, HOOK_END, FIXIP, FIXIP), timeout=30)
    return ok, (o or e).strip()


def apply(do_autostart=True):
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []

    # Detect the exact 300.12 library before any DataValue write. Other builds
    # require the separately validated summon no-restart patch as a prerequisite.
    is_amd30012, amd_detail = _amd30012_prepare()
    if not is_amd30012 and amd_detail != "OTHER":
        clean_ok, clean_detail = _amd30012_abort_prepare()
        return {"ok": False, "msg": "AMD 300.12 适配准备/校验失败，未写入 EAP：%s" % amd_detail,
                "steps": [{"step": "AMD 300.12 补丁校验", "ok": False, "detail": amd_detail},
                          {"step": "恢复 prepare 部分状态", "ok": clean_ok, "detail": clean_detail}]}
    if not is_amd30012:
        try:
            import car_patch
            guard = car_patch.status(["summon"])
            summon = guard.get("groups", {}).get("summon", {}) if guard.get("ok") else {}
        except Exception as exc:
            summon = {}
            guard_error = str(exc)
        else:
            guard_error = "无法读取 summon 状态"
        if summon.get("state") != "on" or not summon.get("mounted"):
            return {"ok": False,
                    "msg": "EAP 未启用：非 AMD 300.12 构建必须先确认 summon‘配置变化不自动重启’补丁已匹配并挂载",
                    "steps": [{"step": "summon 重启保护预检", "ok": False,
                               "detail": guard_error if not summon else
                                        "state=%s mounted=%s" % (summon.get("state"), summon.get("mounted"))}]}
        steps.append({"step": "summon 重启保护预检", "ok": True, "detail": "已匹配并挂载"})
    else:
        steps.append({"step": "AMD 300.12 重启补丁预检", "ok": True, "detail": "精确 SHA-256 与挂载回读通过"})

    ka = _keepalive_rendered(is_amd30012)
    # 先停旧的常驻进程再清退避标记，避免旧进程在 rm 与 kill 之间醒来把 .vapi.gaveup 重新写回（TOCTOU 竞态）
    stop_cmd = (
        "P=$(cat %s 2>/dev/null); "
        "if [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null; then "
        "  kill \"$P\" 2>/dev/null || true; "
        "  i=0; while [ $i -lt 30 ] && kill -0 \"$P\" 2>/dev/null; do sleep 0.1 2>/dev/null || sleep 1; i=$((i+1)); done; "
        "fi; rm -f %s" % (EAP_PID, EAP_PID)
    )
    # 写目录 + keepalive 脚本（base64 避免引号/换行转义坑）；重启用时清掉上次的退避计数，保留用户已有 eap.conf
    cmd = ("%s; mkdir -p %s && printf '%%s' %s | base64 -d > %s && chmod 755 %s && "
           "rm -f %s %s/.vapi.retry %s/.vapi.next %s/.vapi.gaveup && "
           "( [ -f %s ] || printf '%%s' %s | base64 -d > %s ) && echo ok"
           % (stop_cmd, EAP_DIR, _q(_b64(ka)), EAP_SH, EAP_SH, EAP_DISABLED,
              EAP_DIR, EAP_DIR, EAP_DIR,
              EAP_CONF, _q(_b64("# no_confirm_ulc=false\nspeed_limit_from_signs=false\n")), EAP_CONF))
    ok, o, e = ssh_ok(cmd, timeout=60)
    steps.append({"step": "写入 eap-keepalive.sh / eap.conf", "ok": ok and "ok" in (o or ""),
                  "detail": (o or e).strip()[-200:]})
    if not ok:
        if is_amd30012:
            _amd30012_restore()
            ssh_ok("sv start qtcar 2>/dev/null; sv start qtcar-vehicle 2>/dev/null", timeout=30)
        return {"ok": False, "msg": "写入 keepalive 失败：%s" % e, "steps": steps}

    if is_amd30012:
        ok, o, e = ssh_ok("sv stop qtcar 2>/dev/null; sv stop qtcar-vehicle 2>/dev/null; "
                          "sv force-stop qtcar 2>/dev/null; sv force-stop qtcar-vehicle 2>/dev/null; "
                          "sleep 2; echo stopped", timeout=30)
        steps.append({"step": "暂停 QtCar/QtCarVehicle", "ok": ok,
                      "detail": (o or e).strip()[-200:]})
        if not ok:
            _amd30012_restore()
            ssh_ok("sv start qtcar 2>/dev/null; sv start qtcar-vehicle 2>/dev/null", timeout=30)
            return {"ok": False, "msg": "暂停 QtCar 服务失败，已撤销 AMD 适配并尝试恢复服务", "steps": steps}

    # 先手动跑一轮 once（不启动常驻循环），保证立刻生效
    ok, o, e = ssh_ok(
        "/bin/sh %s --once >/dev/null 2>&1; "
        "%s 2>/dev/null | grep -E '^(VAPI_autopilot|VAPI_autopilotBase|FEATURE_dasLaneSupportSystemEnabled|"
        "FEATURE_dasDriveOnNavEnabled|FEATURE_dasDriveOnNavMapsOkay|FEATURE_enableTeslaLanePositionAlgo|"
        "FEATURE_useWayLaneProb|FEATURE_actuallySmartSummonEnabled|FEATURE_teslaAutoparkDisabled),' "
        % (EAP_SH, LDVS), timeout=90)
    got = {}
    for line in (o or "").splitlines():
        if "," in line:
            k, _, v = line.partition(",")
            got[k.strip()] = v.strip()
    expected = dict(_features_list(is_amd30012))
    expected["VAPI_autopilot"] = "Enhanced"
    applied_ok = all(got.get(k) == v for k, v in expected.items())
    steps.append({"step": "立即应用一轮（VAPI_autopilot / EAP 开关）", "ok": applied_ok,
                  "detail": "; ".join("%s=%s%s" % (k, got.get(k, "<missing>"),
                      " (expected %s)" % expected[k] if got.get(k) != expected[k] else "")
                      for k in sorted(expected))[-500:]})

    if not applied_ok:
        rollback = revert()
        return {"ok": False,
                "msg": "EAP DataValue 回读未达到目标值，已停止启动 keepalive 并执行回滚",
                "steps": steps, "rollback": rollback}

    # 启动常驻（setsid，不占 ssh 会话）。
    # 上面刚写了新脚本，但旧脚本起的常驻进程内存里还是旧逻辑（比如没有 VAPI 退避），
    # 遇到「进程还活着」不能只说 already —— 必须先杀掉旧进程再拉起，否则新版永不生效。
    ok, o, e = ssh_ok(
        "if [ -f %s ]; then echo disabled; exit 0; fi; "
        "P=$(cat %s 2>/dev/null); "
        "if [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null; then kill \"$P\" 2>/dev/null; sleep 1; fi; "
        "rm -f %s; setsid /bin/sh %s >>%s 2>&1 </dev/null & sleep 1; "
        "P=$(cat %s 2>/dev/null); [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null && echo launched || { echo launch_failed; exit 21; }"
        % (EAP_DISABLED, EAP_PID, EAP_PID, EAP_SH, EAP_LOG, EAP_PID), timeout=60)
    steps.append({"step": "重启 eap-keepalive 常驻（加载新脚本）",
                  "ok": "launched" in (o or ""),
                  "detail": (o or e).strip()[-200:]})

    if is_amd30012:
        import mcu_mod
        for svc in ("qtcar", "qtcar-vehicle"):
            ok, o, e = ssh_ok(("sv start %s 2>/dev/null || sv restart %s 2>/dev/null; " % (svc, svc)) +
                              mcu_mod._service_health_command(svc, initial_wait=3), timeout=60)
            healthy = ok and mcu_mod._service_is_running(o)
            steps.append({"step": "启动并稳定性验证 %s" % svc, "ok": healthy,
                          "detail": (o or e).strip()[-200:] or "服务未报告稳定 run 状态"})

    if do_autostart:
        hok, hdet = _install_autostart_hook()
        steps.append({"step": "写开机自启钩子（fixip.sh）", "ok": hok,
                      "detail": hdet[:200]})

    ok2, o2, e2 = ssh_ok("%s 2>/dev/null | grep -E '^(VAPI_autopilot|GUI_actuallySmartSummonAvailable|GUI_useAutopark2),'" % LDVS,
                         timeout=40)
    steps.append({"step": "回读 VAPI/GUI", "ok": bool((o2 or "").strip()),
                  "detail": (o2 or e2).strip()[-200:]})

    bad = [s for s in steps if not s["ok"]]
    if bad:
        rollback = revert()
        return {"ok": False, "msg": "EAP 启用/服务稳定性验证失败，已执行回滚：%s"
                % ", ".join(s["step"] for s in bad), "steps": steps, "rollback": rollback}
    try:
        import trs_state
        trs_state.set_flag("eap", True)
    except Exception:
        pass
    return {"ok": True,
            "msg": "EAP 已启用（无模块·sdv 开关法）。keepalive 每 5 秒保持；车机重启后由 fixip.sh 自动拉起。",
            "steps": steps}


def revert():
    """停 keepalive、按 original.properties 还原、删启动钩子、留 disabled。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []

    # 先置 disabled 再停 keepalive 并等待退出（必要时 kill -9），防止在途 once() 竞态覆盖还原结果
    ok, o, e = ssh_ok(
        "mkdir -p %s && : > %s; "
        "P=$(cat %s 2>/dev/null); "
        "if [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null; then "
        "  kill \"$P\" 2>/dev/null || true; "
        "  i=0; while [ $i -lt 5 ] && kill -0 \"$P\" 2>/dev/null; do sleep 1; i=$((i+1)); done; "
        "  kill -0 \"$P\" 2>/dev/null && grep -qa 'eap-keepalive' \"/proc/$P/cmdline\" 2>/dev/null && kill -9 \"$P\" 2>/dev/null || true; "
        "fi; rm -f %s; echo stopped"
        % (EAP_DIR, EAP_DISABLED, EAP_PID, EAP_PID), timeout=30)
    steps.append({"step": "停止 eap-keepalive", "ok": ok, "detail": (o or e).strip()})

    # 仅还原 EAP 管理的键（不碰其它 FEATURE_*，避免误冲用户/A区配置与超时）。
    # 旧版 original.properties 只记了当时管理的键（10 键）；后来新增的键（VAPI_autopilotBase）
    # 没有原值记录：这类键不盲写 "恢复"，而是单独报「未恢复项」。
    # 逐项校验：值必须非空、sdv 写入成功（返回 0）才算该项已还原；最后一行没有换行符也要
    # 处理；读不到/写失败的键都算未恢复，不允许「写失败仍报成功」。
    # 还原键集合 = 200.11 基础键 + AMD 300.12 的 VAPI_autopilotBase：这样旧备份里有该键就还原，
    # 没有就报「未恢复项」；不会因为当前是 200.11 就把它排除在外。
    _restore_keys = _all_eap_keys(True)
    keys_case = "|".join(_restore_keys)
    restore_sh = (
        # 逐行读 k=v（兼容末行无换行：用 || [ -n "$k" ] 补读）
        "while IFS='=' read -r k v || [ -n \"$k\" ]; do "
        "[ -n \"$k\" ] || continue; "
        "case \"$k\" in %s) ;; *) continue ;; esac; "
        # 空值：跳过（不算还原）
        "if [ -z \"$v\" ]; then printf 'EMPTY %%s\\n' \"$k\"; continue; fi; "
        "if [ \"$k\" = VAPI_autopilot ]; then case \"$v\" in "
        "None) v=0;; Highway) v=1;; Basic) v=4;; Enhanced) v=2;; SelfDriving) v=3;; esac; fi; "
        "if %s \"$k\" \"$v\" >/dev/null 2>&1; then printf 'RESTORED %%s\\n' \"$k\"; "
        "else printf 'FAILED %%s\\n' \"$k\"; fi; "
        "done < %s; "
        # 列出备份里没有出现的管理键（未恢复项）
        "for want in %s; do grep -q \"^$want=\" %s || printf 'MISSING %%s\\n' \"$want\"; done; "
        "echo restored"
        % (keys_case, SDV, EAP_ORIG, " ".join(_restore_keys), EAP_ORIG))
    ok, o, e = ssh_ok(
        "if [ -f %s ] && [ -s %s ]; then %s; else echo no_orig; fi"
        % (EAP_ORIG, EAP_ORIG, restore_sh), timeout=90)
    out_r = (o or "")
    no_orig = "no_orig" in out_r
    missing_keys = [ln.split(" ", 1)[1].strip()
                    for ln in out_r.splitlines() if ln.startswith("MISSING ")]
    failed_keys = [ln.split(" ", 1)[1].strip()
                   for ln in out_r.splitlines() if ln.startswith("FAILED ")]
    empty_keys = [ln.split(" ", 1)[1].strip()
                  for ln in out_r.splitlines() if ln.startswith("EMPTY ")]
    restored_keys = [ln.split(" ", 1)[1].strip()
                     for ln in out_r.splitlines() if ln.startswith("RESTORED ")]
    det = (out_r or e or "").strip()
    notes = []
    if missing_keys:
        notes.append("未恢复项（旧备份缺少原值，未写入）：%s" % ", ".join(missing_keys))
    if empty_keys:
        notes.append("未恢复项（备份值为空）：%s" % ", ".join(empty_keys))
    if failed_keys:
        notes.append("写入失败：%s" % ", ".join(failed_keys))
    if notes:
        det = "；".join(notes) + "；" + det
    # 该步成功的条件：SSH 成功、有备份、且没有任何键写入失败（至少成功还原一个键）。
    # 完全没有原始备份（文件不存在或为空）→ 失败；备份里全是空值/无效键 → 也没有还原成功 → 失败。
    if no_orig:
        det = "没有原始备份 original.properties（不存在或为空），无法还原原值；" + det
    elif not restored_keys and not failed_keys:
        det = "备份里没有可还原的 EAP 键；" + det
    step_ok = bool(ok and not no_orig and not failed_keys and restored_keys)
    steps.append({"step": "还原 original.properties 原值", "ok": step_ok,
                  "detail": det[-300:]})

    hok, hdet = _remove_autostart_hook()
    steps.append({"step": "移除开机自启钩子", "ok": hok, "detail": hdet[:200]})

    ok, o, e = ssh_ok("mkdir -p %s && : > %s && rm -f %s/.vapi.retry %s/.vapi.next %s/.vapi.gaveup "
                      "&& echo done" % (EAP_DIR, EAP_DISABLED, EAP_DIR, EAP_DIR, EAP_DIR), timeout=30)
    steps.append({"step": "置 disabled（哨兵）", "ok": ok, "detail": (o or e).strip()})

    rok, rdet = _amd30012_restore()
    steps.append({"step": "还原 AMD 300.12 QtCar 重启补丁", "ok": rok,
                  "detail": rdet[:200]})
    if "AMD30012" in rdet:
        ssh_ok("sv restart qtcar 2>/dev/null; sv restart qtcar-vehicle 2>/dev/null; echo restarted", timeout=30)

    bad = [s for s in steps if not s["ok"]]
    if not bad:
        # 清除启用记录也要看结果：写失败就报出来（旧记录还在，后续一键恢复判断会不准）
        rec_ok = False
        try:
            import trs_state
            rec_ok = bool(trs_state.set_flag("eap", False))
        except Exception:
            rec_ok = False
        if not rec_ok:
            steps.append({"step": "更新恢复记录（eap=false）", "ok": False,
                          "detail": "状态记录写入失败：trs_state 不可用或写盘失败"})
            bad = [s for s in steps if not s["ok"]]
    if bad:
        msg = "有步骤失败：%s" % ", ".join(s["step"] for s in bad)
    elif missing_keys or empty_keys:
        notrun = ", ".join(missing_keys + empty_keys)
        msg = "EAP keepalive 已停用；部分项目无原始备份未恢复：%s" % notrun
    else:
        msg = "EAP keepalive 已停用并还原原值"
    return {"ok": not bad, "msg": msg, "steps": steps}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    a = ap.parse_args()
    if a.status:
        emit(status())
    elif a.apply:
        emit(apply())
    elif a.revert:
        emit(revert())
    else:
        emit({"ok": False, "msg": "需要 --status / --apply / --revert 之一"})


if __name__ == "__main__":
    main()
