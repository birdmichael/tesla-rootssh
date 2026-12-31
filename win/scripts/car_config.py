#!/usr/bin/env python3
"""车机配置开关后端（第②页）。

- 内置配置目录 catalog.tsv（键名\t类别\t模块\t中文说明\t默认值\t...）
- 读车机当前值：走反向 SSH 隧道执行 `ldvs`
- 写值：单次 SSH 内 `lv` 读旧值 → `sdv <key> <value>` → `lv` 回读校验
- 初读值按车辆分开保存，旧版无归属的备份只保留，不自动还原
- 每次改动记 backups/config_changes.csv

被 SwiftUI / WinForms app 通过子进程调用，输出 JSON。
"""
import os
import hashlib
import tempfile
import sys
import re
import json
import csv
import subprocess
import socket
import argparse
from contextlib import contextmanager
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(ROOT, "catalog.tsv")
if os.name == "nt":
    BACKUP = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "TeslaRootSSH", "backups")
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8")
        except Exception:
            pass
else:
    BACKUP = os.path.expanduser("~/Library/Application Support/TeslaRootSSH/backups")
import ssh_keys  # noqa: E402  （本机生成的 id_tesla，不在仓库里；issue #44）
SSH_KEY = str(ssh_keys.key_paths()["tesla"])
SSH_PORT = "2200"
_tunnel_probe = {"error": ""}


def ensure_backup():
    os.makedirs(BACKUP, exist_ok=True)


