#!/usr/bin/env python3
"""Verify the public Atom release and delegate deployment to its installer."""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile
import tempfile
from urllib.request import urlopen
from urllib.error import HTTPError

import model_manager

REPO = "birdmichael/allplay-tesla"
LATEST = "https://api.github.com/repos/" + REPO + "/releases/latest"
PREFIX = "bm-carplay-atom-2026.2.11-full-"
LIMIT = 16 * 1024 * 1024
PROFILE = "compatibility/2026.2.11/"
LIBS = {
    "GUI": "libQtCarGUI",
    "FRAMEWORK": "libQtCarUIFramework",
    "QTCORE": "libQtCore",
}
PROGRAMS = {"install.sh", "bin/allplay-updater"} | {
    "bin/" + p for p in ("allplay-rootd", "allplay-usb", "allplay-btbridge",
                         "carplay-allplay", "carplay-supervisor", "carplay-view")
} | {"apps/AllPlayView/libAllPlayView.so", "restart_media.sh", "bsa-dg-overlay.sh",
     "inject/ptrace_call", "inject/allplay_sched4.so"}
FILES = PROGRAMS | {"VERSION", "BUILD", "SHA256SUMS",
                    "apps/AllPlayView/allplay.png", "apps/AllPlayView/app.conf",
                    "licenses/qrcodegen.txt", PROFILE + "qtcar.layout",
                    PROFILE + "qtcar.appbox", PROFILE + "qtcar.buildids"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def cache_file():
    base = (Path(os.environ["LOCALAPPDATA"]) if os.name == "nt"
            else Path.home() / "Library/Caches")
    return base / "TeslaRootSSH" / "AllPlay" / "atom-full.tar.gz"


def package_bytes(artifact):
    # Never use a cached file until the current release has supplied its size and digest.
    try:
        with cache_file().open("rb") as f:
            data = f.read(LIMIT + 1)
        if (len(data) == artifact["size"] and
                "sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"]):
            return data, True
    except OSError:
        pass
    return fetch(artifact["browser_download_url"], LIMIT), False


def remember(data):
    # Keep only one verified artifact. A read-only cache must not block installation.
    path = cache_file()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            temp = Path(folder) / "download.tar.gz"
            temp.write_bytes(data)
            temp.replace(path)
    except OSError:
        pass


def fetch(url, limit):
    try:
        with urlopen(url, timeout=60) as response:
            require(response.geturl().startswith("https://"), "Release 下载地址无效。")
            data = response.read(limit + 1)
    except HTTPError as exc:
        if exc.code == 404 and url == LATEST:
            raise ValueError("AllPlay 尚未发布公开的正式 Release。") from exc
        raise ValueError("GitHub Release 请求失败（HTTP %d），请稍后重试。" % exc.code) from exc
    except OSError as exc:
        raise ValueError("无法访问 GitHub Releases，请检查网络后重试。") from exc
    require(len(data) <= limit, "Release 数据超过大小限制。")
    return data


def latest():
    release = json.loads(fetch(LATEST, 1024 * 1024))
    tag = release.get("tag_name", "")
    require(release.get("draft") is False and release.get("prerelease") is False,
            "未找到有效的正式 Release。")
    # The publisher tags atom-<run number>-<short SHA> and targets the full SHA.
    # Trust GitHub's Latest selection: a slower, older build may be published later.
    commit = release.get("target_commitish", "")
    match = re.fullmatch(r"atom-([1-9][0-9]{0,8})-([0-9a-f]{10})", tag)
    require(match and re.fullmatch(r"[0-9a-f]{40}", commit) and commit.startswith(match[2]),
            "最新 Release 的标签与发布提交不匹配。")
    assets = release["assets"]
    name = PREFIX + commit + ".tar.gz"
    packages = [a for a in assets if a["name"] == name]
    require(len(packages) == 1, "最新 Release 缺少与发布提交匹配的 Atom 2026.2.11 full 完整包。")
    package = packages[0]
    checksums = [a for a in assets if a["name"] == package["name"] + ".sha256"]
    require(len(checksums) == 1, "最新 Release 缺少匹配的 SHA-256 校验文件。")
    base = "https://github.com/%s/releases/download/%s/" % (REPO, tag)
    for asset, limit in ((package, LIMIT), (checksums[0], 512)):
        require(asset["state"] == "uploaded" and 0 < asset["size"] <= limit
                and asset["browser_download_url"] == base + asset["name"],
                "Release 文件状态、大小或来源异常。")
    require(re.fullmatch("sha256:[0-9a-f]{64}", package.get("digest") or ""),
            "Release 缺少有效的 SHA-256 摘要。")
    return dict(package, tag=tag, commit=commit, checksum_url=checksums[0]["browser_download_url"])


