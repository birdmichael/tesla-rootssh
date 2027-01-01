#!/usr/bin/env python3
"""回归测试：上游 0556f92（300.12 LVM 触发盘 + UI 2b 区）合并。"""
import hashlib
import importlib.util
import os
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
WIN_SCRIPTS = os.path.join(ROOT, "win", "scripts")
SWIFT_MAIN = os.path.join(MAC_DIR, "app", "RootSSH", "main.swift")
SWIFT_DISK = os.path.join(MAC_DIR, "app", "RootSSH", "DiskWriter.swift")
PAGE_HOME = os.path.join(ROOT, "win", "PageHome.cs")
LVM_DISK = os.path.join(ROOT, "win", "LvmDisk.cs")
USBDISK = os.path.join(ROOT, "win", "UsbDisk.cs")
BUILD_SH = os.path.join(MAC_DIR, "build.sh")
README = os.path.join(ROOT, "README.md")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _load_lvm_usb(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSync0556f92LvmFiles(unittest.TestCase):
    """共享的 LVM 造盘脚本 / 代理模板 / blob 双端一致，且模板与 blob 校验通过。"""

    def test_mac_and_win_lvm_files_byte_identical(self):
        for rel in ("lvm_usb.py", "lvm/ssh_agent.sh", "lvm/B_66030_blob.bin"):
            mp = os.path.join(MAC_DIR, rel)
            wp = os.path.join(WIN_SCRIPTS, rel)
            self.assertTrue(os.path.exists(mp), mp)
            self.assertTrue(os.path.exists(wp), wp)
            with open(mp, "rb") as f:
                mb = f.read()
            with open(wp, "rb") as f:
                wb = f.read()
            self.assertEqual(mb, wb, rel)

    def test_blob_and_template_sizes_and_sha(self):
        blob = os.path.join(MAC_DIR, "lvm", "B_66030_blob.bin")
        with open(blob, "rb") as f:
            b = f.read()
        self.assertEqual(len(b), 10752)
        self.assertEqual(
            hashlib.sha256(b).hexdigest(),
            "2c04da1726c033708702cd8fe850fc7c1171e9297fbb23ef117185b49777122c",
        )
        tpl = os.path.join(MAC_DIR, "lvm", "ssh_agent.sh")
        with open(tpl, "rb") as f:
            t = f.read()
        # 模板含密钥占位符（仓库不再携带私钥，issue #44）后 7524 B；
        # 渲染时注入本机生成的 ed25519 公钥/私钥后约 7990 B，仍低于 8192 字节（16 扇区）硬上限
        self.assertEqual(len(t), 7524)
        self.assertLessEqual(len(t), 8192)
        txt = t.decode("utf-8")
        self.assertIn('REV_HOSTS=""', txt)
        self.assertIn('REV_PORT="2222"', txt)

    def test_ssh_agent_guards_fixip_and_uses_bsd_sed(self):
        txt = _read(os.path.join(MAC_DIR, "lvm", "ssh_agent.sh"))
        # 只有固件主机密钥存在时才执行 fixip.sh，否则会覆盖代理自建的 fallback 主机密钥配置
        guarded = ('if [ -f /var/etc/ssh/ssh_host_ed25519_key ]; then\n'
                   '        /bin/sh "$FIXIP" >> "$LOG" 2>&1')
        self.assertEqual(txt.count(guarded), 2, "curl / wget 两个分支都要有主机密钥守卫")
        self.assertNotIn('      /bin/sh "$FIXIP"', txt.replace(guarded, ""))
        # 双平台通用：busybox/BSD sed 都认 -i.bak
        self.assertIn('sed -i.bak -e "s|@HOSTS@|$REV_HOSTS|g" -e "s|@PORT@|$REV_PORT|g"', txt)
        self.assertNotIn("sed -i -e", txt)
        # LVM pvscan 由 udev 拉起：先迁移到 1000 MiB apps cgroup
        self.assertIn("echo $$ > /sys/fs/cgroup/memory/apps/cgroup.procs", txt)

    def test_render_agent_and_image_layout(self):
        mod = _load_lvm_usb("lvm_usb_mac_t", os.path.join(MAC_DIR, "lvm_usb.py"))
        _td = tempfile.TemporaryDirectory()
        self.addCleanup(_td.cleanup)
        _p = mock.patch.object(mod.ssh_keys, "default_dir", return_value=os.path.join(_td.name, "ssh"))
        _p.start(); self.addCleanup(_p.stop)
        self.assertEqual(mod.IMG_SIZE, 128 * 1024 * 1024)
        self.assertEqual(mod.AGENT_LBA, 131072)
        self.assertEqual(mod.AGENT_BYTES, 8192)
        self.assertEqual(mod.BLOB_BYTES, 10752)
        agent = mod.render_agent("192.168.1.10 10.0.0.2", 2222)
        self.assertLessEqual(len(agent), 8192)
        a = agent.decode("ascii")
        self.assertIn('REV_HOSTS="192.168.1.10 10.0.0.2"', a)
        self.assertIn('REV_PORT="2222"', a)
        # 放不下的 hosts 从尾部丢弃，直至 ≤8192 字节
        many = " ".join("192.168.%d.%d" % (i // 250, i % 250 + 1) for i in range(130))
        agent2 = mod.render_agent(many, 2222)
        self.assertLessEqual(len(agent2), 8192)
        kept = mod.re.search(rb'(?m)^REV_HOSTS="([^"]*)"$', agent2).group(1).decode()
        self.assertTrue(kept)
        self.assertTrue(many.startswith(kept))
        self.assertNotEqual(kept, many)
        # 镜像布局：LBA0 blob + LBA 131072 代理；其余全零
        raw, ag = mod.build_image("192.168.1.10", 2222)
        self.assertEqual(len(raw), mod.IMG_SIZE)
        with open(os.path.join(MAC_DIR, "lvm", "B_66030_blob.bin"), "rb") as f:
            blob = f.read()
        self.assertEqual(raw[:mod.BLOB_BYTES], blob)
        off = mod.AGENT_LBA * mod.SECTOR
        self.assertEqual(raw[off:off + len(ag)], ag)
        self.assertEqual(raw[mod.BLOB_BYTES:off][:64], b"\x00" * 64)
        self.assertEqual(raw[off + len(ag):off + len(ag) + 64], b"\x00" * 64)


class TestSync0556f92MergeResolution(unittest.TestCase):
    """合并冲突 / 语义核对：本地功能与上游新增同时保留。"""

    def test_build_sh_keeps_model_manager_and_adds_lvm(self):
        txt = _read(BUILD_SH)
        self.assertNotIn("<<<<<<<", txt)
        self.assertNotIn(">>>>>>>", txt)
        # 本地：MCU2-Model-Manager 脚本与 mcu2 资产
        self.assertIn("model_manager.py", txt)
        self.assertIn('cp -R mcu2 "$SCRIPTS/"', txt)
        # 本地：Info.plist / 图标的仓库内路径
        self.assertIn('cp app/RootSSH/Info.plist "$APP/Contents/Info.plist"', txt)
        self.assertIn('cp ../assets/mac-AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"', txt)
        # 上游 0556f92：lvm_usb.py + lvm/ 模板与 blob
        self.assertIn("lvm_usb.py", txt)
        self.assertIn('cp -R lvm "$SCRIPTS/"', txt)
        # 原有共享脚本与 ssh 目录未丢
        for name in ("agent_server.py", "fixip.template.sh", "eap_mod.py", "restore.py",
                     "trs_state.py", "sr_enhance.py", "lane_smooth_data.py"):
            self.assertIn(name, txt)
        # 密钥不再随包分发（issue #44）：build.sh 不再拷贝 ssh/
        self.assertNotIn('cp -R ssh "$SCRIPTS/"', txt)

    def test_swift_home_has_2b_and_local_pages_preserved(self):
        sw = _read(SWIFT_MAIN)
        self.assertIn("func createLVMUSB() async", sw)
        self.assertIn("func inspectLVM() async", sw)
        self.assertIn('Label("2b. 300.12 车机 · LVM 触发盘（整盘 128 MiB，会清空 U 盘）"', sw)
        self.assertIn("--write-lvm", sw)
        self.assertIn("是 2026.26.300.12 → 用 2b 区", sw)
        # 本地已有功能：AllPlay、EAP、本地 HTTP 8000 状态
        self.assertNotIn("ModelManagerView", sw)
        self.assertIn("case .allplay: AllPlayView(backend: backend)", sw)
        self.assertIn("func eapApply() async", sw)
        self.assertIn("lsof -nP -iTCP:8000", sw)
        dw = _read(SWIFT_DISK)
        self.assertIn("static func runLVMJSON(dev: String, img: String) -> String", dw)
        self.assertIn("static let lvmImageSize = 128 * 1024 * 1024", dw)
        self.assertIn("static let lvmAgentLBA = 131072", dw)

    def test_win_home_has_2b_and_local_async_fixes_preserved(self):
        cs = _read(PAGE_HOME)
        self.assertIn('Ui.Group("2b. 300.12 车机 · LVM 触发盘（整盘 128 MiB，会清空 U 盘）")', cs)
        self.assertIn('Ui.Primary("制作 300.12 LVM 触发盘（整盘写）", 240)', cs)
        self.assertIn("LvmDisk.Write(d.Index, image)", cs)
        self.assertIn("LvmDisk.Inspect(d.Index)", cs)
        self.assertIn("是 2026.26.300.12 → 用 2b 区", cs)
        # 本地已有的非阻塞写盘修复（bMake/bRes 走 Task.Run + SetBusy 统一禁用按钮）
        self.assertIn("await Task.Run(() => UsbDisk.Write(target.Index, cmd, dedicatedConfirmed: true,", cs)
        self.assertIn("await Task.Run(() => UsbDisk.Restore(target.Index, confirmed: true, expected: target))", cs)
        self.assertIn("SetBusy(true);", cs)
        # 本地 UsbDisk.Failed 修复保留，并采用上游 internal 可见性供 LvmDisk 复用
        usb = _read(USBDISK)
        self.assertIn("public bool Failed => Err.Length > 0 || Handles.Count < CountOnDisk;", usb)
        self.assertIn("internal static extern IntPtr CreateFileW", usb)
        self.assertIn("internal static VolLock LockVolumesOnDisk", usb)

    def test_lvmdisk_inspect_whole_sector_read_at_131329(self):
        cs = _read(LVM_DISK)
        self.assertIn("131329L * 512, 512", cs)
        self.assertNotIn("131329L * 512, 1,", cs)
        self.assertIn("裸盘读写必须扇区对齐", cs)
        self.assertIn("public static UsbDisk.OpResult Inspect(int index)", cs)
        self.assertIn("public static UsbDisk.OpResult Write(int index, byte[] image", cs)

    def test_readme_documents_pages_and_restore_scope(self):
        md = _read(README)
        self.assertIn("## 八个页面", md)
        pages = md.split("## 八个页面", 1)[1].split("\n## ", 1)[0]
        for number, title in zip("①②③④⑤⑥⑦⑧", (
                "U 盘 / SSH 通道", "车机配置开关", "自定义命令", "文件管理",
                "AI 帮改", "车机补丁", "AllPlay", "豆包语音控车")):
            self.assertIn(f"| {number} {title} |", pages)
        self.assertIn("MCU2-Model-Manager", md)
        self.assertIn("TRSBAK6", md)
        self.assertIn("不清理旧目录", md)
        self.assertIn("unrestored_groups", md)


if __name__ == "__main__":
    unittest.main()
