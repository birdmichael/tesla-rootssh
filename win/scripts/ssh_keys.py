# -*- coding: utf-8 -*-
"""SSH 密钥只读校验与缺失时创建（对齐上游 v1.0.4 rootssh_kit.ensure_keys 的本地简化版）。

与上游 d7e092b 的差异（本地安全要求）：本工具只读校验现有密钥，绝不自动替换、覆盖或删除任何
已存在的私钥/公钥（不做备份、不原地替换、不做任何写入）。校验四态：ok / mismatch / incomplete_pub /
uncertain；不确定、不匹配、已有公钥内容无效、缺私钥只剩公钥等情况一律报错停止并保留原文件。
仅当私钥和公钥都不存在时创建新密钥对；仅当私钥存在且可导出但 .pub 缺失时新建 .pub。新密钥文件
创建时即用 os.open(..., 0o600) 独占创建（从创建起就是 0600，写入后先校验再继续），不覆盖任何
已存在文件。ssh-keygen 不可用且私/公钥都存在时跳过校验不报错。
三套密钥：id_tesla（PC→车机 root）、id_rev（车机→PC 反向隧道）、host_rev_key（反向 SSH 服务端）。

密钥目录（上游 issue #44 / e03c40a）：仓库不再携带任何私钥；密钥放在 app 私有目录，首次运行时
在本机用 ssh-keygen 生成（mac: ~/Library/Application Support/TeslaRootSSH/ssh；
win: %APPDATA%\\TeslaRootSSH\\ssh）。本模块的 ensure_keys() 只在缺失时创建，不覆盖已有文件。
旧版本随包的 scripts/ssh 密钥曾在发行版中公开，**绝不沿用、也不自动迁移**（legacy_key_note()
只给出轮换提示）；升级用户一律使用 app 私有目录中新生成的密钥。
"""
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path


class SSHKeyError(RuntimeError):
    pass


_keypair_check_cache = {}


def appdata_dir():
    """app 私有目录（mac: ~/Library/Application Support/TeslaRootSSH；win: %APPDATA%\\TeslaRootSSH）。"""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "TeslaRootSSH")
    return os.path.expanduser("~/Library/Application Support/TeslaRootSSH")


def default_dir():
    """本机密钥目录：app 私有目录下的 ssh/（不在仓库 / 发布物里，见 issue #44）。"""
    return os.path.join(appdata_dir(), "ssh")


def run_dir():
    """运行期可写目录：日志 / job.txt / remote / fixip.sh / 写盘诊断都可能写这里。

    不能写进 App 包内（Contents/Resources/scripts）：包里多出任何文件都会破坏
    代码签名封条（codesign 报 "a sealed resource is missing or invalid"），
    macOS 的 TCC 随即不再认「完全磁盘访问」授权，提权后写 /dev/rdiskN 仍 EPERM。
    """
    d = os.path.join(appdata_dir(), "run")
    os.makedirs(d, exist_ok=True)
    return d


def key_paths(base=None):
    root = Path(base) if base is not None else Path(default_dir())
    return {
        "tesla": root / "id_tesla",
        "rev": root / "id_rev",
        "host_rev": root / "host_rev_key",
    }


def _err_text(e):
    return getattr(e, 'strerror', None) or str(e) or e.__class__.__name__


def _keygen_exe():
    exe = shutil.which("ssh-keygen")
    if exe:
        return exe
    if platform.system() == "Windows":
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidate = Path(root) / "System32" / "OpenSSH" / "ssh-keygen.exe"
        if candidate.exists():
            return str(candidate)
    raise SSHKeyError(
        "未找到 ssh-keygen：请确认已安装 OpenSSH 客户端"
        "（macOS/Linux 自带；Windows 10/11 自带 OpenSSH 客户端）"
    )


def _pub_material(text):
    """取 OpenSSH 公钥的算法和 base64 部分，忽略注释与空行。"""
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            return " ".join(parts[:2])
    return ""


pub_material = _pub_material