def verify(artifact, data):
    require(0 < len(data) <= LIMIT and len(data) == artifact["size"] and
            "sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"],
            "Release 安装包 SHA-256 校验失败。")
    # Bound decompression before parsing any extended tar headers. The remote
    # tar must see exactly the same regular files and paths as Python.
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(2 * LIMIT + 1)
    require(len(raw) <= 2 * LIMIT, "安装包解压后超过大小限制。")

    # Follow upstream tests/test_ci_package.py. Never extract an unchecked archive.
    expected = {"allplay-tesla/" + f for f in FILES}
    dirs = {str(p) for f in expected for p in PurePosixPath(f).parents if str(p) != "."}
    sums = {}
    control = {}
    ids = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for item in tar:
            require(item.offset_data == item.offset + 512 and not item.pax_headers and
                    item.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE),
                    "安装包文件或权限异常。")
            if item.isdir() and item.size == 0 and item.name in dirs and not item.mode & 0o7022:
                dirs.remove(item.name)
                continue
            require(item.isfile() and item.name in expected and item.size > 0 and
                    not item.mode & 0o7022, "安装包文件或权限异常。")
            expected.remove(item.name)
            path = item.name.split("/", 1)[1]
            require(item.mode & 0o111 == (0o111 if path in PROGRAMS else 0), "安装包执行权限异常。")
            content = tar.extractfile(item).read()
            if path != "SHA256SUMS":
                sums[path] = hashlib.sha256(content).hexdigest()
            if path in ("VERSION", "BUILD", "SHA256SUMS", "install.sh"):
                control[path] = content
            if path == PROFILE + "qtcar.buildids":
                for line in content.decode().splitlines():
                    match = re.fullmatch(r"ALLPLAY_QTCAR_(\w+)_BUILD_ID=([0-9a-f]{40})", line)
                    require(match and match[1] in LIBS and match[1] not in ids, "Build ID 清单异常。")
                    ids[match[1]] = match[2]
        require(not raw[tar.offset:].strip(b"\0"), "安装包尾部异常。")
    require("install.sh" in control, "旧版完整包缺少统一入口 install.sh，请等待新版正式 Release。已停止安装。")
    require(not expected and ids.keys() == LIBS.keys(), "安装包缺少组件或 Build ID。")
    require(control["VERSION"] == (artifact["commit"] + "\n").encode(), "包内 VERSION 与发布提交不符。")
    require(control["BUILD"] == (artifact["tag"].split("-")[1] + "\n").encode(),
            "包内 BUILD 与发布编号不符。")
    manifest = control["SHA256SUMS"].decode("ascii").splitlines()
    require(sorted(manifest) == sorted(digest + "  " + path for path, digest in sums.items()),
            "包内 SHA256SUMS 与文件内容不符。")
    return ids


def read_mfi(directory):
    """Read just the two user-selected files. Do not cache, print or package them."""
    try:
        from cryptography.hazmat.primitives import serialization as ser
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import pkcs7
    except ImportError:
        raise ValueError("当前 Python 环境缺少 cryptography，无法校验 MFi 文件。") from None

    def read_one(name):
        try:
            path = Path(directory) / name
            require(stat.S_ISREG(path.lstat().st_mode), name + " 必须是普通文件。")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            with os.fdopen(fd, "rb") as stream:
                data = stream.read(65537)
        except OSError:
            raise ValueError("缺少或无法读取 " + name + "，请直接选择包含两份文件的文件夹。") from None
        require(0 < len(data) <= 65536, name + " 为空或超过 64 KiB。")
        return data

    key = read_one("identity.pk8")
    cert = read_one("certificate.p7b")
    try:
        private = ser.load_der_private_key(key, password=None)
        certificates = pkcs7.load_der_pkcs7_certificates(cert)
    except Exception:
        raise ValueError("无法解析 MFi 身份文件，请检查 PKCS#8 和 PKCS#7 的 DER 格式。") from None
    require(isinstance(private, ec.EllipticCurvePrivateKey) and isinstance(private.curve, ec.SECP256R1),
            "identity.pk8 需要使用 EC P-256。")
    require(len(certificates) == 1 and certificates[0].public_key() == private.public_key(),
            "MFi 证书与私钥不匹配，或证书包未包含唯一的设备证书。")
    return key, cert


