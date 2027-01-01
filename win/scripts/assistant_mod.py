#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包语音控车后端：官方开关 + 本地控车桥（doubao_bridge）。

开关部分
  启用 = 把 /var/etc/features/grok 改名成 grok.bak_<ts> 留备份 → car-assist 启动
  参数由 --ass=grok 变 --ass=doubao（DV GUI_assistant=doubao）；建
  /var/etc/features/speechrec 拉起 qtcar-speechrecognizer；补
  /run/appstore/run-modes/sentry/ 下四个语音服务的软链（/run 是 tmpfs，重启后
  要重做）。
  禁用 = 把 grok 备份改回原名、删 speechrec 特征、重启 car-assist。

控车桥部分（为什么需要）
  CN 云端对豆包只回语音，从不给 car-assist 下发 handle_commands（实测
  updateGrokResponse 的 action_name 恒为 askGrokResponse，文本
  "我现在还不会做这个，你可以试试用车机语音助手来操作"）。车机上那 6 套
  com.tesla.CarAssist{HVAC,Controls,NavigationV2,Media,Phone} D-Bus 服务端
  是完好的，所以 doubao_bridge 本地听 updateUserRequest 的 ASR 文本，自己
  调车控接口再 TextToSpeech 播报；STW_rightTop 长按 ≥650ms 触发
  VoiceButtonPressed + GrokModeEngaged("doubao")。

子命令：
  --status              车机侧现状（DV + features + 服务 + 桥 + runlevel 软链）
  --apply               启用豆包语音（含桥）
  --revert              禁用豆包语音（还原 grok、停桥）
