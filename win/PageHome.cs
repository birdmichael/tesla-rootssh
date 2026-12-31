using System;
using System.Collections.Generic;
using System.Drawing;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace TeslaRootSSH;

internal static class PageHome
{
    private static readonly List<DiskInfo> disks = new();
    private static readonly List<(string name, string ip, string mac)> nics = new();
    private static readonly List<(string name, string ip, string mac)> allIps = new();
    private static System.Windows.Forms.Timer? statusTimer;

    public static Control Build()
    {
        var root = new Panel { Dock = DockStyle.Fill, BackColor = Ui.Bg, AutoScroll = true };
        int y = 16;
        void Add(Control c) => root.Controls.Add(c);

        var h1 = Ui.H1("Tesla 一键 Root + SSH 通道"); h1.Location = new Point(20, y); Add(h1); y += 38;
        var sub = Ui.Sub1("一键制作 U 盘触发盘、启动 HTTP + 反向 SSH；SSH 连通后自动读取车机配置表并生成可改开关。"); sub.Location = new Point(20, y); Add(sub); y += 32;

        // 权限提示条（写 U 盘需要管理员）
        if (!ServiceMgr.IsAdmin())
        {
            var bar = new Panel { Location = new Point(20, y), Size = new Size(1040, 34), BackColor = Color.FromArgb(90, 60, 20) };
            var warn = new Label
            {
                Text = "⚠ 当前不是管理员权限：写 U 盘会失败。点右侧按钮以管理员身份重启。",
                ForeColor = Color.FromArgb(255, 220, 150),
                AutoSize = false, Size = new Size(760, 34), Location = new Point(10, 8),
                TextAlign = ContentAlignment.MiddleLeft
            };
            var be = Ui.Btn("以管理员身份重启", 150); be.Location = new Point(880, 4);
            be.Click += (s, e) => { try { ServiceMgr.RelaunchElevated(); } catch (Exception ex) { MessageBox.Show("提权失败：" + ex.Message); } };
            bar.Controls.Add(warn); bar.Controls.Add(be);
            Add(bar); y += 44;
        }

        // 组1 电脑网络
        var g1 = Ui.Group("1. 电脑网络（车机必须和电脑在同一个 Wi-Fi）"); g1.Location = new Point(20, y); Add(g1); y += 26;
        var nl = Ui.Text("网卡"); nl.Location = new Point(24, y + 4); Add(nl);
        var nic = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 460, Location = new Point(70, y) }; Add(nic);
        var nr = Ui.Btn("刷新", 70); nr.Location = new Point(540, y); Add(nr);
        var ninfo = Ui.Sub1("电脑 IP：—    MAC：—    （自动尝试全部 IP）"); ninfo.Location = new Point(24, y + 34); Add(ninfo);
        void LoadNic()
        {
            nic.Items.Clear(); nics.Clear(); allIps.Clear();
            foreach (var ni in NetworkInterface.GetAllNetworkInterfaces())
            {
                if (ni.OperationalStatus != OperationalStatus.Up) continue;
                if (ni.NetworkInterfaceType == NetworkInterfaceType.Loopback) continue;
                string ip = "", mac = "";
                foreach (var ua in ni.GetIPProperties().UnicastAddresses)
                    if (ua.Address.AddressFamily == AddressFamily.InterNetwork) { ip = ua.Address.ToString(); break; }
                if (ip == "") continue;
                var ba = ni.GetPhysicalAddress().GetAddressBytes();
                mac = string.Join(":", Array.ConvertAll(ba, b => b.ToString("x2")));
                var t = (ni.Name, ip, mac);
                allIps.Add(t);
                if (!ip.StartsWith("169.254")) { nics.Add(t); nic.Items.Add($"{ni.Name} | {ip} | {mac}"); }
            }
            if (nic.Items.Count > 0) nic.SelectedIndex = 0;
        }
        void UpdNic() { if (nic.SelectedIndex >= 0 && nic.SelectedIndex < nics.Count) { var n = nics[nic.SelectedIndex]; ninfo.Text = $"电脑 IP：{n.ip}    MAC：{n.mac}    （自动尝试全部 IP）"; } }
        nic.SelectedIndexChanged += (s, e) => UpdNic();
        nr.Click += (s, e) => { LoadNic(); UpdNic(); };
        LoadNic(); UpdNic();
        y += 70;