def peer_fingerprint(host_file):
    try:
        fields = host_file.read_text(encoding="ascii").split()
        public = base64.b64decode(fields[2], validate=True)
        return "SHA256:" + base64.b64encode(hashlib.sha256(public).digest()).decode().rstrip("=")
    except (OSError, ValueError, IndexError):
        raise ValueError("不能确认车机 SSH 主机指纹，已停止传输。") from None


# The vehicle does not ship readelf. Match the complete ELF GNU build-id note
# (namesz=4, descsz=20, type=3, GNU\0) in the library's initial note segment.
SHELL = r"""
set -eu
fail() { echo "ERROR=$1"; exit 1; }
"""

PREFLIGHT = SHELL + r"""
[ "$(uname -m)" = x86_64 ] && grep -qi 'model name.*Intel.*Atom' /proc/cpuinfo ||
    fail '仅支持 Intel Atom MCU2。'
command -v sha256sum >/dev/null || fail '车机缺少 sha256sum，无法校验安装包。'
pid=$(cat /run/service/qtcar/qtcar.pid) || fail '未找到运行中的 QtCar。'
case "$pid" in ''|*[!0-9]*) fail 'QtCar 状态异常。';; esac
check_lib() {
    file=$(awk -v lib="$1" '$6 ~ ("/" lib "[.]so[.]") {
        if (NF != 6 || (path && path != $6)) exit 1
        path=$6
    } END { print path }' "/proc/$pid/maps") || fail "$1 已变更，请核对固件。"
    [ -f "$file" ] || fail "无法确认 $1 的加载路径。"
    hex=$(od -An -v -tx1 -N65536 "$file" | tr -d ' \n')
    case "$hex" in
        7f454c460201*040000001400000003000000474e5500"$2"*) ;;
        *) fail "$1 的 Build ID 与 Atom 2026.2.11 不匹配。";;
    esac
}
"""

STAGE = r"""
umask 077
work=$(mktemp -d /tmp/.rootssh-allplay.XXXXXXXX) || fail '无法暂存安装文件。'
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM
check_digest() {
    actual=$(sha256sum "$1") || fail '车机无法计算 SHA-256。'
    [ "${actual%% *}" = "$2" ] || fail '车机端安装包校验失败。'
}
"""

UNPACK = r"""
cat > "$work/package.tgz" || fail '上传失败，请检查车机空间。'
check_digest "$work/package.tgz" "$digest"
(umask 022 && tar -xozf "$work/package.tgz" -C "$work") || fail '解包失败，请检查车机空间。'
cd "$work/allplay-tesla"
"""

STATUS = UNPACK + "sh install.sh status\n"

INSTALL = r"""
[ "$(cat /proc/sys/kernel/random/boot_id)" = "$expected_boot" ] || fail '车机已变化，请重新检查。'
if [ "$action" = recover ]; then
    set -- recover --expected-generation "$generation"
else
    set -- apply --expected-version "$expected_old" --expected-generation "$generation"
    case "$action" in
        repair) set -- "$@" --repair ;;
        repair-reset) set -- "$@" --repair --reset-mode ;;
    esac
fi
if [ "$key_size" -gt 0 ]; then
    mkdir -m 700 "$work/identity" || fail '无法暂存 MFi 文件。'
    receive_file() {
        dd bs=1 count="$1" of="$2" 2>/dev/null &&
            [ "$(wc -c < "$2")" -eq "$1" ] && chmod 600 "$2" ||
            fail 'MFi 文件传输失败，保留原安装。'
    }
    receive_file "$key_size" "$work/identity/identity.pk8"
    receive_file "$cert_size" "$work/identity/certificate.p7b"
    set -- "$@" --mfi-dir "$work/identity"
fi
""" + UNPACK + r"""
sh install.sh "$@"
echo ACTION_OK=yes
# The service observes the completed transaction asynchronously and may
# clear its previous failure marker on the next tick. Never repeat apply.
for retry in 0 1 2 3; do
    status=$(sh install.sh status) || exit 1
    printf '%s\n' "$status" | grep -Fxq STATE=failed || break
    [ "$retry" = 3 ] || sleep 1
done
printf '%s\n' "$status"
"""