"""
import os
import sys
import json
import base64
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402

FEATURES = "/var/etc/features"
GROK = FEATURES + "/grok"
DOUBAO = FEATURES + "/doubao"
SPEECHREC = FEATURES + "/speechrec"
SENTRY = "/run/appstore/run-modes/sentry"
SERVICES = ["car-assist", "wake-word", "qtcar-speechrecognizer", "tesla-tts-service"]

BRIDGE_DIR = "/home/thirdparty/doubao-bridge"
BRIDGE_SH = BRIDGE_DIR + "/doubao_bridge.sh"
BRIDGE_LOG = BRIDGE_DIR + "/bridge.log"
BRIDGE_PID = "/tmp/doubao_bridge.pid"
FIXIP = "/home/tesla/fixip.sh"
HOOK_BEGIN = "# === doubao-bridge autostart (tesla-rootssh) ==="
HOOK_END = "# === end doubao-bridge autostart ==="
LDVS = "/usr/local/bin/ldvs"

# 状态回读的 DV：只读这几个，别把 ldvs 全量拉回来（1000+ 行）
STATUS_KEYS = [
    "GUI_assistant", "GUI_carAssistState", "GUI_carAssistErrorCode",
    "GUI_carAssistMicError", "GUI_wakeWordEnabled",
]


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def _q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def _b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def status():
    keys = "|".join(STATUS_KEYS)
    cmd = (
        "echo __B__; "
        "%s 2>/dev/null | grep -E '^(%s),'; "
        "for f in grok doubao speechrec; do "
        "[ -f %s/$f ] && echo \"feat_$f=yes\" || echo \"feat_$f=no\"; done; "
        "echo \"grokbak=$(ls -1 %s/grok.bak_* 2>/dev/null | wc -l)\"; "
        "for s in %s; do "
        "st=$(sv status $s 2>&1 | head -1 | cut -d: -f1); echo \"sv_$s=$st\"; "
        "[ -e %s/$s ] && echo \"sl_$s=yes\" || echo \"sl_$s=no\"; "
        "done; "
        "echo \"assistant_api=$(/usr/local/bin/lv GUI_assistant 2>/dev/null)\"; "
        "[ -f %s ] && echo bsh=yes || echo bsh=no; "
        "P=$(cat %s 2>/dev/null); "
        "if [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null; then echo brun=yes; else echo brun=no; fi; "
        "grep -q '%s' %s 2>/dev/null && echo bhook=yes || echo bhook=no; "
        "echo \"blast=$(tail -1 %s 2>/dev/null | cut -c1-120)\"; "
        "echo __E__"
    ) % (LDVS, keys, FEATURES, FEATURES, " ".join(SERVICES), SENTRY,
         BRIDGE_SH, BRIDGE_PID, HOOK_BEGIN, FIXIP, BRIDGE_LOG)
    ok, o, e = mcu_mod.ssh_ok(cmd, timeout=40)
    if not ok or "__B__" not in (o or ""):
        return {"ok": False, "msg": "读取车机状态失败：%s" % ((e or o or "").strip()[:200]),
                "flags": {}, "raw": {}}
    body = o.split("__B__", 1)[1].split("__E__", 1)[0]
    d = {}
    for line in body.splitlines():
        if "," in line and "=" not in line.split(",")[0]:
            k, _, v = line.partition(",")
            d[k.strip()] = v.strip()
        elif "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    # assistant_api 来自 lv（带引号），统一去掉引号
    d["GUI_assistant"] = (d.get("assistant_api") or d.get("GUI_assistant") or "").strip('"')

    def truthy(k):
        return (d.get(k) or "").strip().lower() in ("true", "yes", "1")

    flags = {
        "assistant_doubao": d.get("GUI_assistant") == "doubao",
        "grok_on": d.get("feat_grok") == "yes",
        "doubao_feature": d.get("feat_doubao") == "yes",
        "speechrec": d.get("feat_speechrec") == "yes",
        "grok_backup": (d.get("grokbak") or "0").isdigit() and int(d.get("grokbak") or 0) > 0,
        "car_assist_running": d.get("sv_car-assist") == "run",
        "wake_word_running": d.get("sv_wake-word") == "run",
        "speechrec_running": d.get("sv_qtcar-speechrecognizer") == "run",
        "tts_running": d.get("sv_tesla-tts-service") == "run",
        "sentry_links": all(d.get("sl_" + s) == "yes" for s in SERVICES),
        "mic_error": truthy("GUI_carAssistMicError"),
        "wakeword_enabled": truthy("GUI_wakeWordEnabled"),
        "voice_error": (d.get("GUI_carAssistState") or "") == "Error",
        "bridge_installed": d.get("bsh") == "yes",
        "bridge_running": d.get("brun") == "yes",
        "bridge_hook": d.get("bhook") == "yes",
    }
    msg = ("豆包语音控车：%s｜%s｜car-assist %s｜语音识别 %s｜唤醒词 %s｜控车桥 %s"
           % ("豆包" if flags["assistant_doubao"] else ("grok" if flags["grok_on"] else "未知"),
              "speechrec 特征已开" if flags["speechrec"] else "无 speechrec 特征",
              d.get("sv_car-assist") or "?",
              d.get("sv_qtcar-speechrecognizer") or "?",
              d.get("sv_wake-word") or "?",
              "运行中" if flags["bridge_running"] else
              ("已安装未运行" if flags["bridge_installed"] else "未安装")))
    return {"ok": True, "msg": msg, "flags": flags, "raw": d}


def _install_autostart_hook():
    """在 /home/tesla/fixip.sh 里确保存在 doubao_bridge 启动块（幂等）。

    fixip.sh 末行是 `exit 0`：直接 `>>` 追加会落在 exit 0 之后永远执行不到，
    必须插在最后一个 `exit 0` 之前（同 eap_mod 的 awk 一行插入）。
    """
    block = (
        "%s\n"
        "# 有 bridge 脚本就拉起（/run 是 tmpfs，重启后 PID 文件消失）\n"
        "if [ -f %s ] && [ ! -f %s/disabled ]; then\n"
        "  PID=$(cat %s 2>/dev/null)\n"
        "  if [ -z \"$PID\" ] || ! kill -0 \"$PID\" 2>/dev/null; then\n"
        "    setsid /bin/sh %s >>%s 2>&1 </dev/null &\n"
        "  fi\n"
        "fi\n"
        "%s"
        % (HOOK_BEGIN, BRIDGE_SH, BRIDGE_DIR, BRIDGE_PID, BRIDGE_SH, BRIDGE_LOG, HOOK_END)
    )
    esc = block.replace("\\", "\\\\").replace("\n", "\\n").replace("'", "'\\''")
    cmd = (
        "if [ -f %s ] && grep -q '%s' %s; then echo already; "
        "else awk -v blk=%s '"
        "{ lines[NR]=$0; if ($0 ~ /^[ \\t]*exit 0[ \\t]*$/) last=NR } "
        "END { for(i=1;i<=NR;i++){ if(i==last) printf \"%%s\\n\", blk; print lines[i] } "
        "if(last==0) printf \"%%s\\n\", blk }' %s > /tmp/fixip.sh.new "
        "&& cat /tmp/fixip.sh.new > %s && rm -f /tmp/fixip.sh.new && echo inserted; fi"
        % (FIXIP, HOOK_BEGIN, FIXIP, _q(esc), FIXIP, FIXIP))
    ok, o, e = mcu_mod.ssh_ok(cmd, timeout=30)
    return ok, (o or e).strip()


def _remove_autostart_hook():
    ok, o, e = mcu_mod.ssh_ok(
        "if [ -f %s ]; then awk -v b='%s' -v e='%s' "
        "'$0==b{st=1;next} $0==e{st=0;next} st==0{print}' %s > /tmp/fixip.sh.tmp "
        "&& cat /tmp/fixip.sh.tmp > %s && rm -f /tmp/fixip.sh.tmp && echo removed; fi"
        % (FIXIP, HOOK_BEGIN, HOOK_END, FIXIP, FIXIP), timeout=30)
    return ok, (o or e).strip()


# 杀 bridge 只按 /proc 里的 cmdline 精确匹配，绝不能用 pkill -f：
#   · pkill -f 会把本 ssh 自己的 sh -c（命令行里就含 doubao_bridge.sh 字样）一起杀掉
#   · 所以先把「命令原文」排除在外（只认应以 /bin/sh ./doubao_bridge.sh 开头的进程）
_KILL_BRIDGE = (
    "SELF=$$; for p in $(ls /proc | grep -E '^[0-9]+$'); do "
    "[ \"$p\" = \"$SELF\" ] && continue; "
    "c=$(tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null); "
    "case \"$c\" in "
    "'/bin/sh ./doubao_bridge.sh '*|'gdbus monitor --system --dest com.tesla.CarAssist '*) "
    "kill $p 2>/dev/null;; esac; done; sleep 1; "
    "if [ -f %s ]; then P=$(cat %s 2>/dev/null); "
    "[ -n \"$P\" ] && kill -9 $P 2>/dev/null; fi; echo killed"
) % (BRIDGE_PID, BRIDGE_PID)


def apply():
    if not mcu_mod.tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）", "steps": []}
    steps = []

    ok, o, e = mcu_mod.ssh_ok("test -w %s && echo ok" % FEATURES, timeout=20)
    steps.append({"step": "检查 /var/etc/features 可写", "ok": "ok" in (o or ""),
                  "detail": (o or e).strip()[:200]})

    # 1) sentry runlevel 软链（/run tmpfs，重启后要重做；跟原厂 /etc/sv 只读目录无关）
    links = (
        "n=0; for s in %s; do if [ -e %s/$s ]; then n=$((n+1)); "
        "elif [ -d /etc/sv/$s ]; then ln -s /etc/sv/$s %s/$s 2>/dev/null && n=$((n+1)); fi; done; "
        "echo $n"
    ) % (" ".join(SERVICES), SENTRY, SENTRY)
    ok, o, e = mcu_mod.ssh_ok(links, timeout=30)
    n = (o or "").strip()[-1:] or "0"
    steps.append({"step": "sentry runlevel 补语音服务软链", "ok": n == str(len(SERVICES)),
                  "detail": "%s/%d 个链接就位" % (n, len(SERVICES))})

    # 2) 豆包开关：grok 改名留备份 → car-assist 启动参数变 --ass=doubao
    switch = (
        "cd %s || exit 1; "
        "if [ -f grok ]; then mv grok grok.bak_$(date +%%s) && echo renamed; "
        "elif ls grok.bak_* >/dev/null 2>&1; then echo already; "
        "else echo no_grok; fi; "
        "[ -f doubao ] || : > doubao; echo doubao_ok"
    ) % FEATURES
    ok, o, e = mcu_mod.ssh_ok(switch, timeout=30)
    out = (o or "").strip()
    steps.append({"step": "豆包开关（grok → grok.bak_<ts>）", "ok": "doubao_ok" in out,
                  "detail": out.replace("\n", " ")[:200]})

    # 3) speechrec 特征（qtcar-speechrecognizer 的 run 脚本按它决定起不起）
    ok, o, e = mcu_mod.ssh_ok(
        "[ -f %s ] || : > %s; [ -f %s ] && echo ok" % (SPEECHREC, SPEECHREC, SPEECHREC), timeout=20)
    steps.append({"step": "启用 speechrec 特征文件", "ok": "ok" in (o or ""),
                  "detail": (o or e).strip()[:120]})

    # 4) 拉起语音服务 + 重启 car-assist 让 --ass=doubao 生效
    ok, o, e = mcu_mod.ssh_ok(
        "for s in wake-word qtcar-speechrecognizer tesla-tts-service; do sv start $s 2>/dev/null; done; "
        "sv restart car-assist; sleep 3; sv status car-assist 2>&1 | head -1", timeout=60)
    st = (o or "").strip()
    steps.append({"step": "重启 car-assist（换 --ass=doubao）", "ok": "run:" in st,
                  "detail": st[-200:]})

    ok, o, e = mcu_mod.ssh_ok("/usr/local/bin/lv GUI_assistant 2>/dev/null", timeout=20)
    got = (o or "").strip().strip('"')
    steps.append({"step": "回读 GUI_assistant", "ok": got == "doubao",
                  "detail": got or (e or "").strip()[:120]})

    # 5) 控车桥：写脚本 → 重启常驻 → 开机自启钩子
    cmd = ("mkdir -p %s && printf '%%s' %s | base64 -d > %s && chmod 755 %s && "
           "rm -f %s/disabled && sh -n %s && echo ok"
           % (BRIDGE_DIR, _q(_b64(BRIDGE_SH_TEXT)), BRIDGE_SH, BRIDGE_SH,
              BRIDGE_DIR, BRIDGE_SH))
    ok, o, e = mcu_mod.ssh_ok(cmd, timeout=60)
    steps.append({"step": "写入 doubao_bridge.sh（本地控车桥）", "ok": "ok" in (o or ""),
                  "detail": (o or e).strip()[-200:]})

    ok, o, e = mcu_mod.ssh_ok(
        "%s; cd %s && setsid /bin/sh ./doubao_bridge.sh >>%s 2>&1 </dev/null & sleep 2; "
        "P=$(cat %s 2>/dev/null); "
        "if [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null; then echo launched; else echo launch_failed; fi"
        % (_KILL_BRIDGE, BRIDGE_DIR, BRIDGE_LOG, BRIDGE_PID), timeout=60)
    steps.append({"step": "启动 doubao_bridge 常驻", "ok": "launched" in (o or ""),
                  "detail": (o or e).strip()[-200:]})

    hok, hdet = _install_autostart_hook()
    steps.append({"step": "写开机自启钩子（fixip.sh）", "ok": hok, "detail": hdet[:200]})

    bad = [s for s in steps if not s["ok"]]
    msg = ("豆包语音已启用：car-assist --ass=doubao，speechrec 特征已开，四个语音服务就位；"
           "控车桥 doubao_bridge 已在跑（云端不下发车控 → 本地解析 ASR 文本调车控 D-Bus + 播报）。"
           if not bad else
           "有步骤失败：%s" % ", ".join(s["step"] for s in bad))
    return {"ok": not bad, "msg": msg, "steps": steps}


def revert():
    if not mcu_mod.tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）", "steps": []}
    steps = []

    # 1) grok 备份改回原名（多个备份时用最新的那个）
    cmd = (
        "cd %s || exit 1; "
        "B=$(ls -1t grok.bak_* 2>/dev/null | head -1); "
        "if [ -f grok ]; then echo already; "
        "elif [ -n \"$B\" ]; then mv \"$B\" grok && echo restored; "
        "else echo no_backup; fi"
    ) % FEATURES
    ok, o, e = mcu_mod.ssh_ok(cmd, timeout=30)
    det = (o or "").strip()
    steps.append({"step": "还原 grok 开关（grok.bak_* → grok）", "ok": det in ("restored", "already"),
                  "detail": det[:200]})

    # 2) 删 speechrec 特征（回到看不到语音识别的状态）
    ok, o, e = mcu_mod.ssh_ok("rm -f %s && echo ok" % SPEECHREC, timeout=20)
    steps.append({"step": "删除 speechrec 特征文件", "ok": "ok" in (o or ""),
                  "detail": (o or e).strip()[:120]})

    ok, o, e = mcu_mod.ssh_ok("sv restart car-assist; sleep 3; sv status car-assist 2>&1 | head -1",
                              timeout=60)
    st = (o or "").strip()
    steps.append({"step": "重启 car-assist", "ok": "run:" in st, "detail": st[-200:]})

    ok, o, e = mcu_mod.ssh_ok("/usr/local/bin/lv GUI_assistant 2>/dev/null", timeout=20)
    got = (o or "").strip().strip('"')
    steps.append({"step": "回读 GUI_assistant", "ok": got == "grok", "detail": got or ""})

    # 3) 停桥并卸载（含自启钩子）
    ok, o, e = mcu_mod.ssh_ok(_KILL_BRIDGE, timeout=40)
    steps.append({"step": "停止 doubao_bridge", "ok": "killed" in (o or ""),
                  "detail": (o or e).strip()[:200]})

    hok, hdet = _remove_autostart_hook()
    steps.append({"step": "删除开机自启钩子（fixip.sh）", "ok": hok, "detail": hdet[:200]})

    ok, o, e = mcu_mod.ssh_ok("rm -f %s && echo ok" % BRIDGE_SH, timeout=20)
    steps.append({"step": "删除 doubao_bridge.sh", "ok": "ok" in (o or ""),
                  "detail": (o or e).strip()[:120]})

    bad = [s for s in steps if not s["ok"]]
    return {"ok": not bad,
            "msg": ("已还原 grok 开关、删除 speechrec 特征、停掉并卸载控车桥" if not bad
                    else "有步骤失败：%s" % ", ".join(s["step"] for s in bad)),
            "steps": steps}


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


# 豆包控车桥（车机侧 /bin/sh 脚本）。要点：
#   · updateUserRequest 的 utterance → 本地意图 → gdbus 车控 → TextToSpeech 播报
#   · STW_rightTop 长按 ≥650ms → VoiceButtonPressed + GrokModeEngaged("doubao")
#   · 只按 /proc cmdline 精确匹配杀进程（pkill -f 会把 ssh 一起杀掉）
BRIDGE_SH_TEXT = r"""#!/bin/sh
# doubao_bridge.sh — 豆包语音控车本地桥（tesla-rootssh ⑦）
#
# 为什么需要它：CN 车云端对豆包只回语音（updateGrokResponse 文本
# "我现在还不会做这个…"），从不下发 handle_commands。车机上那 6 套
# com.tesla.CarAssist{HVAC,Controls,NavigationV2,Media,Phone} D-Bus 服务端
# 是完好的，于是本地听 ASR 文本、自己调这些接口。
#
#   updateUserRequest(utterance) → 本地意图匹配 → gdbus 车控 → TextToSpeech 播报
#   STW_rightTop 长按 ≥650ms → VoiceButtonPressed + GrokModeEngaged("doubao")
#
# 纯 /bin/sh（busybox ash），不写 rootfs。
# 调试：doubao_bridge.sh --intent "打开空调"   只跑意图匹配（离线单测用）
D="${DOUBAO_BRIDGE_DIR:-/home/thirdparty/doubao-bridge}"
LOG="$D/bridge.log"
PIDF="${DOUBAO_BRIDGE_PID:-/tmp/doubao_bridge.pid}"
DIS="$D/disabled"
GDBUS="${DOUBAO_GDBUS:-gdbus}"
DBUS_SEND="${DOUBAO_DBUSSEND:-dbus-send}"

