#!/usr/bin/env python3
"""Install the upstream Bm Carplay Atom package without starting vehicle services."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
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
    total = 0
    ids = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for item in tar:
            if item.isdir() and item.name in dirs and not item.mode & 0o7022:
                dirs.remove(item.name)
                continue
            total += item.size
            require(item.isfile() and item.name in expected and item.size > 0 and
                    total <= LIMIT * 2 and not item.mode & 0o7022, "安装包文件或权限异常。")
            expected.remove(item.name)
            path = item.name.split("/", 1)[1]
            require(path not in PROGRAMS or item.mode & 0o111 == 0o111, "安装包缺少执行权限。")
            if path == PROFILE + "qtcar.buildids":
                for line in tar.extractfile(item).read().decode().splitlines():
                    match = re.fullmatch(r"ALLPLAY_QTCAR_(\w+)_BUILD_ID=([0-9a-f]{40})", line)
                    require(match and match[1] in LIBS and match[1] not in ids, "Build ID 清单异常。")
                    ids[match[1]] = match[2]
    require(not expected and ids.keys() == LIBS.keys(), "安装包缺少组件或 Build ID。")
    return archive, ids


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
    rm -rf "$work/allplay-tesla"
    rmdir "$work" 2>/dev/null || :
    rmdir "$lock"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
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
if [ -d "$dest" ]; then
    for entry in identity phone-state wired-pair; do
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


def remote(cmd, data=b""):
    rc, out, _ = model_manager._ssh_input(cmd, data, timeout=150 if data else 30)
    result = dict(line.split("=", 1) for line in out.decode("utf-8", "replace").splitlines()
                  if "=" in line)
    require(rc == 0, result.get("ERROR") or ("未确认安装结果，请检查 SSH 通道和车机目录。"
                                            if data else "车机检查失败，请确认①页 SSH 通道已连通。"))
    return result


def run(action, expected=None):
    artifact = latest()
    sha = artifact["commit"]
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

    checks = "".join("check_lib %s %s\n" % (lib, ids[key]) for key, lib in LIBS.items())
    probe = PREFLIGHT + checks + TARGET
    status = remote(probe)
    dest = status.get("DEST")
    boot = status.get("BOOT", "")
    old = status.get("VERSION", "")
    require(dest in ("/tmp/allplay-tesla", "/home/allplay-tesla/live") and
            re.fullmatch("[0-9a-f-]{36}", boot) and status.get("IDENTITY") in ("yes", "no") and
            re.fullmatch("unknown|none|[0-9a-f]{40}", old), "车机检查返回不完整。")
    identity = status["IDENTITY"] == "yes"
    token = hashlib.sha256(json.dumps([artifact["tag"], artifact["id"], artifact["digest"], status], sort_keys=True).encode()).hexdigest()
    if action == "check":
        label = {"none": "未安装", "unknown": "未记录版本"}.get(old, old[:10])
        message = "%s\n三项 Build ID 匹配，目标目录为 %s（%s）。" % (version, dest, label)
        message += "\n" + ("已检测到两份身份文件。" if identity else "缺少授权 MFi 身份文件，安装后暂不能配对。")
        return {"msg": message, "token": token}

    require(action == "install" and expected == token, "Release 或车机状态已变化，请重新检查并确认。")
    params = "version=%s\ndigest=%s\nexpected_boot=%s\nexpected_dest=%s\n" % (
        sha, hashlib.sha256(archive).hexdigest(), boot, dest)
    params += "expected_old=%s\nexpected_identity=%s\n" % (old, status["IDENTITY"])
    result = remote(probe + params + INSTALL, archive)
    require(result.get("INSTALLED") == sha, "未确认安装结果，请检查车机目录。")
    message = "已安装 %s 到 %s，尚未启动。" % (sha[:10], dest)
    if result.get("BACKUP"):
        message += "\n原目录备份在 " + result["BACKUP"]
    if not identity:
        message += "\n缺少授权 MFi 身份文件，配对前需另行准备。"
    return {"msg": message}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("latest", "verify", "check", "install"))
    parser.add_argument("token", nargs="?")
    args = parser.parse_args()
    try:
        result = dict(run(args.action, args.token), ok=True)
    except Exception as exc:
        result = {"ok": False, "msg": str(exc) or "无法识别构建包或车机状态。"}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