def outcome(result):
    lines = []
    if result.get("INSTALLED"):
        lines.append("安装器已报告切换至 " + result["INSTALLED"][:10])
    elif result.get("ACTION_OK") == "yes":
        lines.append("安装器已完成操作")
    if result.get("BACKUP"):
        lines.append("备份目录 " + result["BACKUP"])
    if result.get("CONFIG_BACKUP"):
        lines.append("原配置备份 " + result["CONFIG_BACKUP"])
    return "\n".join(lines)


def remote(cmd, data=b"", *, host_file, applying=False):
    rc, out, err = model_manager._ssh_input(cmd, data, timeout=540 if applying else (180 if data else 45), host_file=host_file)
    result = dict(line.split("=", 1) for line in out.decode("utf-8", "replace").splitlines()
                  if "=" in line)
    if rc:
        errors = [line[6:] for line in err.decode("utf-8", "replace").splitlines()
                  if line.startswith("ERROR=")]
        detail = " ".join(errors) or result.get("ERROR") or "SSH 通道中断或操作超时。"
        if applying and outcome(result):
            detail += "\n" + outcome(result)
        if applying and not any(word in detail for word in ("正在进行", "已变化", "拒绝降级", "已推迟")):
            detail += "\n请重新检查车机版本和回滚状态，勿直接重试。"
        raise ValueError(detail)
    return result


# Deliberately independent of Release, cache and any executable on the vehicle
# installation path. Report only bounded marker data, never private contents.
DIAGNOSE = SHELL + r"""
ap=/home/allplay-tesla
[ ! -L "$ap" ] || fail '持久目录为链接，无法可靠诊断。'
inspect() {
    if [ -L "$2" ]; then echo "$1=link"; return; fi
    if [ ! -d "$2" ]; then echo "$1=none"; return; fi
    for file in VERSION .rootssh-version; do
        if [ -f "$2/$file" ] && [ ! -L "$2/$file" ]; then
            value=$(head -c 42 "$2/$file")
            case "$value" in *[!a-f0-9]*) break;; esac
            if [ "${#value}" = 40 ]; then echo "$1=$value"; return; fi
        fi
    done
    echo "$1=unknown"
}
inspect LIVE "$ap/live"
inspect CACHE /tmp/allplay-tesla
for marker in .epoch .transaction .bootstrap/prepared autostart.sh .bootstrap/install.sh live/install.sh; do
    if [ -s "$ap/$marker" ] && [ ! -L "$ap/$marker" ]; then
        echo "$marker=yes"
    else
        echo "$marker=no"
    fi
done
for marker in allplay-vehicle.motion allplay-idle; do
    if [ -s "/run/$marker" ] && [ ! -L "/run/$marker" ]; then
        echo "$marker=yes"
    else
        echo "$marker=no"
    fi
done
"""


def diagnose():
    with tempfile.TemporaryDirectory() as temp:
        info = remote(DIAGNOSE, host_file=Path(temp) / "known_hosts")
    versions = {"none": "不存在", "unknown": "存在，版本未知", "link": "为链接，未读取"}
    lines = ["只读诊断（仅检查目录和版本标记）"]
    for key, title in (("LIVE", "持久目录"), ("CACHE", "运行缓存")):
        value = info.get(key, "")
        require(value in versions or re.fullmatch("[0-9a-f]{40}", value), "版本标记返回异常。")
        lines.append(title + "  " + versions.get(value, value[:10]))
    markers = (".epoch", ".transaction", ".bootstrap/prepared", "autostart.sh",
               ".bootstrap/install.sh", "live/install.sh")
    require(all(info.get(k) in ("yes", "no") for k in markers), "安装标记返回不完整。")
    if any(info[k] == "yes" for k in markers[1:3]):
        lines.append("发现未完成事务标记，请保留两个目录及备份。")
    elif info[".epoch"] == "yes" and any(info[k] == "no" for k in markers[3:]):
        lines.append("新版启动文件缺失，请在条件满足后修复。")
    lines.append("自启脚本" + ("存在" if info["autostart.sh"] == "yes" else "未发现"))
    for marker, label in (("allplay-vehicle.motion", "车况采样记录"), ("allplay-idle", "空闲心跳记录")):
        lines.append(label + ("存在，时效未核验" if info.get(marker) == "yes" else "未发现"))
    lines.append("未核验车况、服务健康或安装资格。安装和恢复需协议 2 正式包及可信车况。")
    return {"msg": "\n".join(lines)}