H=com.tesla.CarAssistHVAC;         HP=/CarAssistHVAC
C=com.tesla.CarAssistControls;     CP=/CarAssistControls
T=com.tesla.TextToSpeech;          TP=/TextToSpeech
M=com.tesla.CarAssistMedia;        MP=/CarAssistMedia
N=com.tesla.CarAssistNavigationV2; NP=/CarAssistNavigationV2
CA=com.tesla.CarAssist;            CAP=/CarAssist
DBG=com.tesla.Debug

log() { echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"; }

trim() {
  [ -f "$LOG" ] || return 0
  [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 200000 ] || return 0
  tail -200 "$LOG" > /tmp/bridge.log.trim 2>/dev/null && cat /tmp/bridge.log.trim > "$LOG" 2>/dev/null
}

# 百分秒（busybox date 没有 %N，用 /proc/uptime 的两位小数）
now_cs() { read up _ < /proc/uptime; echo $(( ${up%%.*} * 100 + 1${up#*.} - 100 )); }

tts() {
  "$GDBUS" call --system --dest "$T" --object-path "$TP" --method "$T.cancelVoiceAssistant" >/dev/null 2>&1
  "$GDBUS" call --system --dest "$T" --object-path "$TP" --method "$T.sayVoiceCommandAck" "$1" >/dev/null 2>&1
}

hvac() { r=$("$GDBUS" call --system --dest "$H" --object-path "$HP" --method "$H.$1" "{}" "$2" 2>&1); log "H $1 -> $r"; [ "$r" = "(0,)" ]; }
ctl()  { r=$("$GDBUS" call --system --dest "$C" --object-path "$CP" --method "$C.$1" "{}" "$2" 2>&1); log "C $1 -> $r"; [ "$r" = "(0,)" ]; }
med()  { r=$("$GDBUS" call --system --dest "$M" --object-path "$MP" --method "$M.$1" "{}" "$2" 2>&1); log "M $1 -> $r"; [ "$r" = "(0,)" ]; }
nav()  { r=$("$GDBUS" call --system --dest "$N" --object-path "$NP" --method "$N.$1" "{}" "$2" 2>&1); log "N $1 -> $r"; [ "$r" = "(0,)" ]; }

# 语音口述数字（先长后短：二十六度 不能被 十六 抢先匹配）
cnnum() {
  case "$1" in
    *一下*) echo ""; return 0;;
  esac
  case "$1" in
    *二十一*) echo 21;; *二十二*) echo 22;; *二十三*) echo 23;; *二十四*) echo 24;;
    *二十五*) echo 25;; *二十六*) echo 26;; *二十七*) echo 27;; *二十八*) echo 28;;
    *二十九*) echo 29;; *二十*) echo 20;;
    *十六*) echo 16;; *十七*) echo 17;; *十八*) echo 18;; *十九*) echo 19;;
    *十一*) echo 11;; *三十*) echo 30;;
    *十*) echo 10;; *一*) echo 1;; *二*) echo 2;; *三*) echo 3;; *四*) echo 4;;
    *五*) echo 5;; *六*) echo 6;; *七*) echo 7;; *八*) echo 8;; *九*) echo 9;;
    *) echo "";;
  esac
}

