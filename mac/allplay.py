#!/usr/bin/env python3
"""Install the upstream Bm Carplay Atom package without starting vehicle services."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen
import zipfile

import model_manager

REPO = "birdmichael/allplay-tesla"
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
    return base / "TeslaRootSSH" / "AllPlay" / "atom-full.zip"


def package_bytes(artifact):
    # Never use a cached file until the current run has supplied its size and digest.
    try:
        with cache_file().open("rb") as f:
            data = f.read(LIMIT + 1)
        if (len(data) == artifact["size_in_bytes"] and
                "sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"]):
            return data, True
    except OSError:
        pass
    return api("artifacts/%d/zip" % artifact["id"], binary=True), False


def remember(data):
    # Keep only one verified artifact. A read-only cache must not block installation.
    path = cache_file()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            temp = Path(folder) / "download.zip"
            temp.write_bytes(data)
            temp.replace(path)
    except OSError:
        pass


def api(path, binary=False):
    if not binary:
        # GitHub exposes public run metadata without an account.
        try:
            with urlopen("https://api.github.com/repos/" + REPO + "/actions/" + path,
                         timeout=20) as response:
                return json.load(response)
        except (OSError, ValueError) as exc:
            raise ValueError("无法确认最新构建，请检查网络后重试。") from exc
    # Finder-launched applications often lack the Homebrew directories in PATH.
    gh = shutil.which("gh") or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh")
                                    if os.access(p, os.X_OK)), None)
    require(gh, "下载新的 Actions 产物需安装 GitHub CLI（gh）并使用 gh auth login 登录。")
    result = subprocess.run([gh, "api", "--hostname", "github.com",
                             "repos/" + REPO + "/actions/" + path],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
                            env=dict(os.environ, GH_PROMPT_DISABLED="1"))
    require(result.returncode == 0, "访问 GitHub Actions 失败，请检查网络、gh 登录和构建是否已过期。")
    return result.stdout


def latest():
    runs = api("workflows/build.yml/runs?branch=main&status=success&per_page=20")
    run = next((r for r in runs["workflow_runs"]
                if r["head_branch"] == "main" and r["conclusion"] == "success"
                and r["event"] in ("push", "workflow_dispatch")
                and r["head_repository"]["full_name"].lower() == REPO), None)
    require(run, "main 暂无成功的 Build Atom 构建。")
    sha = run["head_sha"]
    require(re.fullmatch("[0-9a-f]{40}", sha), "构建提交号无效。")
    items = api("runs/%d/artifacts" % run["id"])["artifacts"]
    found = [a for a in items if a["name"] == PREFIX + sha and a["expired"] is False]
    require(len(found) == 1, "最新构建缺少有效的 Atom full 包，请在 AllPlay 仓库重新运行 Build Atom。")
    artifact = found[0]
    require(0 < artifact["size_in_bytes"] <= LIMIT and
            re.fullmatch("sha256:[0-9a-f]{64}", artifact.get("digest") or ""),
            "构建包大小或 GitHub 摘要异常。")
    return dict(artifact, run_id=run["id"])


def verify(artifact, data):
    require(len(data) == artifact["size_in_bytes"] and
            "sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"],
            "GitHub ZIP 校验失败。")
    name = artifact["name"] + ".tar.gz"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        require(sorted(z.namelist()) == [name, name + ".sha256"] and
                z.getinfo(name).file_size <= LIMIT and z.getinfo(name + ".sha256").file_size < 512,
                "ZIP 文件清单异常。")
        archive = z.read(name)
        digest = hashlib.sha256(archive).hexdigest()
        require(z.read(name + ".sha256").decode().split() == [digest, name],
                "安装包 SHA-256 校验失败。")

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
actual=$(sha256sum "$work/package.tgz")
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
    sha = artifact["name"][len(PREFIX):]
    version = "Atom 2026.2.11 full  ·  %s  ·  构建 %d" % (sha[:10], artifact["run_id"])
    if action == "latest":
        return {"msg": "最新成功构建  " + version + "\n" + artifact["name"] + ".zip" +
                "\n%.2f MiB  ·  产物 %d  ·  SHA-256 %s…" %
                (artifact["size_in_bytes"] / 1048576, artifact["id"], artifact["digest"][7:23])}
    data, cached = package_bytes(artifact)
    archive, ids = verify(artifact, data)
    if not cached:
        remember(data)
    if action == "verify":
        return {"msg": version + ("（缓存命中）" if cached else "（已下载）") +
                "已通过 ZIP、SHA-256、文件清单和 Build ID 清单校验。"}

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
    token = hashlib.sha256(json.dumps([artifact["run_id"], artifact["id"], artifact["digest"], status], sort_keys=True).encode()).hexdigest()
    if action == "check":
        label = {"none": "未安装", "unknown": "未记录版本"}.get(old, old[:10])
        message = "%s\n三项 Build ID 匹配，目标目录为 %s（%s）。" % (version, dest, label)
        message += "\n" + ("已检测到两份身份文件。" if identity else "缺少授权 MFi 身份文件，安装后暂不能配对。")
        return {"msg": message, "token": token}

    require(action == "install" and expected == token, "构建或车机状态已变化，请重新检查并确认。")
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
    except subprocess.TimeoutExpired:
        result = {"ok": False, "msg": "GitHub 请求超时，请检查网络后重试。"}
    except Exception as exc:
        result = {"ok": False, "msg": str(exc) or "无法识别构建包或车机状态。"}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