def run(action, expected=None, mfi_dir=None):
    if action == "diagnose":
        return diagnose()
    pair = read_mfi(mfi_dir) if mfi_dir and action in ("mfi", "check", "install", "repair", "repair-reset", "upgrade-repair") else None
    if action == "mfi":
        require(pair, "请选择 MFi 文件夹。")
        return {"msg": "证书和私钥匹配。仅在确认安装时传至车机。"}
    artifact = latest()
    version = artifact["tag"] + "  ·  Intel Atom 2026.2.11 完整包"
    if action == "latest":
        return {"msg": "最新 Release  " + version + "\n" + artifact["name"] +
                "\n%.2f MiB  ·  SHA-256 %s…" % (artifact["size"] / 1048576, artifact["digest"][7:23])}
    checksum = fetch(artifact["checksum_url"], 512).decode("ascii").split()
    require(checksum == [artifact["digest"][7:], artifact["name"]], "Release 校验文件与摘要不符。")
    data, cached = package_bytes(artifact)
    ids = verify(artifact, data)
    if not cached:
        remember(data)
    if action == "verify":
        source = "已复用与最新版一致的缓存" if cached else "已下载最新完整包"
        return {"msg": version + "\n" + source + "，VERSION、BUILD、SHA-256、文件清单和 Build ID 清单校验通过。"
                "\n本次仅校验安装包。安装前请检查安装条件。"}

    with tempfile.TemporaryDirectory() as temp:
        host_file = Path(temp) / "known_hosts"
        return prepare_install(action, expected, artifact, data, ids, version, pair, host_file)