# 从文本里抓第一个整数（抓不到就试口述汉字）
numof() {
  txt="$1"
  n=$(printf '%s' "$txt" | sed 's/[^0-9]/ /g')
  set -- $n
  if [ -n "$1" ]; then echo "$1"; else cnnum "$txt"; fi
}

# ---------------------------------------------------------------- 意图 → 车控
do_cmd() {
  u="$1"
  log "cmd: $u"

  # ---- 温度 / 风量（带数字的先判，避免「空调开到 24 度」被空调开关分支吃掉）----
  v=$(numof "$u")
  case "$u" in
    *温度*|*度*)
      if [ -n "$v" ] && [ "$v" -ge 16 ] 2>/dev/null && [ "$v" -le 30 ]; then
        case "$u" in
          *副驾*|*副驾驶*|*右边*)
            hvac hvacTempAdjust "{\"zone\": <\"passenger\">, \"action\": <\"absolute\">, \"temp\": <$v.0>}" \
              && tts "副驾温度已调到 ${v} 度" && return 0;;
          *)
            hvac hvacTempAdjust "{\"zone\": <\"driver\">, \"action\": <\"absolute\">, \"temp\": <$v.0>}" \
              && tts "温度已调到 ${v} 度" && return 0;;
        esac
      fi;;
  esac

  case "$u" in
    *风量*|*风速*)
      if [ -n "$v" ] && [ "$v" -ge 1 ] 2>/dev/null && [ "$v" -le 11 ]; then
        hvac hvacFanAdjust "{\"zone\": <\"all\">, \"action\": <\"absolute\">, \"value\": <$v>}" \
          && tts "风量已调到 ${v} 档" && return 0
      fi;;
    *关*风*)
      hvac hvacFanAdjust '{"zone": <"all">, "action": <"off">}' && tts "已关闭风量"
      return 0;;
  esac

  # ---- 空调开关（先判关，再判开）----
  case "$u" in
    *关*空调*|*空调*关*)
      hvac hvacMode '{"action": <"disable">, "mode": <"auto">, "zone": <"all">}' && tts "已关闭空调"
      return 0;;
    *空调*自动*|*自动空调*)
      hvac hvacMode '{"action": <"enable">, "mode": <"auto">, "zone": <"all">}' && tts "空调已设为自动"
      return 0;;
    *空调*手动*)
      hvac hvacMode '{"action": <"enable">, "mode": <"manual">, "zone": <"all">}' && tts "空调已设为手动"
      return 0;;
    *开*空调*|*空调*开*|*打开冷气*|*开冷气*)
      hvac hvacMode '{"action": <"enable">, "mode": <"auto">, "zone": <"all">}' && tts "已打开空调"
      return 0;;
  esac

  # ---- 座椅 ----
  case "$u" in
    *座椅*关*|*关*座椅*)
      hvac hvacSeatHeater '{"seat": <"driver">, "level": <"off">}' && tts "已关闭座椅加热"
      return 0;;
    *座椅通风*|*座椅吹风*|*通风座椅*)
      hvac hvacSeatCooling '{"seat": <"driver">, "level": <"high">}' && tts "已打开座椅通风"
      return 0;;
    *座椅加热*|*加热座椅*)
      hvac hvacSeatHeater '{"seat": <"driver">, "level": <"high">}' && tts "已打开座椅加热"
      return 0;;
  esac

  # ---- 除霜 / 除雾 / 方向盘加热 ----
  case "$u" in
    *前挡*除霜*|*前风挡*除霜*|*前除霜*|*前挡风玻璃除霜*)
      hvac hvacFrontDefroster '{"mode": <"defrost">}' && tts "已打开前除霜"
      return 0;;
    *前挡*除雾*|*前风挡*除雾*|*前除雾*)
      hvac hvacFrontDefroster '{"mode": <"defog">}' && tts "已打开前除雾"
      return 0;;
    *后窗*除霜*|*后除霜*|*后窗*除雾*|*后除雾*|*后挡*除霜*)
      hvac hvacBackDefroster '{"power_on": <true>}' && tts "已打开后窗除霜"
      return 0;;
    *方向盘加热*)
      hvac hvacSteeringWheelHeater '{"level": <"high">}' && tts "已打开方向盘加热"
      return 0;;
  esac

  # ---- 车身控制 ----
  case "$u" in
    *解锁*|*开锁*)
      ctl controlDoorLock '{"action": <"unlock">}' && tts "车门已解锁"
      return 0;;
    *锁车*|*锁门*|*锁上*)
      ctl controlDoorLock '{"action": <"lock">}' && tts "车门已上锁"
      return 0;;
    *关*车窗*|*关*窗户*)
      ctl controlWindows '{"action": <"close">}' && tts "车窗已关闭"
      return 0;;
    *开*车窗*|*开*窗户*)
      ctl controlWindows '{"action": <"open">}' && tts "车窗已打开"
      return 0;;
    *关*后备箱*|*关*尾门*)
      ctl controlTrunk '{"action": <"close">}' && tts "后备箱已关闭"
      return 0;;
    *开*后备箱*|*开*尾门*)
      ctl controlTrunk '{"action": <"open">}' && tts "后备箱已打开"
      return 0;;
    *前备箱*)
      ctl controlFrunk '{"action": <"open">}' && tts "前备箱已打开"
      return 0;;
    *手套箱*)
      ctl controlGlovebox '{"action": <"open">}' && tts "手套箱已打开"
      return 0;;
    *充电口*|*充电盖*)
      ctl controlChargeport '{"action": <"open">}' && tts "充电口已打开"
      return 0;;
    *双闪*|*危险报警灯*)
      ctl controlLights '{"feature": <"hazards">, "enable": <true>}' && tts "已打开双闪"
      return 0;;
    *车内灯*|*顶灯*)
      ctl controlDomeLightsMode '{"mode": <"on">}' && tts "已打开车内灯"
      return 0;;
  esac

  # ---- 媒体（mediaControl: play/pause/skip+direction，已验证返回 0）----
  case "$u" in
    *暂停*|*停止播放*)
      med mediaControl '{"action": <"pause">}' && tts "已暂停播放"
      return 0;;
    *播放*|*继续播放*)
      med mediaControl '{"action": <"play">}' && tts "已开始播放"
      return 0;;
    *下一首*|*下一曲*|*下首歌*|*切歌*)
      med mediaControl '{"action": <"skip">, "direction": <"next">}' && tts "已切到下一首"
      return 0;;
    *上一首*|*上一曲*|*上首歌*)
      med mediaControl '{"action": <"skip">, "direction": <"previous">}' && tts "已切到上一首"
      return 0;;
  esac

  # ---- 导航：navSearch 先搜，navStart 直接导航（参数键都是 search / navigate）----
  case "$u" in
    *导航*去*|*导航*到*|*带我去*)
      d="${u#*去}"; d="${d#*到}"
      [ -z "$d" ] && d="${u#*导航}"
      nav navStart "{\"navigate\": <\"$d\">}" && tts "开始导航到 ${d}"
      return 0;;
    *附近*|*搜一下*|*找一家*)
      nav navSearch "{\"search\": <\"$u\">}" && tts "已为你搜索"
      return 0;;
  esac

  log "no match: $u"
  return 1
}

