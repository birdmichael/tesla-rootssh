#!/usr/bin/env python3
"""Install the upstream Bm Carplay Atom package without starting vehicle services."""
import argparse
import base64
from contextlib import nullcontext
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
PROGRAMS = {
    "bin/" + p for p in ("allplay-rootd", "allplay-usb", "allplay-btbridge",
                         "carplay-allplay", "carplay-supervisor", "carplay-view")
} | {"apps/AllPlayView/libAllPlayView.so", "restart_media.sh", "bsa-dg-overlay.sh",
     "inject/ptrace_call", "inject/allplay_sched4.so"}
FILES = PROGRAMS | {"apps/AllPlayView/allplay.png", "apps/AllPlayView/app.conf",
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
    match = re.fullmatch(r"atom-([1-9][0-9]*)-([0-9a-f]{10})", tag)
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
    require(len(data) == artifact["size"] and
            "sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"],
            "Release 安装包 SHA-256 校验失败。")
    archive = data

    # Follow upstream tests/test_ci_package.py. Never extract an unchecked archive.
    expected = {"allplay-tesla/" + f for f in FILES}
    dirs = {str(p) for f in expected for p in PurePosixPath(f).parents if str(p) != "."}
    optional = {"allplay-tesla/bin/allplay-updater"}
    total = 0
    ids = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for item in tar:
            if item.isdir() and item.name in dirs and not item.mode & 0o7022:
                dirs.remove(item.name)
                continue
            total += item.size
            require(item.isfile() and (item.name in expected or item.name in optional) and item.size > 0 and
                    total <= LIMIT * 2 and not item.mode & 0o7022, "安装包文件或权限异常。")
            expected.discard(item.name)
            optional.discard(item.name)
            path = item.name.split("/", 1)[1]
            require((path not in PROGRAMS and path != "bin/allplay-updater") or item.mode & 0o111 == 0o111, "安装包缺少执行权限。")
            if path == PROFILE + "qtcar.buildids":
                for line in tar.extractfile(item).read().decode().splitlines():
                    match = re.fullmatch(r"ALLPLAY_QTCAR_(\w+)_BUILD_ID=([0-9a-f]{40})", line)
                    require(match and match[1] in LIBS and match[1] not in ids, "Build ID 清单异常。")
                    ids[match[1]] = match[2]
    require(not expected and ids.keys() == LIBS.keys(), "安装包缺少组件或 Build ID。")
    return archive, ids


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
PREFLIGHT = r"""
set -eu
fail() { echo "ERROR=$1"; exit 1; }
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

TARGET = r"""
inspect_target() {
home=/home/allplay-tesla
[ ! -L "$home" ] || fail '无法确认 AllPlay 持久目录。'
if [ -e "$home/live" ] || [ -L "$home/live" ] || [ -e "$home/autostart.sh" ]; then
    [ -f "$home/autostart.sh" ] && [ -d "$home/live" ] &&
        grep -Eq '^[[:space:]]*[^#[:space:]].*/live([^a-zA-Z0-9_-]|$)' "$home/autostart.sh" || fail '现有自启布局不受支持，已保留原安装。'
    dest=$home/live
else
    dest=/tmp/allplay-tesla
    command -v pgrep >/dev/null || fail '无法确认运行状态。'
    if pgrep -x allplay-rootd >/dev/null || pgrep -x carplay-supervi >/dev/null; then
        fail '临时目录正在使用，请先停止 AllPlay。'
    fi
fi
[ ! -L "$dest" ] || fail '目标是符号链接，已停止。'
if [ -e "$dest" ]; then
    [ -f "$dest/restart_media.sh" ] && [ -f "$dest/bin/allplay-rootd" ] ||
        fail '无法识别已有安装或检测到 hosted 包，已停止。'
fi
boot=$(cat /proc/sys/kernel/random/boot_id) || fail '无法确认当前车机。'
echo "BOOT=$boot"
echo "DEST=$dest"
old=none
if [ -d "$dest" ]; then
    old=unknown
    marker=$dest/.rootssh-version
    if [ -f "$marker" ] && [ ! -L "$marker" ]; then
        old=$(head -c 40 "$marker")
        case "$old" in *[!0-9a-f]*) old=unknown;; esac
        [ "${#old}" = 40 ] || old=unknown
    fi
