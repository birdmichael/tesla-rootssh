#!/usr/bin/env python3
"""Tesla U disk mode switch.

root mode  : write the 128MiB LVM root image (B_66030 + agent) to the whole disk.
dashcam mode: erase the whole disk to exFAT for Tesla Dashcam.

The LVM root boot requires a raw PV at LBA 0 and an agent at absolute LBA 131072,
so a partition table / dual partition cannot be used with this image.

安全约束（任何会清空整盘的路径都必须先过）：
  1) 只接受外接物理整盘（拒绝内置/系统盘、分区、只读/身份不明盘）；
  2) 核对目标段的介质身份（UUID/容量）并确认在外接物理盘枚举里唯一，
     防止拔插后 diskN 被另一块磁盘复用而误格式化；
  3) dashcam 格式化后必须确认挂载成功、卷名/VOLUME 路径与目标盘一致，
     才创建 TeslaCam 目录并报成功。
"""
import argparse, json, os, subprocess, sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import usbdisk
except Exception:  # pragma: no cover - 打包缺文件时降级为拒绝
    usbdisk = None

def run(cmd, timeout=600):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or '') + (p.stderr or '')


def _fail(msg, **kw):
    out = {"ok": False, "msg": msg}
    out.update(kw)
    print(json.dumps(out, ensure_ascii=False))
    return 1


def _validated_target(dev):
    """校验目标盘：外接物理整盘、有唯一介质标识、可写。返回 (info, err)。"""
    if usbdisk is None:
        return None, "缺少磁盘校验模块 usbdisk.py，已拒绝操作"
    try:
        info = usbdisk.disk_info(dev)
    except Exception as e:
        return None, "读取磁盘信息失败（%s）：%s" % (dev, e)
    if info.get("internal") or info.get("os_internal"):
        return None, "拒绝操作内置/系统盘：%s。请选择外接 U 盘。" % info.get("node")
    if not info.get("whole_disk", True):
        return None, "拒绝操作分区设备：%s。请选择整盘设备（/dev/diskN）。" % info.get("node")
    if info.get("readonly_media") is True or info.get("writable_media") is False:
        return None, "该盘为只读介质，无法操作：%s" % info.get("node")
    if info.get("writable_media") is not True:
        return None, "无法确认该盘可写（diskutil 未返回 WritableMedia=True）：%s" % info.get("node")
    if not (info.get("media_id") or usbdisk.media_identity(info)):
        return None, "无法确定介质标识（缺少型号/UUID/容量）：%s" % info.get("node")
    ok, why = usbdisk._confirm_unique_identity(info)
    if not ok:
        return None, why + "，已拒绝操作：%s" % info.get("node")
    return info, ""


def _identity_matches(dev, info):
    """操作前核对：仍在外接物理枚举内，且介质身份（media_id：UUID+型号+容量+块长）未变。"""
    try:
        cur = usbdisk.disk_info(dev)
        ok, why = usbdisk._confirm_unique_identity(cur)
        if not ok:
            return False, why
        cur_id = cur.get("media_id") or usbdisk.media_identity(cur)
        old_id = info.get("media_id") or usbdisk.media_identity(info)
        if cur_id != old_id:
            return False, "介质身份与校验时不一致（可能盘已更换/编号被复用）"
        if (cur.get("media_name") or "") != (info.get("media_name") or ""):
            return False, "介质名称与校验时不一致（可能盘已更换/编号被复用）"
        return True, ""
    except Exception as e:
        return False, "复核磁盘身份失败：%s" % e


def list_disks():
    rc, out = run(['diskutil', 'list', 'external', 'physical'])
    print(out)
    return rc