# ---------------------------------------------------------------- 信号监听
last_u=""; last_t=0
handle() {
  u="${1#，}"; u="${u%。}"
  [ -z "$u" ] && return 0
  t=$(now_cs)
  if [ "$u" = "$last_u" ] && [ $(( t - last_t )) -lt 1500 ]; then return 0; fi
  last_u="$u"; last_t=$t
  log "asr: $u"
  do_cmd "$u"
  trim
}

mon() {
  "$GDBUS" monitor --system --dest "$CA" 2>/dev/null |
  while IFS= read -r line; do
    case "$line" in
      *updateUserRequest*) ;;
      *) continue ;;
    esac
    # 只取 updateUserRequest 里的 utterance（Confidence 那条没这个键，sed 拿不到就丢）
    u=$(printf '%s\n' "$line" | sed -n "s/.*'utterance': <'\([^']*\)'>.*/\1/p")
    [ -z "$u" ] && continue
    handle "$u"
  done
}

# ---------------------------------------------------------------- 长按语音键
poll() {
  start=0
  while :; do
    v=$("$DBUS_SEND" --system --print-reply=literal --reply-timeout=2000 \
          --dest=$DBG /Debug $DBG.get_data_value string:STW_rightTop 2>/dev/null | tr -dc 'a-z')
    v=${v#booleantrue}
    t=$(now_cs)
    if [ "$v" = "true" ]; then
      [ "$start" = 0 ] && start=$t
    elif [ "$v" = "false" ] && [ "$start" != 0 ]; then
      d=$(( t - start )); start=0
      if [ "$d" -ge 65 ]; then
        log "long-press ${d}cs"
        "$GDBUS" call --system --dest "$CA" --object-path "$CAP" --method "$CA.VoiceButtonPressed" >/dev/null 2>&1
        sleep 0.4
        "$GDBUS" call --system --dest "$CA" --object-path "$CAP" --method "$CA.GrokModeEngaged" "doubao" >/dev/null 2>&1
      fi
    fi
    sleep 0.1
  done
}

# --intent "文本"：只跑一次意图匹配（离线单测；不读 PID、不写日志目录）
if [ "$1" = "--intent" ]; then
  shift
  LOG=/dev/null
  do_cmd "$*"
  exit $?
fi

[ -f "$DIS" ] && exit 0

echo $$ > "$PIDF"
log "bridge start pid=$$"
mon &  MON=$!
poll & POL=$!
while :; do
  sleep 5
  if ! kill -0 "$MON" 2>/dev/null; then log "monitor died, restart"; mon & MON=$!; fi
  if ! kill -0 "$POL" 2>/dev/null; then log "poll died, restart";    poll & POL=$!; fi
done"""


if __name__ == "__main__":
    main()