        // 组2 专用 U 盘
        var g2 = Ui.Group("2. 200.11 及以下车机 · REMOVE_CMD 盘（只写末尾 N-2 扇区，不保证保留现有文件，仅用专用空盘）"); g2.Location = new Point(20, y); Add(g2); y += 26;
        var dl = Ui.Text("U 盘"); dl.Location = new Point(24, y + 4); Add(dl);
        var disk = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 460, Location = new Point(70, y) }; Add(disk);
        var dr = Ui.Btn("刷新 U 盘", 84); dr.Location = new Point(540, y); Add(dr);
        var dinfo = Ui.Sub1("未选择 U 盘（请刷新后选择专用 U 盘）；只写末尾 512 字节，不保证保留盘上原有文件，仅用专用空盘"); dinfo.Location = new Point(24, y + 34); Add(dinfo);
        var bChk = Ui.Btn("扇区检查", 84); bChk.Location = new Point(24, y + 60); Add(bChk);
        var bRes = Ui.Btn("恢复 U 盘原扇区", 120); bRes.Location = new Point(114, y + 60); Add(bRes);
        bool uiBusy = false;
        string DiskKey(DiskInfo d) => string.IsNullOrEmpty(d.Serial) ? "" : $"{d.Serial}|{d.Model}|{d.Size}";
        void ClearSelection()
        {
            disk.SelectedIndex = -1;
            UpdDisk();
        }
        void LoadDisks()
        {
            string prevKey = "";
            if (disk.SelectedIndex >= 0 && disk.SelectedIndex < disks.Count)
                prevKey = DiskKey(disks[disk.SelectedIndex]);
            disk.Items.Clear(); disks.Clear();
            // 排除系统盘/未知系统盘集合与不适用介质，只列可用外接盘
            foreach (var d in UsbDisk.List()) if (d.Eligible) disks.Add(d);
            if (disks.Count == 0)
            {
                disk.Items.Add("（未检测到可用的外接物理磁盘）");
                disk.Enabled = false;
                disk.SelectedIndex = -1;
            }
            else
            {
                disk.Enabled = !uiBusy;
                foreach (var d in disks) disk.Items.Add(d.Label + "  [可移动]");
                // 初始不选盘；刷新只按唯一身份（序列号+型号+容量）保留原选择，
                // 换盘复用编号/型号容量相同但没有序列号时清空，避免沿用未确认的盘
                int pick = -1;
                if (prevKey.Length > 0)
                    for (int i = 0; i < disks.Count; i++) if (DiskKey(disks[i]) == prevKey) { pick = i; break; }
                disk.SelectedIndex = pick;
            }
        }
        void UpdDisk()
        {
            if (disk.SelectedIndex >= 0 && disk.SelectedIndex < disks.Count)
            {
                var d = disks[disk.SelectedIndex];
                string txt;
                if (UsbDisk.TryGeometry(d.Index, out long dl, out long bs, out long lba, out long ins, out string gerr))
                    txt = $"目标 LBA = {lba}（逻辑块 {dl / bs} 个，每块 {bs} 字节，块内偏移 {ins} 字节；512B 扇区 {dl / 512} 个 - 2）；只写末尾 512 字节，不保证保留盘上原有文件，仅用专用空盘";
                else
                    txt = $"目标 LBA = 未知（未能读取设备几何：{gerr}；WMI 估算值 {d.Lba} 仅供参考）；只写末尾 512 字节，不保证保留盘上原有文件，仅用专用空盘";
                dinfo.Text = txt;
            }
            else dinfo.Text = "未选择 U 盘（请刷新后选择专用 U 盘）；只写末尾 512 字节，不保证保留盘上原有文件，仅用专用空盘";
        }
        disk.SelectedIndexChanged += (s, e) => UpdDisk();
        dr.Click += (s, e) => { LoadDisks(); UpdDisk(); };
        DiskInfo? SelDisk() => (disk.SelectedIndex >= 0 && disk.SelectedIndex < disks.Count) ? disks[disk.SelectedIndex] : null;
        LoadDisks(); UpdDisk();
        y += 100;

        // 组2b 300.12 LVM 触发盘（整盘 128 MiB，会清空 U 盘）
        var g2b = Ui.Group("2b. 300.12 车机 · LVM 触发盘（整盘 128 MiB，会清空 U 盘）"); g2b.Location = new Point(20, y); Add(g2b); y += 26;
        var lvmSub = Ui.Sub1("2026.26.300.12 车机走 LVM 触发链（恶意 PV 元数据 → LBA0 加载器 → LBA 131072 代理），"
                           + "和上面 200.11 的 REMOVE_CMD 末扇区链是两条独立的路：U 盘只能二选一（整盘被认成 LVM2_member 就不再是 isw_raid_member）。"
                           + "整盘写入 128 MiB 镜像，会清空该 U 盘原有文件（专用盘，≥ 128 MiB）。");
        lvmSub.Location = new Point(24, y); lvmSub.MaximumSize = new Size(1040, 0); Add(lvmSub); y += 46;
        var bLvm = Ui.Primary("制作 300.12 LVM 触发盘（整盘写）", 240); bLvm.Location = new Point(24, y); Add(bLvm);
        var bLvmChk = Ui.Btn("LVM 盘检查", 110); bLvmChk.Location = new Point(274, y); Add(bLvmChk);
        var lvmInfo = Ui.Sub1("镜像里的 REV_HOSTS 用上面选中的网卡 IP（换 Wi-Fi 要重做）"); lvmInfo.Location = new Point(394, y + 7); Add(lvmInfo);
        y += 40;
        // 芯片：AMD(Ryzen) 与 Atom(Intel MCU2) 的 lvm2 堆布局不同 → 元数据里 pe 调参不同
        var lvmChipLbl = Ui.Sub1("车机芯片"); lvmChipLbl.Location = new Point(24, y + 7); Add(lvmChipLbl);
        var lvmChip = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 170, Location = new Point(84, y) }; Add(lvmChip);
        lvmChip.Items.Add("AMD（Ryzen · infoz）");
        lvmChip.Items.Add("Atom（Intel MCU2 · ice）");
        lvmChip.SelectedIndex = 0;
        var lvmChipHint = Ui.Sub1("选错芯片 = pvscan 读完元数据就退出（不执行加载器）"); lvmChipHint.Location = new Point(264, y + 7); Add(lvmChipHint);
        y += 34;
        // 代理：SSH 反连（默认）/ 扇区邮箱（免网络，插车 10 秒拔回电脑就能看结果）
        var lvmAgentLbl = Ui.Sub1("代理"); lvmAgentLbl.Location = new Point(24, y + 7); Add(lvmAgentLbl);
        var lvmAgent = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList, Width = 420, Location = new Point(84, y) }; Add(lvmAgent);
        lvmAgent.Items.Add("SSH 反连（需本机 HTTP 8000 + 2222）");
        lvmAgent.Items.Add("扇区邮箱（预埋 id; uname -a，免网络）");
        lvmAgent.Items.Add("扇区邮箱 + 预埋触发命令（拉 fixip.sh）");
        lvmAgent.SelectedIndex = 0;
        var lvmAgentHint = Ui.Sub1("邮箱版插车 10 秒 → 拔回电脑 →「LVM 盘检查」看输出区"); lvmAgentHint.Location = new Point(514, y + 7); Add(lvmAgentHint);
        y += 44;

        // 组3 一键操作
        var g3 = Ui.Group("3. 一键操作"); g3.Location = new Point(20, y); Add(g3); y += 26;
        var bMake = Ui.Primary("一键制作 U 盘并启动 SSH", 210); bMake.Location = new Point(24, y); Add(bMake);
        void SetBusy(bool busy)
        {
            uiBusy = busy;
            disk.Enabled = !busy && disks.Count > 0;
            dr.Enabled = !busy;
            bChk.Enabled = !busy;
            bRes.Enabled = !busy;
            bMake.Enabled = !busy;
            bLvm.Enabled = !busy;
            bLvmChk.Enabled = !busy;
        }
        var bSsh = Ui.Btn("只启动 SSH 通道", 130); bSsh.Location = new Point(246, y); Add(bSsh);
        var bRoot = Ui.Btn("进入 Root SSH", 120); bRoot.Location = new Point(386, y); Add(bRoot);
        var bStat = Ui.Btn("检查状态", 96); bStat.Location = new Point(516, y); Add(bStat);
        var bDbg = Ui.Btn("调试日志", 110); bDbg.Location = new Point(620, y); Add(bDbg);
        y += 40;
        var bStop = Ui.Btn("停止后台服务", 110); bStop.Location = new Point(24, y); Add(bStop);
        var status = Ui.Sub1(StatusText()); status.Location = new Point(150, y + 7); Add(status);
        y += 42;
        var logLbl = Ui.Sub1("日志（若「车机隧道 2200」一直未连接，点上方「调试日志」看车机有没有来拉 fixip.sh / 有没有反连 2222）"); logLbl.Location = new Point(24, y); Add(logLbl); y += 20;
        var log = new TextBox
        {
            Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical,
            Location = new Point(24, y), Width = 1040, Height = 200,
            BackColor = Color.FromArgb(20, 20, 22), ForeColor = Color.Gainsboro,
            Font = new Font("Consolas", 9F), BorderStyle = BorderStyle.FixedSingle
        }; Add(log);
        void Log(string t) => log.AppendText($"[{DateTime.Now:HH:mm:ss}] {t}\r\n");
        void LogDiag() { foreach (var ln in ServiceMgr.DiagSummary().Split('\n')) { var s = ln.TrimEnd('\r'); if (s.Trim().Length > 0) Log(s); } }
        y += 216;
        var usage = Ui.Sub1("先对固件选路：车机 软件 → 版本号 是 2026.26.200.11 及以下 → 用 2 区 + 3 区「一键制作 U 盘并启动 SSH」（只写末扇区，不清盘）；"
                          + "是 2026.26.300.12 → 用 2b 区（整盘写，会清空 U 盘，插车机等 5~10 秒再拔）。两条链互斥：U 盘整盘被认成 LVM2_member 时 REMOVE_CMD 不会触发，反之亦然。"
                          + "电脑和车机必须在同一个可互通的 Wi-Fi；换 Wi-Fi / 换 IP 后要重新制作一次。");
        usage.Location = new Point(20, y); usage.MaximumSize = new Size(1040, 0); Add(usage);

        void RefreshStatus() { status.Text = StatusText(); }
        bStat.Click += (s, e) => { RefreshStatus(); Log("状态：" + status.Text); LogDiag(); };
        bDbg.Click += (s, e) => DebugLog.Show(bDbg.FindForm()!);
        bSsh.Click += (s, e) =>
        {
            string sip = "", smac = "";
            if (nic.SelectedIndex >= 0 && nic.SelectedIndex < nics.Count) { sip = nics[nic.SelectedIndex].ip; smac = nics[nic.SelectedIndex].mac; }
            ServiceMgr.Start(out var m, sip, smac); Log(m); LogDiag(); RefreshStatus();
        };
        bStop.Click += (s, e) => { ServiceMgr.Stop(); Log("已停止后台服务"); RefreshStatus(); };
        bMake.Click += async (s, e) =>
        {
            if (uiBusy) return;
            var d = SelDisk();
            if (d == null) { Log("⚠️ 先选择 U 盘"); return; }
            if (!ServiceMgr.IsAdmin()) { Log("⚠️ 写盘需要管理员权限：请关闭程序，右键「以管理员身份运行」后再试。"); MessageBox.Show("写 U 盘需要管理员权限，请右键「以管理员身份运行」本程序。", "Tesla Root SSH"); return; }
            var ip = (nic.SelectedIndex >= 0 && nic.SelectedIndex < nics.Count) ? nics[nic.SelectedIndex].ip : "";
            var nmac = (nic.SelectedIndex >= 0 && nic.SelectedIndex < nics.Count) ? nics[nic.SelectedIndex].mac : "";
            if (ip == "") { Log("⚠️ 未探测到电脑 IP"); return; }
            // 冻结目标唯一身份与几何（复核系统盘/介质/容量/可写性）
            if (!UsbDisk.PrepareTarget(d.Index, out var target, out string verr) || target == null)
            {
                Log("⚠️ " + verr);
                MessageBox.Show(verr, "Tesla Root SSH", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            if (!UsbDisk.CheckPreflight(target.Index, out var preState, out string preReason)
                || preState == PreflightState.Forbidden)
            {
                string why = preState == PreflightState.Forbidden ? preReason : "无法完成目标预检：" + preReason;
                Log("⚠️ " + why);
                MessageBox.Show(why + "\n\n已阻止写入（未修改原盘）。", "Tesla Root SSH",
                                MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            string idleText = preState == PreflightState.Idle
                ? "目标扇区：位于所有分区/分区表元数据之外且当前为空（可证明空闲）。"
                : $"目标扇区：有效布局但无法证明空闲（{preReason}），继续可能覆盖文件内容或分区元数据。";
            var confirm = MessageBox.Show(
                $"将向 PhysicalDrive{target.Index}（{target.Model}，{target.DiskLength / 1e9:F1} GB，LBA {target.Lba}，逻辑块 {target.BytesPerSector} 字节，块内偏移 {target.InSector} 字节）写入触发载荷。\n\n{idleText}\n\n仅支持带可靠且不重复序列号、非 GPT（有效 MBR）布局的专用空盘（弱身份/占位/GPT 元数据布局已由预检阻止）。本工具不保证保留盘上原有文件；请仅使用专用空盘。\n确认继续写入？",
                "确认写入专用 U 盘", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2);
            if (confirm != DialogResult.Yes) { Log("已取消写入。"); return; }
            var bstate = UsbDisk.CheckExistingBackup(target.Index, null, out string breason);
            if (bstate == UsbDisk.BackupCheckState.DirError
                || bstate == UsbDisk.BackupCheckState.Uncertain
                || bstate == UsbDisk.BackupCheckState.Ambiguous)
            {
                Log("⚠️ " + breason);
                MessageBox.Show(breason + "\n\n已阻止写入（未修改原盘），请人工核对。", "Tesla Root SSH",
                                MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            SetBusy(true);
            try
            {
                ServiceMgr.Start(out var sm, ip, nmac); Log(sm); LogDiag();
                Log($"正在写 PhysicalDrive{target.Index}（LBA {target.Lba}，块内偏移 {target.InSector} 字节），只写末 512 字节…");
                var cmd = BuildTrigger(ip);
                bool overwriteBackup = false;
                string? overwriteCandidate = null, overwriteState = null, overwriteLayout = null;
                int confirmCount = 0;
                UsbDisk.OpResult r;
                while (true)
                {
                    bool owFlag = overwriteBackup;
                    string? owCand = overwriteCandidate, owState = overwriteState, owLayout = overwriteLayout;
                    r = await Task.Run(() => UsbDisk.Write(target.Index, cmd, dedicatedConfirmed: true,
                                      overwriteBackup: owFlag,
                                      overwriteCandidate: owCand,
                                      overwriteState: owState,
                                      overwriteLayout: owLayout, expected: target));
                    Log(r.Msg);
                    if (r.Ok || !r.NeedsOverwriteConfirmation) break;
                    if (confirmCount >= 8)
                    {
                        Log("⚠️ 备份候选或磁盘状态在确认过程中反复变化，已停止写入（未修改原盘），请人工核对。");
                        r = new UsbDisk.OpResult { Msg = "备份候选/状态反复变化", IdentityMismatch = false };
                        break;
                    }
                    if (string.IsNullOrEmpty(r.BackupCandidate) || string.IsNullOrEmpty(r.BackupLayoutSha256))
                    {
                        Log("⚠️ 备份冲突结果缺少候选或布局标识，已停止写入（未修改原盘），请人工核对。");
                        r = new UsbDisk.OpResult { Msg = "备份冲突结果缺少候选或布局标识", IdentityMismatch = false };
                        break;
                    }
                    string extra = r.BackupState == "LayoutChanged"
                        ? "当前磁盘布局与已有备份时不一致，请特别核对是否仍是同一用途的专用盘。\n\n"
                        : (confirmCount > 0
                            ? "确认后备份候选、状态或磁盘布局已发生变化，请重新核对。\n\n" : "");
                    var ow2 = MessageBox.Show(
                        extra + r.Msg + "\n\n继续写入将把当前盘面（本次操作前状态）保存为新的唯一原始备份，并把旧原始备份归档为 .old（不参与自动恢复；若前次尚未恢复，之后自动恢复只会回到上次制作后的盘面）。\n\n确认覆盖原始备份？",
                        "该盘已有原始备份", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                        MessageBoxDefaultButton.Button2);
                    if (ow2 != DialogResult.Yes)
                    {
                        Log("已取消写入（该盘已有原始备份，未修改原盘）。");
                        r = new UsbDisk.OpResult { Msg = "用户取消覆盖原始备份", IdentityMismatch = false };
                        break;
                    }
                    overwriteBackup = true;
                    overwriteCandidate = r.BackupCandidate;
                    overwriteState = r.BackupState;
                    overwriteLayout = r.BackupLayoutSha256;
                    confirmCount++;
                    Log($"③ 已确认覆盖候选（{overwriteState}），正在重试写入…");
                }
                if (r.IdentityMismatch)
                {
                    ClearSelection();
                    Log("⚠️ 设备身份/几何与确认时不一致，已清空选盘。");
                }
                else if (r.Ok) MessageBox.Show("制作成功：已写入末 512 字节并回读校验一致。\n注意：不保证保留盘上原有文件，请仅使用专用盘。\n插到车机 USB 口，等 3~5 秒再拔掉。\n\n" + r.Msg, "Tesla Root SSH");
                else if (!r.Ok)
                {
                    string warn = "";
                    if (r.WriteState.StartsWith("成功")
                        || r.RollbackState.StartsWith("未执行")
                        || r.RollbackState.StartsWith("失败")
                        || r.RollbackState.StartsWith("已写回但无法验证"))
                    {
                        warn = "\n\n警告：写入后验证或回退未完成，盘面可能已变更，请人工核对。";
                    }
                    MessageBox.Show("操作未完成：\n" + r.Msg
                                    + $"\n\n写入={r.WriteState}；验证={r.VerifyState}；回退={r.RollbackState}"
                                    + warn,
                                    "Tesla Root SSH", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
                UpdDisk();
            }
            catch (Exception ex) { Log("写盘异常：" + ex.Message); }
            finally { SetBusy(false); RefreshStatus(); }
        };
        bChk.Click += (s, e) =>
        {
            var d = SelDisk(); if (d == null) { Log("先选 U 盘"); return; }
            if (!ServiceMgr.IsAdmin()) { Log("⚠️ 检查扇区需管理员权限"); return; }
            var r = UsbDisk.Inspect(d.Index);
            if (!r.Ok)
            {
                Log("扇区检查失败：" + r.Msg + "（几何/扇区未知，不显示数值）");
            }
            else
            {
                Log($"扇区检查：{r.Msg}（LBA {r.Lba}，逻辑块 {r.BytesPerSector} 字节，块内偏移 {r.InSector} 字节）");
                if (r.Sector != null) Log("  前 64 字节：" + BitConverter.ToString(r.Sector, 0, 64).Replace("-", " "));
            }
        };
        bRes.Click += async (s, e) =>
        {
            if (uiBusy) return;
            var d = SelDisk(); if (d == null) { Log("先选 U 盘"); return; }
            if (!ServiceMgr.IsAdmin()) { Log("⚠️ 恢复需管理员权限"); return; }
            if (!UsbDisk.PrepareTarget(d.Index, out var target, out string verr) || target == null)
            {
                Log("⚠️ " + verr);
                MessageBox.Show(verr, "Tesla Root SSH", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            var confirm = MessageBox.Show(
                $"将把备份的原扇区写回 PhysicalDrive{target.Index}（{target.Model}，{target.DiskLength / 1e9:F1} GB，LBA {target.Lba}，块内偏移 {target.InSector} 字节）。\n\n只接受可靠序列号强身份且与当前盘序列号、容量、块长、位置、布局和摘要匹配的当前版本（v6）原始扇区备份（旧版 v2/v3/v4/v5 及裸 .bak 不兼容，请保留旧件并人工核对；重新制作备份只能备份当前盘面、无法找回历史内容；残缺、身份不足/不符及 GPT 元数据布局一律拒绝）；找不到或多份匹配时停止自动选择并提示人工核对，绝不按时间/随机数/内容特征猜测；恢复前核对布局与盘面状态，只替换目标区并整块回读验证；已是原文直接返回不写。\n\n恢复写入仍可能覆盖该盘当前内容，请确认这是要恢复的专用盘。\n确认继续恢复？",
                "确认恢复 U 盘原扇区", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2);
            if (confirm != DialogResult.Yes) { Log("已取消恢复。"); return; }
            SetBusy(true);
            try
            {
                var r = await Task.Run(() => UsbDisk.Restore(target.Index, confirmed: true, expected: target));
                Log(r.Msg);
                if (r.IdentityMismatch)
                {
                    ClearSelection();
                    Log("⚠️ 设备身份/几何与确认时不一致，已清空选盘。");
                }
                else if (r.Ok)
                {
                    string okMsg = r.WriteState.StartsWith("未执行（已是原文）")
                        ? "恢复成功：盘面已是备份原文，无需写入，整块回读校验一致。"
                        : "恢复成功：已写回原扇区并完整回读校验一致。";
                    MessageBox.Show(okMsg, "Tesla Root SSH");
                }
                else if (!r.Ok && r.Msg.Contains("人工核对", StringComparison.Ordinal))
                {
                    MessageBox.Show(r.Msg, "Tesla Root SSH", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
                UpdDisk();
            }
            catch (Exception ex)
            {
                Log("恢复异常：" + ex.Message);
                MessageBox.Show("恢复异常：" + ex.Message, "Tesla Root SSH", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
            finally { SetBusy(false); RefreshStatus(); }
        };
        bLvm.Click += (s, e) =>
        {
            if (uiBusy) return;
            var d = SelDisk();
            if (d == null) { Log("⚠️ 先选择 U 盘"); return; }
            if (!ServiceMgr.IsAdmin()) { Log("⚠️ 写盘需要管理员权限：请关闭程序，右键「以管理员身份运行」后再试。"); MessageBox.Show("写 U 盘需要管理员权限，请右键「以管理员身份运行」本程序。", "Tesla Root SSH"); return; }
            var ip = (nic.SelectedIndex >= 0 && nic.SelectedIndex < nics.Count) ? nics[nic.SelectedIndex].ip : "";
            if (ip == "") { Log("⚠️ 未探测到电脑 IP"); return; }
            var ok = MessageBox.Show($"将整盘写入 128 MiB 到 PhysicalDrive{d.Index}，会清空该 U 盘的全部原有数据。\n\n继续？", "Tesla Root SSH", MessageBoxButtons.OKCancel, MessageBoxIcon.Warning);
            if (ok != DialogResult.OK) { Log("已取消 LVM 写盘"); return; }
            Log($"正在生成 128 MiB LVM 镜像（REV_HOSTS={ip}）…");
            // REV_HOSTS：选中的网卡 IP 排最前，其次其他私有 IP（与 make_fixip 的合并顺序一致）
            var ips = new List<string> { ip };
            foreach (var n in nics) if (!ips.Contains(n.ip)) ips.Add(n.ip);
            var chipArg = lvmChip.SelectedIndex == 1 ? "atom" : "amd";
            var agentArg = lvmAgent.SelectedIndex == 1 ? " --agent sector"
                         : (lvmAgent.SelectedIndex == 2 ? " --agent sector --trigger" : "");
            var (rc, o) = Backend.RunPython("lvm_usb.py", $"--build --ips \"{string.Join(" ", ips)}\" --port 2222 --chip {chipArg}{agentArg}");
            if (rc != 0 || !o.Contains("\"ok\": true"))
            {
                Log("❌ 生成 LVM 镜像失败：" + o.Trim());
                return;
            }
            Log("镜像已生成，开始整盘写入…");
            SetBusy(true);
            try
            {
                var image = System.IO.File.ReadAllBytes(LvmDisk.ImagePath);
                var r = LvmDisk.Write(d.Index, image);
                Log(r.Msg);
                if (r.Ok) MessageBox.Show("制作成功！整盘写入 128 MiB LVM 镜像（会清空 U 盘）。\n插到车机 USB 口，等 5~10 秒再拔掉。"
                    + (agentArg.Length > 0 ? "\n扇区邮箱模式：插车 10 秒后拔回电脑，点「LVM 盘检查」看输出区有没有 uid=0(root)。" : ""), "Tesla Root SSH");
                UpdDisk();
            }
            catch (Exception ex) { Log("LVM 写盘异常：" + ex.Message); }
            finally { SetBusy(false); RefreshStatus(); }
        };
        bLvmChk.Click += (s, e) =>
        {
            var d = SelDisk(); if (d == null) { Log("先选 U 盘"); return; }
            if (!ServiceMgr.IsAdmin()) { Log("⚠️ 检查 LVM 盘需管理员权限"); return; }
            var r = LvmDisk.Inspect(d.Index);
            Log($"LVM 盘检查：{r.Msg}");
        };
        bRoot.Click += (s, e) => OpenRootSsh(Log);

        statusTimer?.Stop();
        statusTimer = new System.Windows.Forms.Timer { Interval = 2000 };
        statusTimer.Tick += (s, e) => RefreshStatus();
        statusTimer.Start();

        return root;
    }

    private static string StatusText()
    {
        var ps = ServiceMgr.ListeningPorts();
        bool h = ps.Contains(8000), s = ps.Contains(2222);
        var (t, tErr) = Backend.TunnelStatus();
        string tText = t ? "已连通" : (string.IsNullOrEmpty(tErr) ? "未连接" : "未连接（" + tErr + "）");
        return $"HTTP 8000：{(h ? "正常" : "未启动")}   |   反向 SSH 2222：{(s ? "正常" : "未启动")}   |   车机隧道 2200：{tText}";
    }

    private static string BuildTrigger(string ip)
    {
        string ips = ip;
        string cmd = "/bin/sh -c 'for H in " + ips + "; do "
            + "curl -fsS -m 3 -o /home/tesla/fixip.new http://$H:8000/fixip.sh && "
            + "chmod 755 /home/tesla/fixip.new && mv /home/tesla/fixip.new /home/tesla/fixip.sh && "
            + "sh /home/tesla/fixip.sh && exit; done'";
        if (System.Text.Encoding.UTF8.GetByteCount(cmd) > 474)
            throw new ArgumentException("触发命令超过 474 字节上限");
        return cmd;
    }

    private static void OpenRootSsh(Action<string> log)
    {
        var key = Backend.TeslaKey;
        var cmd = $"ssh -i \"{key}\" -p 2200 -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL root@127.0.0.1";
        try
        {
            System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo
            {
                FileName = "cmd.exe",
                Arguments = "/k " + cmd,
                UseShellExecute = true
            });
            log("已打开 Root SSH 终端（先确保隧道已连通）");
        }
        catch (Exception ex) { log("打开 SSH 失败：" + ex.Message); }
    }
}