def dashcam(dev, yes):
    if not yes:
        return _fail('需要 --yes；会清空整盘')
    if not dev.startswith('/dev/disk'):
        return _fail('需要 /dev/diskN')
    info, err = _validated_target(dev)
    if info is None:
        return _fail(err)
    ok, why = _identity_matches(dev, info)
    if not ok:
        return _fail(why + "，已拒绝操作")
    try:
        rc, out = run(['diskutil', 'eraseDisk', 'ExFAT', 'TESLA_DASH', 'MBR', dev], timeout=900)
    except Exception as e:
        return _fail("格式化命令执行失败：%s" % e)
    if rc != 0:
        print(json.dumps({'ok': False, 'mode': 'dashcam', 'device': dev,
                          'output': out[-1500:]}, ensure_ascii=False))
        return 1
    # 格式化后设备节点可能漂移：重新按卷名定位挂载点，并核对卷所属的整盘 == 目标盘。
    # mount 是「挂单个卷」的命令（传整盘设备不符合 diskutil 用法）；
    # 整盘挂载用 mountDisk（挂该盘所有可挂载卷），失败/已挂载再退回按卷名/设备节点挂。
    # 挂载命令超时/异常也要捕获（磁盘已格式化，必须给出「格式化成功但挂载失败」的
    # 结构化结果，不能抛 TimeoutExpired 让用户不知道走到哪一步）。
    okm, mout = -1, ""
    try:
        okm, mout = run(['diskutil', 'mountDisk', dev], timeout=60)
    except Exception as ex:
        mout = "mountDisk 异常：%s" % ex
    vols = _volume_info('TESLA_DASH')
    mountpoint = vols.get('mountpoint') or ''
    if not (mountpoint and os.path.isdir(mountpoint)):
        # 备选：按卷名或卷设备节点挂载（两者此时仍要核对属于目标盘）
        vdev = vols.get('device') or ''
        for alt in (([ 'diskutil', 'mount', vdev] if vdev else []),
                    ['diskutil', 'mount', '/Volumes/TESLA_DASH']):
            if not alt:
                continue
            try:
                rc2, o2 = run(alt, timeout=60)
            except Exception as ex:
                mout = "mount 异常：%s" % ex
                continue
            vols = _volume_info('TESLA_DASH')
            mountpoint = vols.get('mountpoint') or ''
            if rc2 == 0 and mountpoint and os.path.isdir(mountpoint):
                okm, mout = rc2, o2
                break
    if not mountpoint or not os.path.isdir(mountpoint):
        return _fail("格式化成功但挂载失败，未创建 TeslaCam 目录",
                     mode='dashcam', device=dev, formatted=True,
                     output=(out or mout)[-1500:])
    # 确认卷确实挂在目标盘上（防止同名卷在别的盘上被误用）
    if not _volume_on_disk(vols, dev):
        return _fail("挂载点属于另一块磁盘，未创建 TeslaCam 目录",
                     mode='dashcam', device=dev, mountpoint=mountpoint,
                     output=(out or mout)[-1500:])
    folder = os.path.join(mountpoint, 'TeslaCam')
    try:
        Path(folder).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return _fail("创建 TeslaCam 目录失败：%s" % e, mode='dashcam',
                     device=dev, mountpoint=mountpoint)
    print(json.dumps({'ok': True, 'mode': 'dashcam', 'device': dev,
                      'mountpoint': mountpoint, 'teslacam': folder,
                      'output': (out or mout)[-1500:]}, ensure_ascii=False))
    return 0


def _volume_info(name):
    """按卷名查询 diskutil info（返回 dict，含 mountpoint / device / whole disk）。"""
    try:
        rc, out = run(['diskutil', 'info', '-plist', '/Volumes/' + name], timeout=60)
        if rc != 0:
            return {}
        import plistlib
        try:
            pl = plistlib.loads(out.encode('utf-8', 'ignore'))
        except Exception:
            return {}
        return {
            'mountpoint': str(pl.get('MountPoint') or ''),
            'device': str(pl.get('DeviceNode') or ''),
            'parent_device': str(pl.get('ParentWholeDisk') or ''),
            'uuid': str(pl.get('VolumeUUID') or ''),
        }
    except Exception:
        return {}


def _whole_disk_key(dev):
    import re
    m = re.match(r'(?:/dev/)?(r?disk\d+)', str(dev or ''))
    return m.group(1).replace('rdisk', 'disk') if m else ''


def _volume_on_disk(vols, dev):
    """卷是否挂在目标整盘上：要求 ParentWholeDisk 与 DeviceNode 两个身份字段都存在
    且都指向目标盘（任一缺失、或两者矛盾，如父盘 disk7 设备 disk9s1，都算不是目标盘）。"""
    want = _whole_disk_key(dev)
    if not want:
        return False
    pd = _whole_disk_key(vols.get('parent_device') or '')
    dn = _whole_disk_key(vols.get('device') or '')
    return bool(pd == want and dn == want)


def root(dev, ips, port, yes):
    if not dev.startswith('/dev/disk'):
        return _fail('需要 /dev/diskN')
    info, err = _validated_target(dev)
    if info is None:
        return _fail(err)
    ok, why = _identity_matches(dev, info)
    if not ok:
        return _fail(why + "，已拒绝操作")
    cmd = [sys.executable, os.path.join(HERE, 'lvm_usb.py'), '--device', dev, '--port', str(port)]
    if ips:
        cmd += ['--ips', ips]
    if yes:
        cmd += ['--yes']
    rc, out = run(cmd, timeout=900)
    print(out)
    return rc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--dashcam', metavar='DEV')
    ap.add_argument('--root', metavar='DEV')
    ap.add_argument('--ips', default='')
    ap.add_argument('--port', type=int, default=2222)
    ap.add_argument('--yes', action='store_true')
    a = ap.parse_args()
    if a.list:
        return list_disks()
    if a.dashcam:
        return dashcam(a.dashcam, a.yes)
    if a.root:
        return root(a.root, a.ips, a.port, a.yes)
    ap.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