def prepare_install(action, expected, artifact, data, ids, version, pair, host_file):
    sha = artifact["commit"]
    checks = "".join("check_lib %s %s\n" % (lib, ids[key]) for key, lib in LIBS.items())
    probe = PREFLIGHT + checks
    machine = remote(probe + 'echo "BOOT=$(cat /proc/sys/kernel/random/boot_id)"\n', host_file=host_file)
    boot = machine.get("BOOT", "")
    require(re.fullmatch("[0-9a-f-]{36}", boot), "无法确认车机启动标识。")
    peer = peer_fingerprint(host_file)
    digest = "digest=%s\n" % artifact["digest"][7:]
    status = remote(SHELL + STAGE + digest + STATUS, data, host_file=host_file)
    validate_status(status)
    blocked = blockers(status)
    if blocked:
        diagnostics = "%s\n检测版本 %s（#%s）。%s\n仅诊断，不能安装、修复或恢复。\n%s" % (
            version, status["VERSION"][:10], status["BUILD"], describe(status), "\n".join(blocked))
        if action == "check":
            return {"msg": diagnostics}
        raise ValueError(diagnostics)
    old, layout, build = status["VERSION"], status["LAYOUT"], int(status["BUILD"])
    target = int(artifact["tag"].split("-")[1])
    state = status["STATE"]
    identity = status["IDENTITY"] == "yes"
    pending = state == "pending"
    if not pending:
        require(build < target or (build == target and old == sha),
                "车机版本较新或同编号提交不同，已阻止覆盖，请刷新最新版本。")
    current = old == sha and build == target
    operation = "install"
    if pending:
        operation = "recover"
    elif status.get("CONFIG") == "invalid":
        operation = "repair-reset"
    elif current:
        operation = "repair"
    elif layout != "none" and (status["CHAIN"] == "no" or state == "degraded"):
        operation = "upgrade-repair"
    if pending:
        pair = None  # Recovery never transmits or replaces the selected identity.
    selection = [hashlib.sha256(blob).hexdigest() for blob in pair] if pair else None
    preview = [artifact["tag"], artifact["id"], artifact["digest"], status, boot, peer, selection, operation]
    token = hashlib.sha256(json.dumps(preview, sort_keys=True).encode()).hexdigest()
    if action == "check":
        label = {"none": "未安装", "unknown": "旧版未记录提交"}.get(old, old[:10])
        job = {"none": "首次安装", "tmp": "迁移临时安装", "live": "更新持久安装"}[layout]
        if operation == "upgrade-repair":
            job += "。将备份现有安装并替换旧版或损坏的自启脚本，确认后修复并升级"
        if current:
            job = "已是同版，如需重新安装请选择「修复同版本」"
        if operation == "repair-reset":
            job = "更新配置损坏或代次不一致。确认后备份原配置，安装所示版本并重置更新模式，自动更新将关闭"
        if pending:
            job = "上次切换中断，仅恢复原安装。完成后重新检查，不传输新身份"
        message = "%s\n三项 Build ID 匹配。检测版本 %s（#%d），目标 %s。\n%s\n%s。" % (
            version, label, build, status["DEST"], describe(status), job)
        if pair:
            message += "\n" + ("将备份并替换原 MFi 身份。" if identity else "将写入所选 MFi 身份文件。")
            message += "\n请确认车机 SSH 指纹 " + peer
        elif not pending:
            message += "\n" + ("保留车机已有的 MFi 身份。" if identity else "缺少授权 MFi 身份文件，配对前需另行准备。")
        return {"msg": message, "token": token, "operation": operation}

    require(action == operation and expected == token, "操作、Release、身份或车机状态已变化，请重新检查并确认。")
    params = digest + "action=%s\nexpected_boot=%s\nexpected_old=%s\ngeneration=%s\n" % (
        "repair" if operation == "upgrade-repair" else operation, boot, old, status["GENERATION"])
    key, cert = pair or (b"", b"")
    params += "key_size=%d\ncert_size=%d\n" % (len(key), len(cert))
    result = remote(probe + STAGE + params + INSTALL, key + cert + data, host_file=host_file, applying=True)
    try:
        validate_status(result)
        require(result["BUSY"] == "no", "车机正在更新，无法确认操作结果。")
        if pending:
            require(result.get("ACTION_OK") == result.get("RECOVERED") == "yes" and
                    result.get("RESTORED_HEALTH") == result["STATE"],
                    "恢复回执缺失或与后验状态不一致。")
            if result["STATE"] == "degraded":
                require(result.get("BACKUP"), "恢复后仍需修复，未收到备份位置。")
                return {"msg": "中断事务已结束，服务仍需修复。请保留备份，重新检查安装条件并确认修复。\n"
                        + describe(result) + "\n" + outcome(result)}
            if result["STATE"] == "none":
                require(result["LAYOUT"] == result["VERSION"] == "none" and result["BUILD"] == "0" and
                        result["RUNNING"] == result["UPDATER"] == "no",
                        "回滚后安装状态不一致。")
                return {"msg": "首次安装已回滚，当前未安装。请重新检查安装条件。\n" + outcome(result)}
            require((result["STATE"] == "legacy" and result["RUNNING"] == "yes") or
                    (result["STATE"] == "ready" and result["CHAIN"] == result["RUNNING"] == result["UPDATER"] == "yes"),
                    "恢复后未确认服务就绪。")
            return {"msg": "已执行恢复，请重新检查安装条件。\n" + describe(result) + "\n" + outcome(result)}
        if operation == "repair-reset":
            require(result.get("CONFIG") == "ok" and result.get("MODE") == "0" and result.get("BACKUP")
                    and result.get("CONFIG_BACKUP") == result["BACKUP"] + "/config",
                    "未确认原配置备份或自动更新关闭状态。")
        require(result.get("INSTALLED") == result["VERSION"] == sha and
                result["BUILD"] == str(target) and result["LAYOUT"] == "live" and
                result["STATE"] == "ready" and result["CHAIN"] == result["UPDATER"] == result["RUNNING"] == "yes" and
                result["IDENTITY"] == ("yes" if pair or identity else "no"),
                "未确认安装后的版本、运行或身份状态。")
    except ValueError as exc:
        raise ValueError(f"{exc}\n{outcome(result)}\n{describe(result)}\n请重新检查，勿直接重试。") from None
    message = "已安装并启动 %s，健康检查通过。\n%s\n%s" % (artifact["tag"], describe(result), outcome(result))
    if operation == "repair-reset":
        message += "\n已重置更新模式，自动更新已关闭。"
    if pair:
        message += "\n已写入所选 MFi 身份文件。"
    elif not identity:
        message += "\n缺少授权 MFi 身份文件，配对前需另行准备。"
    return {"msg": message}