fi
echo "VERSION=$old"
identity=no
if [ -s "$dest/identity/identity.pk8" ] && [ -s "$dest/identity/certificate.p7b" ]; then
    identity=yes
fi
echo "IDENTITY=$identity"
}
inspect_target
"""

INSTALL = r"""
[ "$boot" = "$expected_boot" ] && [ "$dest" = "$expected_dest" ] ||
    fail '车机或安装目录已变化，请重新检查。'
umask 077
base=${dest%/*}
lock=$base/.rootssh-allplay.lock
mkdir "$lock" || fail '安装锁已存在，请检查是否有未完成的安装。'
trap 'rmdir "$lock"' EXIT
work=$(mktemp -d "$base/.allplay.XXXXXXXX") || fail '不能创建暂存目录。'
backup=$work/previous
cleanup() {
    if [ -d "$backup" ] && [ ! -e "$dest" ]; then
        mv "$backup" "$dest" || echo "ERROR=请检查备份 $backup"
    fi
    rm -f "$work/package.tgz"
    rm -rf "$work/identity"
    rm -rf "$work/allplay-tesla"
    rmdir "$work" 2>/dev/null || :
    rmdir "$lock"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
# A selected pair travels only on the SSH input stream, outside the public archive.
if [ "$key_size" -gt 0 ]; then
    mkdir -m 700 "$work/identity" || fail '无法暂存 MFi 文件。'
    receive_file() {
        dd bs=1 count="$1" of="$2" 2>/dev/null &&
            [ "$(wc -c < "$2")" -eq "$1" ] && chmod 600 "$2" ||
            fail 'MFi 文件传输失败，保留原安装。'
    }
    receive_file "$key_size" "$work/identity/identity.pk8"
    receive_file "$cert_size" "$work/identity/certificate.p7b"
fi
cat > "$work/package.tgz" || fail '上传失败，请检查车机空间。'
actual=$(sha256sum "$work/package.tgz") || fail '车机无法计算安装包的 SHA-256。'
[ "${actual%% *}" = "$digest" ] || fail '车机端安装包校验失败。'
(umask 022 && tar -xozf "$work/package.tgz" -C "$work") || fail '解包失败，请检查车机空间。'
new=$work/allplay-tesla
[ -x "$new/restart_media.sh" ] && [ -x "$new/bin/allplay-rootd" ] || fail '解包后权限异常。'
printf '%s\n' "$version" > "$new/.rootssh-version"
# Upload can take minutes. Recheck while holding the lock, before touching old data.
inspect_target
[ "$dest" = "$expected_dest" ] && [ "$old" = "$expected_old" ] && [ "$identity" = "$expected_identity" ] ||
    fail '原安装已变化，请重新检查。'
if [ "$key_size" -gt 0 ]; then
    mv "$work/identity" "$new/identity" || fail '写入 MFi 文件失败，保留原安装。'
fi
if [ -d "$dest" ]; then
    for entry in identity phone-state wired-pair; do
        if [ "$entry" = identity ] && [ "$key_size" -gt 0 ]; then continue; fi
        if [ -e "$dest/$entry" ] || [ -L "$dest/$entry" ]; then
            [ -d "$dest/$entry" ] && [ ! -L "$dest/$entry" ] ||
                fail "原安装的 $entry 路径异常，已停止。"
            cp -a "$dest/$entry" "$new/" || fail "无法保留 $entry，已停止。"
        fi
    done
    mv "$dest" "$backup" || fail '无法备份原目录，安装已停止。'
    echo "BACKUP=$backup"
fi
mv "$new" "$dest" || fail '切换失败，请核对原目录和备份。'
echo "INSTALLED=$version"
"""


def remote(cmd, data=b"", host_file=None):
    rc, out, _ = model_manager._ssh_input(cmd, data, timeout=150 if data else 30, host_file=host_file)
    result = dict(line.split("=", 1) for line in out.decode("utf-8", "replace").splitlines()
                  if "=" in line)
    require(rc == 0, result.get("ERROR") or ("未确认安装结果，请检查 SSH 通道和车机目录。"
                                            if data else "车机检查失败，请确认①页 SSH 通道已连通。"))
    return result


def run(action, expected=None, mfi_dir=None):
    pair = read_mfi(mfi_dir) if mfi_dir and action in ("mfi", "check", "install") else None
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
    archive, ids = verify(artifact, data)
    if not cached:
        remember(data)
    if action == "verify":
        source = "已复用与最新版一致的缓存" if cached else "已下载最新完整包"
        return {"msg": version + "\n" + source + "，SHA-256、文件清单和 Build ID 清单校验通过。"
                "\n本次仅校验安装包。安装前请检查安装条件。"}

    with (tempfile.TemporaryDirectory() if pair else nullcontext()) as temp:
        host_file = Path(temp) / "known_hosts" if temp else None
        return prepare_install(action, expected, artifact, archive, ids, version, pair, host_file)


def prepare_install(action, expected, artifact, archive, ids, version, pair, host_file):
    sha = artifact["commit"]
    checks = "".join("check_lib %s %s\n" % (lib, ids[key]) for key, lib in LIBS.items())
    probe = PREFLIGHT + checks + TARGET
    status = remote(probe, host_file=host_file)
    dest = status.get("DEST")
    boot = status.get("BOOT", "")
    old = status.get("VERSION", "")
    require(dest in ("/tmp/allplay-tesla", "/home/allplay-tesla/live") and
            re.fullmatch("[0-9a-f-]{36}", boot) and status.get("IDENTITY") in ("yes", "no") and
            re.fullmatch("unknown|none|[0-9a-f]{40}", old), "车机检查返回不完整。")
    identity = status["IDENTITY"] == "yes"
    peer = peer_fingerprint(host_file) if pair else None
    selection = [hashlib.sha256(blob).hexdigest() for blob in pair] if pair else None
    preview = [artifact["tag"], artifact["id"], artifact["digest"], status, peer, selection]
    token = hashlib.sha256(json.dumps(preview, sort_keys=True).encode()).hexdigest()
    if action == "check":
        label = {"none": "未安装", "unknown": "未记录版本"}.get(old, old[:10])
        message = "%s\n三项 Build ID 匹配，目标目录为 %s（%s）。" % (version, dest, label)
        if pair:
            message += "\n" + ("将备份并替换原 MFi 身份。" if identity else "将写入所选 MFi 身份文件。")
            message += "\n请确认车机 SSH 指纹 " + peer
        else:
            message += "\n" + ("将保留车机已有的 MFi 身份。" if identity else "缺少授权 MFi 身份文件，安装后暂不能配对。")
        return {"msg": message, "token": token}

    require(action == "install" and expected == token, "Release 或车机状态已变化，请重新检查并确认。")
    params = "version=%s\ndigest=%s\nexpected_boot=%s\nexpected_dest=%s\n" % (
        sha, hashlib.sha256(archive).hexdigest(), boot, dest)
    params += "expected_old=%s\nexpected_identity=%s\n" % (old, status["IDENTITY"])
    key, cert = pair or (b"", b"")
    params += "key_size=%d\ncert_size=%d\n" % (len(key), len(cert))
    result = remote(probe + params + INSTALL, key + cert + archive, host_file=host_file)
    require(result.get("INSTALLED") == sha, "未确认安装结果，请检查车机目录。")
    message = "已安装 %s 到 %s，尚未启动。" % (sha[:10], dest)
    if result.get("BACKUP"):
        message += "\n原目录备份在 " + result["BACKUP"]
    if pair:
        message += "\n已写入所选 MFi 身份文件。"
    elif not identity:
        message += "\n缺少授权 MFi 身份文件，配对前需另行准备。"
    return {"msg": message}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("latest", "verify", "check", "install", "mfi"))
    parser.add_argument("token", nargs="?")
    parser.add_argument("--mfi-dir")
    args = parser.parse_args()
    try:
        result = dict(run(args.action, args.token, args.mfi_dir), ok=True)
    except Exception as exc:
        result = {"ok": False, "msg": str(exc) or "无法识别构建包或车机状态。"}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