def _stat_or_none(path):
    """读取文件属性；只有确认不存在才返回 None，其余读取失败均为不确定错误。"""
    try:
        return os.stat(str(path))
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SSHKeyError('无法读取 SSH 密钥文件属性（%s）：%s；未改动任何现有文件'
                          % (path, _err_text(e)))


def _remove_if_owned(path, st):
    """只删除仍指向本次创建 inode 的文件，绝不按旧路径误删外部替换件。"""
    if st is None:
        return
    try:
        cur = os.stat(str(path))
        if (cur.st_dev, cur.st_ino) == (st.st_dev, st.st_ino):
            os.unlink(str(path))
    except OSError:
        pass


def _create_exclusive_600(path, data):
    """O_EXCL 独占创建并立即校验 0600；不覆盖任何已存在文件；失败清理本次新建件。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    fd = os.open(str(path), flags, 0o600)
    st = None
    try:
        st = os.fstat(fd)
        if os.name != 'nt' and (st.st_mode & 0o777) != 0o600:
            raise OSError('新文件创建权限不是 0600（实际 %o）' % (st.st_mode & 0o777))
        with os.fdopen(fd, 'wb') as f:
            fd = -1
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        st_path = os.stat(str(path))
        if (st_path.st_dev, st_path.st_ino) != (st.st_dev, st.st_ino):
            raise OSError('新文件写入期间被替换')
        with open(str(path), 'rb') as f:
            if f.read() != data:
                raise OSError('新文件回读内容不一致')
        return st
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        _remove_if_owned(path, st)
        raise


def _derive_pub_material(priv, keygen):
    """只读复制私钥到临时 0600 文件后用 ssh-keygen -y 导出公钥；不改动原私钥。"""
    try:
        priv_bytes = Path(priv).read_bytes()
    except OSError as e:
        raise SSHKeyError('读取 SSH 私钥失败（%s）：%s；未改动任何现有文件'
                          % (priv, _err_text(e)))
    try:
        tmpdir = tempfile.mkdtemp(prefix='.sshkey-check-')
    except OSError as e:
        raise SSHKeyError('无法创建只读校验临时目录：%s；未改动任何现有文件' % _err_text(e))
    try:
        tmp_priv = Path(tmpdir) / 'key'
        try:
            _create_exclusive_600(tmp_priv, priv_bytes)
        except Exception as e:
            raise SSHKeyError('准备只读校验临时私钥失败：%s；未改动任何现有文件'
                              % _err_text(e))
        try:
            proc = subprocess.run(
                [keygen, "-y", "-f", str(tmp_priv)],
                capture_output=True, text=True, timeout=15,
            )
        except subprocess.TimeoutExpired:
            raise SSHKeyError('ssh-keygen 导出公钥超时（%s）；未改动任何现有文件' % priv)
        except (OSError, subprocess.SubprocessError, UnicodeError) as e:
            raise SSHKeyError('ssh-keygen 导出公钥失败（%s）：%s；未改动任何现有文件'
                              % (priv, _err_text(e)))
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            if len(detail) > 300:
                detail = detail[-300:]
            raise SSHKeyError('ssh-keygen 导出公钥返回非零（%s，rc=%s）：%s；未改动任何现有文件'
                              % (priv, proc.returncode, detail or '未知错误'))
        text = (proc.stdout or "").strip()
        material = _pub_material(text)
        if not material:
            raise SSHKeyError('ssh-keygen 导出的公钥内容无效（%s）；未改动任何现有文件' % priv)
        return text + "\n", material
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _keypair_status(priv, pub, keygen):
    """只读返回 (status, detail)：ok / mismatch / incomplete_pub / uncertain。
    读取失败、超时、解码错误、工具异常一律 uncertain；不缓存不确定结果，不改动任何文件。"""
    try:
        ps, qs = os.stat(str(priv)), os.stat(str(pub))
        sig = (ps.st_mtime_ns, ps.st_size, qs.st_mtime_ns, qs.st_size)
    except OSError as e:
        return 'uncertain', '读取密钥文件属性失败：%s' % _err_text(e)
    cached = _keypair_check_cache.get(str(priv))
    if cached and cached[0] == sig:
        return cached[1]
    try:
        pub_text = Path(pub).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        return 'uncertain', '读取公钥文件失败：%s' % _err_text(e)
    try:
        _text, derived = _derive_pub_material(priv, keygen)
    except SSHKeyError as e:
        return 'uncertain', str(e)
    pub_mat = _pub_material(pub_text)
    if not pub_mat:
        result = ('incomplete_pub', '公钥内容为空或无法解析')
    elif derived == pub_mat:
        result = ('ok', '')
    else:
        result = ('mismatch', '私钥导出的公钥材料与 .pub 不一致')
    _keypair_check_cache[str(priv)] = (sig, result)
    return result


def _keypair_matches(priv, pub, keygen):
    """兼容旧调用：仅明确 ok 才返回 True（其余状态均 False，不改动任何文件）。"""
    status, _detail = _keypair_status(priv, pub, keygen)
    return status == 'ok'


def _generate_new_keypair_bytes(priv, pub, comment, keygen):
    """在 0700 临时目录生成并校验新密钥对，返回待独占发布的私/公钥字节。"""
    parent = priv.parent
    try:
        tmpdir = tempfile.mkdtemp(prefix='.sshkeys-', dir=str(parent))
    except OSError as e:
        raise SSHKeyError('无法创建临时密钥目录（%s）：%s；未改动任何现有文件'
                          % (parent, _err_text(e)))
    tmp_priv = Path(tmpdir) / priv.name
    tmp_pub = Path(str(tmp_priv) + '.pub')
    try:
        try:
            proc = subprocess.run(
                [keygen, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(tmp_priv)],
                capture_output=True, text=True, timeout=20,
            )
        except subprocess.TimeoutExpired:
            raise SSHKeyError('生成 SSH 密钥超时（%s）；未改动任何现有文件' % priv)
        except (OSError, subprocess.SubprocessError, UnicodeError) as e:
            raise SSHKeyError('生成 SSH 密钥失败（%s）：%s；未改动任何现有文件'
                              % (priv, _err_text(e)))
        if proc.returncode != 0 or not tmp_priv.exists() or not tmp_pub.exists():
            detail = (proc.stderr or proc.stdout or "").strip() or "ssh-keygen 返回非零"
            raise SSHKeyError('生成 SSH 密钥失败：%s；未改动任何现有文件' % detail)
        _keypair_check_cache.pop(str(tmp_priv), None)
        status, detail = _keypair_status(tmp_priv, tmp_pub, keygen)
        _keypair_check_cache.pop(str(tmp_priv), None)
        if status != 'ok':
            raise SSHKeyError('新生成 SSH 密钥对校验失败：%s；未改动任何现有文件' % detail)
        try:
            return tmp_priv.read_bytes(), tmp_pub.read_bytes()
        except OSError as e:
            raise SSHKeyError('读取新生成密钥失败：%s；未改动任何现有文件' % _err_text(e))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _create_missing_pair(priv, pub, comment, keygen):
    """仅私/公钥都不存在时创建；O_EXCL 独占创建即 0600，失败清理本次新建件。"""
    priv_bytes, pub_bytes = _generate_new_keypair_bytes(priv, pub, comment, keygen)
    created = []
    try:
        try:
            st = _create_exclusive_600(priv, priv_bytes)
        except FileExistsError:
            raise SSHKeyError('SSH 私钥路径在创建前已出现（%s）；拒绝覆盖已有文件，已停止' % priv)
        created.append((priv, st))
        try:
            st2 = _create_exclusive_600(pub, pub_bytes)
        except FileExistsError:
            raise SSHKeyError('SSH 公钥路径在创建前已出现（%s）；拒绝覆盖已有文件，已停止' % pub)
        created.append((pub, st2))
        _keypair_check_cache.pop(str(priv), None)
        status, detail = _keypair_status(priv, pub, keygen)
        if status != 'ok':
            raise SSHKeyError('新生成 SSH 密钥对写入后校验失败（%s）：%s；已停止' % (priv, detail))
        created = []
    except Exception as e:
        for path, st in reversed(created):
            _remove_if_owned(path, st)
        _keypair_check_cache.pop(str(priv), None)
        if isinstance(e, SSHKeyError):
            raise
        raise SSHKeyError('创建 SSH 密钥对失败（%s）：%s；未覆盖任何已有文件'
                          % (priv, _err_text(e)))


def _create_missing_pub(priv, pub, keygen):
    """仅私钥存在且有效、.pub 缺失时独占新建 .pub；不覆盖已存在文件，不改动私钥。"""
    try:
        text, material = _derive_pub_material(priv, keygen)
    except SSHKeyError as e:
        raise SSHKeyError('%s；已保留原私钥与现有文件，未创建或覆盖任何文件' % e)
    data = (text.strip() + "\n").encode("utf-8")
    try:
        st = _create_exclusive_600(pub, data)
    except FileExistsError:
        raise SSHKeyError('SSH 公钥路径在创建前已出现（%s）；拒绝覆盖已有文件，已停止' % pub)
    except Exception as e:
        raise SSHKeyError('新建 SSH 公钥失败（%s）：%s；私钥未改动，未覆盖任何已有文件'
                          % (pub, _err_text(e)))
    try:
        _keypair_check_cache.pop(str(priv), None)
        status, detail = _keypair_status(priv, pub, keygen)
        if status != 'ok':
            raise SSHKeyError('新建 SSH 公钥后校验失败（%s）：%s；已停止' % (pub, detail))
    except Exception as e:
        _remove_if_owned(pub, st)
        _keypair_check_cache.pop(str(priv), None)
        if isinstance(e, SSHKeyError):
            raise
        raise SSHKeyError('新建 SSH 公钥后校验失败（%s）：%s；已停止' % (pub, _err_text(e)))


def legacy_key_dirs():
    """旧版本把密钥放在 scripts/ssh（随包分发，即公开过的那把）：<脚本目录>/ssh。"""
    return [Path(__file__).resolve().parent / "ssh"]


def has_legacy_keys():
    """旧版本随包的明文密钥目录是否还在（仅用于提示轮换，绝不沿用这些已公开的密钥）。"""
    for old in legacy_key_dirs():
        try:
            if old.resolve() == Path(default_dir()).resolve():
                continue
        except OSError:
            pass
        if old.is_dir() and all((old / n).exists() for n in ("id_tesla", "id_rev", "host_rev_key")):
            return True
    return False


def legacy_key_note():
    """有旧版随包密钥在场时的迁移提示：它们是公开过的，必须轮换，不能沿用。"""
    if not has_legacy_keys():
        return ""
    return ("检测到旧版本随包密钥（%s）。这些密钥曾在旧发行版中公开，不能继续使用；"
            "本工具已在 app 私有目录生成本机新密钥，旧目录未改动、也不会被使用。"
            "请把新 fixip.sh 再下发到车机一次（重做 U 盘触发 / 重跑 fixip.sh），让车机换上新的 "
            "authorized_keys 与 id_rev，再删除旧目录。" % legacy_key_dirs()[0])


def ensure_keys(base=None):
    """只读校验三套密钥配对；仅缺失时创建，不替换/覆盖/删除任何已存在文件。

    四态 ok / mismatch / incomplete_pub / uncertain；不确定就报错停止并保留原文件。
    仅私/公钥都不存在时生成新密钥对（创建即 0600，生成后先校验再继续）；仅 .pub 缺失且私钥
    可导出时 O_EXCL 新建 .pub；其它情况（不匹配、已有公钥无效、缺私钥只剩公钥、不确定）均报错。
    ssh-keygen 不可用且私/公钥都存在时跳过校验不报错。
    """
    paths = key_paths(base)
    # 默认密钥目录（app 私有目录）首次运行时可能还不存在：只建目录，不碰已有文件。
    # 旧版 scripts/ssh 的随包密钥是公开过的，绝不沿用（见 legacy_key_note()），一律生成新密钥。
    if base is None:
        paths = key_paths(base)
        try:
            os.makedirs(str(paths["tesla"].parent), mode=0o700, exist_ok=True)
        except OSError as e:
            raise SSHKeyError('无法创建 SSH 密钥目录（%s）：%s；未改动任何现有文件'
                              % (paths["tesla"].parent, _err_text(e)))
    specs = (
        ("tesla", "tesla-usb-root-tesla"),
        ("rev", "tesla-usb-root-rev"),
        ("host_rev", "tesla-usb-root-host"),
    )
    keygen = None
    keygen_unavailable = False
    for name, comment in specs:
        priv = paths[name]
        pub = Path(str(priv) + ".pub")
        ps = _stat_or_none(priv)
        qs = _stat_or_none(pub)
        if ps is not None and qs is not None:
            if not keygen_unavailable and keygen is None:
                try:
                    keygen = _keygen_exe()
                except SSHKeyError:
                    keygen_unavailable = True
            if keygen_unavailable or not keygen:
                continue
            status, detail = _keypair_status(priv, pub, keygen)
            if status == 'ok':
                continue
            if status == 'mismatch':
                raise SSHKeyError(
                    'SSH 密钥对不匹配（%s）：%s；本工具只读校验，不会自动替换或覆盖已有密钥文件。'
                    '请自行备份并核对/处理该私钥与公钥后重试' % (priv, detail))
            if status == 'incomplete_pub':
                raise SSHKeyError(
                    'SSH 公钥已存在但内容无效（%s）：%s；本工具只读校验，不会自动覆盖已有文件。'
                    '请自行备份并删除该无效公钥后重试' % (pub, detail))
            raise SSHKeyError(
                'SSH 密钥校验无法确认（%s）：%s；已停止，未改动任何现有文件，请人工核对'
                % (priv, detail))
        if ps is not None and qs is None:
            if keygen is None:
                keygen = _keygen_exe()
            _create_missing_pub(priv, pub, keygen)
            continue
        if ps is None and qs is not None:
            raise SSHKeyError(
                'SSH 密钥文件残缺（%s）：缺少私钥但存在公钥；本工具只读校验，不会自动删除或'
                '覆盖已有文件。请自行备份并处理该公钥后重试' % pub)
        # 私钥和公钥都不存在：仅此情况生成新密钥对
        if keygen is None:
            keygen = _keygen_exe()
        _create_missing_pair(priv, pub, comment, keygen)
    return paths

def ensure_key(name="tesla"):
    """返回某个密钥文件的路径；缺失时用 ensure_keys() 创建（不覆盖已有文件、不做全量校验）。
    用于 ssh 调用前取路径：已有密钥时只做一次存在性检查，不反复跑 ssh-keygen 校验。"""
    key_file = key_paths()[name]
    if key_file.exists():
        return str(key_file)
    paths = ensure_keys()
    return str(paths[name])


def main():
    """CLI：确保本机密钥存在（缺失则生成，已有则只读校验），输出密钥目录。
    供 C# / Swift 首次运行时调用（Backend.TeslaKey / ensureSSHKey）。"""
    import argparse
    import json
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="输出 JSON（dir + 各密钥路径）")
    a = ap.parse_args()
    try:
        paths = ensure_keys()
    except SSHKeyError as e:
        print(str(e))
        return 1
    note = legacy_key_note()
    if a.json:
        d = {"dir": default_dir(),
             "id_tesla": str(paths["tesla"]),
             "id_rev": str(paths["rev"]),
             "host_rev_key": str(paths["host_rev"])}
        if note:
            d["legacy_note"] = note
        print(json.dumps(d, ensure_ascii=False))
    else:
        print(default_dir())
        if note:
            print(note)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