def shq(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def ssh_run(cmd, timeout=25):
    null = "NUL" if os.name == "nt" else "/dev/null"
    ssh = "ssh"
    if os.name == "nt":
        cand = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
        if os.path.exists(cand):
            ssh = cand
    args = [ssh, "-i", SSH_KEY, "-p", SSH_PORT,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + null,
            "-o", "ConnectTimeout=10", "-o", "BatchMode=yes",
            "root@127.0.0.1", cmd]
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:
        return 1, "", str(e)


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def tunnel_up():
    if not port_open(int(SSH_PORT)):
        _tunnel_probe["error"] = "127.0.0.1:2200 未监听（车机 revwatch 尚未建立反向隧道）"
        return False
    rc, o, e = ssh_run("echo __OK__", timeout=12)
    if rc == 0 and "__OK__" in o:
        _tunnel_probe["error"] = ""
        return True
    err = (e or o or "").strip()
    if "permission denied" in err.lower() or "publickey" in err.lower():
        _tunnel_probe["error"] = (
            "隧道已通但车机拒绝 root 公钥（请重新制作 U 盘并插拔触发以更新 authorized_keys，"
            "并确认 SSH 使用本程序当前目录的 id_tesla）"
        )
    else:
        _tunnel_probe["error"] = (
            err.splitlines()[-1][:300] if err else "隧道探测失败（ssh rc=%s）" % rc
        )
    return False


def tunnel_status():
    up = tunnel_up()
    return dict(up=up, tunnel=up, port=int(SSH_PORT),
                error=_tunnel_probe.get("error", ""))


def load_catalog():
    items = []
    if not os.path.exists(CATALOG):
        return items
    with open(CATALOG, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            p = line.split("\t")
            while len(p) < 7:
                p.append("")
            items.append(dict(key=p[0].strip(), kind=p[1].strip(), module=p[2].strip(),
                              desc=p[3].strip(), default=p[4].strip()))
    return items


def parse_ldvs(text):
    """ldvs 输出解析：兼容两种格式 —— CSV（`Name,Value` 表头 + `key,value` 每行）
    与旧的 key=value。2026.26.200.11 fsd-cn 构建的 ldvs 输出是 CSV（6036 行），
    旧实现只认 `=` 会把绝大多数键丢掉、回落到 catalog 默认值。
    """
    vals = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # 新版车机的 ldvs 会先输出 Name,Value 表头；数据行以首个逗号
        # 分隔键和值（值自身可能包含逗号、等号或空格），key 含空白/等号
        # 视为噪声行跳过。旧版本仍可能只输出 key=value，保留兼容分支。
        if re.fullmatch(r"Name\s*,\s*Value", line, flags=re.IGNORECASE):
            continue
        k, sep, v = line.partition(",")
        if not sep or "=" in k:
            k, sep, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if not sep or not k or any(ch.isspace() for ch in k):
            continue
        # 带引号的值必须构成单个完整字段，未加引号的列表允许含逗号。
        if v.startswith('"') or v.endswith('"'):
            if len(v) < 2 or not (v.startswith('"') and v.endswith('"')):
                return {}
            try:
                fields = next(csv.reader([v], strict=True))
            except csv.Error:
                return {}
            if len(fields) != 1:
                return {}
            v = fields[0]
        if k in vals and vals[k] != v:
            # 同名键冲突时无法确定来源，不能让最后一行覆盖之前的身份。
            return {}
        vals[k] = v
    return vals


def read_live():
    rc, o, e = ssh_run(
        "printf '__TRS_BEGIN__\\n'; /usr/local/bin/ldvs; "
        "lrc=$?; printf '\\n__TRS_LDVS_RC=%s\\n__TRS_END__\\n' \"$lrc\"",
        timeout=45)
    if rc != 0 or o.count("__TRS_BEGIN__") != 1 or o.count("__TRS_END__") != 1:
        return None, (e or "配置读取失败或返回内容不完整")
    seg, end, _ = o.partition("__TRS_BEGIN__")[2].partition("__TRS_END__")
    body, marker, tail = seg.rpartition("__TRS_LDVS_RC=")
    if not end or not marker or "__TRS_LDVS_RC=" in body or not re.fullmatch(r"[0-9]{1,3}", tail.strip()):
        return None, "配置读取缺少完整的退出状态"
    ldvs_rc = int(tail.strip())
    if ldvs_rc != 0:
        return None, (e or "ldvs 退出码异常（rc=%d）" % ldvs_rc)
    vals = parse_ldvs(body)
    if not vals:
        return None, "配置为空、格式不完整或同名字段冲突"
    return vals, None


_VIN_KEYS = frozenset(("VIN", "VAPI_APESETTINGSVIN", "VAPI_APEBACKUPSETTINGSVIN"))


def vehicle_id(vals):
    """只使用已有数据中明确标注的 VIN，不推断车型或用配置值代替身份。

    实车 ldvs（2026.26.200.11 fsd-cn）的 VIN 字段是
    VAPI_apeSettingsVIN 与 VAPI_apeBackupSettingsVIN。
    """
    vins = {_unquote_lv(v).upper() for k, v in (vals or {}).items()
            if k.upper() in _VIN_KEYS or k.upper().endswith("_VIN")}
    if len(vins) != 1:
        return None
    vin = vins.pop()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin) or len(set(vin)) == 1:
        return None
    return hashlib.sha256(vin.encode("ascii")).hexdigest()


def initial_path(vehicle=None):
    if vehicle is None:
        return os.path.join(BACKUP, "initial_config.json")
    if not re.fullmatch(r"[a-f0-9]{64}", vehicle):
        raise ValueError("无效的车辆标识")
    return os.path.join(BACKUP, "initial_config_" + vehicle + ".json")


def changes_csv():
    return os.path.join(BACKUP, "config_changes.csv")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("JSON 中存在重复字段")
        obj[key] = value
    return obj


def _read_record(path, vehicle):
    with open(path, encoding="utf-8") as f:
        obj = json.load(f, object_pairs_hook=_unique_object)
    if not isinstance(obj, dict) or obj.get("vehicle") != vehicle:
        raise ValueError("备份归属不匹配")
    vals = obj.get("vals")
    if not isinstance(vals, dict) or not vals or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in vals.items()):
        raise ValueError("初读值备份内容无效")
    return vals


def _extra_name(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"


def load_initial(vehicle=None):
    path = initial_path(vehicle)
    extra = path + ".d"
    try:
        vals = _read_record(path, vehicle)
    except FileNotFoundError:
        if os.path.lexists(extra) or os.path.lexists(path):
            raise ValueError("缺少完整的初读记录")
        return {}
    try:
        names = os.listdir(extra)
    except FileNotFoundError:
        return vals
    for name in names:
        if not name.endswith(".json"):
            continue
        entry = _read_record(os.path.join(extra, name), vehicle)
        key = next(iter(entry))
        if len(entry) != 1 or name != _extra_name(key) or vals.get(key):
            raise ValueError("初读记录内容冲突")
        vals.update(entry)
    return vals


@contextmanager
def _staged_text(path, encoding):
    # 临时文件与目标同目录，避免写到一半就破坏现有文件。
    f = tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(os.path.abspath(path)),
                                    prefix=".config-", encoding=encoding, newline="", delete=False)
    try:
        with f:
            yield f
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        os.unlink(f.name)
        raise