STATES = {"none": "未安装", "legacy": "旧版", "ready": "已就绪", "degraded": "需修复",
          "pending": "切换未完成", "failed": "上次安装失败"}


def describe(status):
    def active(key):
        return {"yes": "正常", "no": "未就绪"}.get(status.get(key), "未知")
    location = {"none": "无安装目录", "tmp": "临时目录", "live": "持久目录"}.get(status.get("LAYOUT"), "目录未知")
    chain = "完整" if status.get("CHAIN") == "yes" else "未确认"
    return "%s（%s），启动链%s，运行状态%s，更新服务%s。" % (
        location, STATES.get(status.get("STATE"), "未知"), chain, active("RUNNING"), active("UPDATER"))


def blockers(status):
    reasons = []
    if status["BUSY"] == "yes":
        reasons.append("车机正在安装或更新，请等待完成后重新检查。")
    if status["MOTION"] != "fresh":
        reasons.append("缺少带可靠时间戳的车况源，或数据已过期。仅挂入 P 挡无法解除限制。")
    elif status["PARKED"] != "yes":
        reasons.append("未确认车辆静止且处于 P 挡。")
    # For interrupted transactions the package status probe can observe
    # workers independently of the daemon. An ordinary idle bit is insufficient.
    if status["STATE"] == "pending":
        if status["IDLE"] != "yes" or status.get("RECOVERY_IDLE") != "yes":
            reasons.append("未取得新的恢复空闲证据。请结束投屏并保持驻车，再用支持恢复观察的安装包重新检查。")
    elif status["IDLE"] != "yes":
        reasons.append("无法确认空闲。请结束投屏。运行中的旧版可能没有空闲心跳，请在安全驻车后按旧版说明停止服务，保留配对目录再检查。")
    return reasons


def validate_status(status):
    require(status.get("PROTOCOL") == "2", "安装包缺少新版状态协议，已停止。")
    require(status.get("DEST") == "/home/allplay-tesla/live" and
            status.get("LAYOUT") in ("none", "tmp", "live") and status.get("STATE") in STATES and
            re.fullmatch("0|[1-9][0-9]{0,8}", status.get("BUILD", "")) and
            re.fullmatch("unknown|none|[0-9a-f]{40}", status.get("VERSION", "")) and
            re.fullmatch("[0-9a-f]{64}", status.get("GENERATION", "")) and
            all(status.get(k) in ("yes", "no") for k in ("BUSY", "RUNNING", "UPDATER", "IDENTITY",
                                                           "CHAIN", "IDLE", "PARKED")) and
            status.get("MOTION") in ("fresh", "missing", "invalid", "stale"),
            "车机检查返回不完整。")
    if "CONFIG" in status or "MODE" in status:
        require(status.get("CONFIG") in ("ok", "invalid") and status.get("MODE") in ("0", "1", "2", "unknown"),
                "更新配置状态不完整。")
    if status["STATE"] == "ready" and (status["CHAIN"] == "no" or status.get("CONFIG") == "invalid"):
        status["STATE"] = "degraded"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("diagnose", "latest", "verify", "check", "install", "repair", "repair-reset", "upgrade-repair", "recover", "mfi"))
    parser.add_argument("token", nargs="?")
    parser.add_argument("--mfi-dir")
    args = parser.parse_args()
    try:
        result = dict(run(args.action, args.token, args.mfi_dir), ok=True)
    except Exception as exc:
        result = {"ok": False, "msg": str(exc) or "无法识别构建包或车机状态。"}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