def _publish_initial(p, vehicle, vals):
    with _staged_text(p, "utf-8") as f:
        json.dump({"ts": datetime.now().isoformat(), "vehicle": vehicle, "vals": vals},
                  f, ensure_ascii=False, indent=1)
    # 只发布完整且不存在的初读记录。并发读取得到同一份原件。
    try:
        os.link(f.name, p)
    except FileExistsError:
        pass
    finally:
        os.unlink(f.name)


def save_initial(vals, vehicle=None):
    path = initial_path(vehicle)
    usable = {k: v for k, v in vals.items() if v.strip()}
    if not usable:
        return path
    ensure_backup()
    previous = load_initial(vehicle)
    if not previous:
        _publish_initial(path, vehicle, usable)
        previous = load_initial(vehicle)
    # 保持原件不可变。迟到的键分别记录首次非空值，多个进程也不会覆盖对方。
    for key, value in usable.items():
        if not previous.get(key):
            extra = path + ".d"
            os.makedirs(extra, mode=0o700, exist_ok=True)
            _publish_initial(os.path.join(extra, _extra_name(key)), vehicle, {key: value})
    return path


def log_change(key, old, new, ok, note=""):
    ensure_backup()
    p = changes_csv()
    newfile = not os.path.exists(p)
    with open(p, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if newfile:
            w.writerow(["time", "key", "old", "new", "result", "note"])
        w.writerow([datetime.now().isoformat(timespec="seconds"),
                    key, old, new, "ok" if ok else "fail", note])


_BOOL_TRUE = frozenset(("true", "1", "on", "yes", "开"))
_BOOL_FALSE = frozenset(("false", "0", "off", "no", "关"))


def _is_switch(item):
    return item["default"].strip().lower() in ("true", "false")


def _is_bool(value):
    return isinstance(value, str) and value.strip().lower() in (_BOOL_TRUE | _BOOL_FALSE)


def _bool_same(a, b):
    sa = str(a).strip().lower()
    sb = str(b).strip().lower()
    a_bool = sa in _BOOL_TRUE or sa in _BOOL_FALSE
    b_bool = sb in _BOOL_TRUE or sb in _BOOL_FALSE
    if a_bool and b_bool:
        return (sa in _BOOL_TRUE) == (sb in _BOOL_TRUE)
    return str(a).strip() == str(b).strip()


def _unquote_lv(s):
    s = (s or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def write_item(key, value):
    """写单项：单次 SSH 内用 lv 读旧值 → sdv 写入 → lv 回读校验（免去两次 6000 行全量 ldvs）。"""
    qk = shq(key)
    qv = shq(value)
    cmd = (
        "_rd() { "
        "  _v=$(/usr/local/bin/lv $1 2>/dev/null | head -n 1); "
        "  if [ -z \"$_v\" ]; then "
        "    _v=$(/usr/local/bin/ldvs 2>/dev/null | awk -F, -v k=$1 '$1==k{print substr($0,length(k)+2); exit}'); "
        "  fi; "
        "  printf '%%s' \"$_v\"; "
        "}; "
        "OLD=$(_rd %s); "
        "printf '__TRS_OLD=%%s\\n' \"$OLD\"; "
        "printf '__TRS_SDV_BEGIN__\\n'; "
        "/usr/local/bin/sdv %s %s; "
        "SRC=$?; "
        "printf '\\n__TRS_RC=%%s\\n__TRS_SDV_END__\\n' \"$SRC\"; "
        "NOW=$(_rd %s); "
        "printf '__TRS_NOW=%%s\\n' \"$NOW\""
        % (qk, qk, qv, qk)
    )
    rc, o, e = ssh_run(cmd, timeout=30)
    if rc != 0 and "__TRS_RC=" not in (o or ""):
        return dict(ok=False, msg="离线不可写：" + (e or "SSH 执行失败"))
    old = ""
    now = ""
    sdv_rc = None
    for line in (o or "").splitlines():
        if line.startswith("__TRS_OLD="):
            old = _unquote_lv(line[len("__TRS_OLD="):])
        elif line.startswith("__TRS_NOW="):
            now = _unquote_lv(line[len("__TRS_NOW="):])
        elif line.startswith("__TRS_RC="):
            try:
                sdv_rc = int(line[len("__TRS_RC="):].strip())
            except Exception:
                sdv_rc = None
    ok = (sdv_rc == 0) and (now != "" or value == "") and (
        _bool_same(now, value) or str(now).strip() == str(value).strip())
    log_change(key, old, value, ok,
               "sdv_rc=%s readback=%s" % (sdv_rc, now))
    return dict(ok=ok, sdv_rc=sdv_rc, old=old, now=now, raw=(o or "").strip()[:400])


def _snapshot(vehicle, key, current, initial):
    data = json.dumps([vehicle, key, current, initial], separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def dump():
    items = load_catalog()
    live, err = read_live()
    up = (live is not None) or tunnel_up()
    vehicle = vehicle_id(live)
    initial = {}
    warning = ""
    if vehicle:
        # 仅保存配置目录中的键。备份文件及界面不包含 VIN 明文。
        snapshot = {it["key"]: live[it["key"]] for it in items if it["key"] in live
                    and (not _is_switch(it) or _is_bool(live[it["key"]]))}
        try:
            save_initial(snapshot, vehicle)
            initial = load_initial(vehicle)
            if not initial:
                warning = "未读取到可备份的配置项"
        except (OSError, ValueError):
            warning = "初读值备份不可用，请检查备份目录和现有文件"
    elif live:
        warning = "无法确认车辆身份，已暂停初读备份和还原"
    out = []
    editable = 0
    changed = 0
    live_missing = 0
    invalid = 0
    for it in items:
        k = it["key"]
        missing = False
        if live is not None and k in live:
            cur = live[k]
            src = "live"
        else:
            cur = it["default"]
            if live is not None:
                # 车机 ldvs 里没有这个键（如 fsd-cn 缺 20 个 catalog 键）：
                # current 回落为 catalog 默认值，但必须明确标记，不伪装成车机实测值
                missing = True
                src = "default"
                live_missing += 1
            else:
                src = "offline"
        ini = initial.get(k, None)
        # 修改、单项还原、批量还原共用同一类型检查。旧备份保留，异常值仅供核对。
        switch = _is_switch(it)
        can_edit = bool(vehicle and src == "live" and switch and _is_bool(cur) and _is_bool(ini))
        if switch and src == "live" and (not _is_bool(cur) or (ini is not None and not _is_bool(ini))):
            invalid += 1
        is_changed = can_edit and not _bool_same(cur, ini)
        changed += int(is_changed)
        editable += int(can_edit)
        out.append(dict(key=k, kind=it["kind"], module=it["module"], desc=it["desc"],
                        default=it["default"], current=cur, initial=ini,
                        changed=is_changed, editable=can_edit,
                        snapshot=_snapshot(vehicle, k, cur, ini) if can_edit else None,
                        live_missing=missing, source=src))
    if invalid:
        warning = "；".join(filter(None, (warning, "%d 项开关值异常，已禁止修改和还原" % invalid)))
    return dict(tunnel=up, offline=(live is None), error=err,
                tunnel_error=_tunnel_probe.get("error", ""),
                vehicle=vehicle, backup_warning=warning,
                total=len(items), editable=editable, changed=changed,
                live_missing=live_missing, items=out)


def restore_item(key, expected, snapshot=None):
    return checked_change(key, expected, snapshot, None)


def checked_change(key, expected, snapshot, value):
    if not expected:
        return dict(ok=False, msg="请先读取当前车辆的配置")
    live, err = read_live()
    if not live or vehicle_id(live) != expected:
        return dict(ok=False, msg=err or "车辆身份变化或无法确认，已取消操作")
    item = next((it for it in load_catalog() if it["key"] == key), None)
    if not item or not live.get(key):
        return dict(ok=False, msg="当前车辆缺少该配置或当前值为空")
    try:
        initial = load_initial(expected)
    except (OSError, ValueError):
        return dict(ok=False, msg="初读值备份无效，已取消操作")
    if not initial.get(key):
        return dict(ok=False, msg="无初读值")
    if not (_is_switch(item) and _is_bool(live[key]) and _is_bool(initial[key])):
        return dict(ok=False, msg="配置类型或初读值无法确认，已停止修改和还原")
    if value is None and _bool_same(live[key], initial[key]):
        return dict(ok=True, skipped=True, msg="当前值已与初读值相同")
    if snapshot != _snapshot(expected, key, live[key], initial[key]):
        return dict(ok=False, msg="当前值或初读值与预览不一致，请重新读取")
    if value is not None:
        if value not in ("true", "false"):
            return dict(ok=False, msg="仅允许修改已备份的布尔值")
        if _bool_same(live[key], value):
            return dict(ok=True, skipped=True, msg="当前值已符合要求")
    return write_item(key, initial[key] if value is None else value)


def export_csv(path):
    name = os.path.basename(path).casefold()
    if not name.endswith(".csv") or name == "config_changes.csv":
        raise ValueError("请选择独立的 CSV 文件，不能覆盖备份或变更记录")
    d = dump()
    with _staged_text(path, "utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["可改", "原始键名", "当前值", "初读值", "中文说明", "模块", "类别", "车机是否有此键"])
        for it in d["items"]:
            w.writerow(["是" if it["editable"] else "否", it["key"], it["current"],
                        it["initial"] if it["initial"] is not None else "",
                        it["desc"], it["module"], it["kind"],
                        "含默认值（本构建无此键）" if it.get("live_missing")
                        else ("-" if it.get("source") == "offline" else "是")])
    try:
        os.replace(f.name, path)
    except OSError:
        os.unlink(f.name)
        raise
    return dict(ok=True, path=path, count=len(d["items"]))


def probe():
    """真机探测 sdv/ldvs 用法（帮助确定语法）。"""
    cmds = {
        "file": "file /usr/local/bin/sdv /usr/local/bin/ldvs 2>&1",
        "sdv_head": "head -c 400 /usr/local/bin/sdv 2>&1",
        "sdv_usage": "/usr/local/bin/sdv 2>&1 | head -40",
        "sdv_strings": "strings /usr/local/bin/sdv 2>/dev/null | grep -iE 'usage|set|value|das|config|vehicle' | head -30",
        "ldvs_head": "/usr/local/bin/ldvs 2>&1 | head -20",
    }
    res = {}
    for name, c in cmds.items():
        rc, o, e = ssh_run(c, timeout=20)
        res[name] = (o or e).strip()[:1500]
    return dict(tunnel=tunnel_up(), result=res)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--tunnel-status", action="store_true")
    ap.add_argument("--write", nargs=2, metavar=("KEY", "VALUE"))
    ap.add_argument("--restore", metavar="KEY")
    ap.add_argument("--expect-vehicle", metavar="ID")
    ap.add_argument("--expect-snapshot", metavar="ID")
    ap.add_argument("--export", metavar="PATH")
    ap.add_argument("--probe", action="store_true")
    a = ap.parse_args()

    if a.probe:
        print(json.dumps(probe(), ensure_ascii=False))
    elif a.tunnel_status:
        print(json.dumps(tunnel_status(), ensure_ascii=False))
    elif a.dump:
        print(json.dumps(dump(), ensure_ascii=False))
    elif a.status:
        d = dump()
        print(json.dumps({k: d[k] for k in ("tunnel", "tunnel_error", "offline", "total", "editable", "changed")},
                         ensure_ascii=False))
    elif a.write:
        print(json.dumps(checked_change(a.write[0], a.expect_vehicle, a.expect_snapshot, a.write[1]), ensure_ascii=False))
    elif a.restore:
        print(json.dumps(restore_item(a.restore, a.expect_vehicle, a.expect_snapshot), ensure_ascii=False))
    elif a.export:
        print(json.dumps(export_csv(os.path.expanduser(a.export)), ensure_ascii=False))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
