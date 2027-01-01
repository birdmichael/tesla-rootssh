import SwiftUI
import AppKit
import Foundation

// MARK: - 资源路径
enum Paths {
    static var scriptsDir: String { Bundle.main.resourcePath.map { $0 + "/scripts" } ?? "" }
    static let python = "/usr/bin/python3"
    static var vendor: String { scriptsDir + "/_vendor" }
    /// 本机生成的 id_tesla（不在仓库 / 发布物里；见 ssh_keys.py / issue #44）
    static var sshKey: String {
        NSHomeDirectory() + "/Library/Application Support/TeslaRootSSH/ssh/id_tesla"
    }
}

enum FileRecovery {
    static func stage(_ original: Data, directory: URL? = nil) throws -> URL {
        let fm = FileManager.default
        let folder = try directory ?? fm.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                             appropriateFor: nil, create: true)
            .appendingPathComponent("TeslaRootSSH/Recovery", isDirectory: true)
        try fm.createDirectory(at: folder, withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        let file = folder.appendingPathComponent(UUID().uuidString + ".original")
        try original.write(to: file, options: .withoutOverwriting)
        try fm.setAttributes([.posixPermissions: 0o400], ofItemAtPath: file.path)
        guard try Data(contentsOf: file) == original else { throw CocoaError(.fileReadCorruptFile) }
        return file
    }
}

// MARK: - 数据模型
struct NicInfo: Decodable, Identifiable {
    let name: String; let ip: String; let mac: String
    var id: String { name }
    var label: String { "\(name) | \(ip) | \(mac.isEmpty ? "--" : mac)" }
}

struct DiskInfo: Decodable, Identifiable {
    let device: String
    let model: String?
    let sectors: Int?
    let size_gb: Double?
    let bps: Int?
    let lba: Int?
    let eligible: Bool?
    let reason: String?
    let media_id: String?
    let id_source: String?
    let total_bytes: Int?
    let logical_blocks: Int?
    let in_sector: Int?
    var id: String { device }
    var label: String {
        let m = model ?? "外接盘"
        let gb = size_gb.map { String(format: "%.1f GB", $0) } ?? "?"
        let lb = logical_blocks.map { "\($0) 逻辑块" } ?? "?"
        return "\(device) | \(m) | \(gb) | \(lb)"
    }
}

struct CfgItem: Decodable, Identifiable {
    let key: String; let kind: String; let module: String; let desc: String
    let def: String; let current: String; let initial: String?
    let changed: Bool; let editable: Bool
    let liveMissing: Bool?; let source: String?; let snapshot: String?
    var id: String { key }
    var isLiveMissing: Bool { liveMissing == true }
    enum CodingKeys: String, CodingKey {
        case key, kind, module, desc, current, initial, changed, editable, source, snapshot
        case def = "default"
        case liveMissing = "live_missing"
    }
}

struct CfgDump: Decodable {
    let tunnel: Bool; let offline: Bool
    let total: Int; let editable: Int; let changed: Int
    let liveMissing: Int?
    let items: [CfgItem]
    let vehicle: String?
    let backupWarning: String?
    enum CodingKeys: String, CodingKey {
        case tunnel, offline, total, editable, changed, items, vehicle
        case backupWarning = "backup_warning"
        case liveMissing = "live_missing"
    }
}

struct FileEntry: Decodable, Identifiable {
    let name: String; let path: String; let isDir: Bool
    let size: Int; let mode: String; let mtime: String?
    // Swift 字符串会将部分不同编码视作相等。文件标识必须逐字节区分。
    var id: Data { Data(path.utf8) }
}

// MARK: - 后端
@MainActor
final class Backend: ObservableObject {
    // 服务状态
    @Published var httpUp = false
    @Published var sshUp = false
    @Published var tunnelUp = false
    @Published var tunnelError = ""
    @Published var servicesRunning = false
    @Published var statusLine = "未启动"
    @Published var logs = "（暂无日志）"

    // 网卡 / 磁盘
    @Published var nics: [NicInfo] = []
    @Published var selectedNic = ""
    @Published var disks: [DiskInfo] = []
    @Published var selectedDisk = ""
    @Published var usbMsg = ""
    @Published var busy = false

    // 300.12 LVM 触发链（整盘 128 MiB，会清空 U 盘）
    @Published var lvmMsg = ""
    @Published var lvmBusy = false
    /// 车机芯片：amd（Ryzen，默认）/ atom（Intel MCU2）——两者 LVM 元数据 pe 调参不同
    @Published var lvmChip = "amd"
    /// 300.12 盘面代理：ssh（默认，LBA 131072 = ssh_agent.sh 反连 PC）
    /// / sector（扇区邮箱，预埋 id; uname -a，免网络）/ sector_trigger（扇区邮箱 + 预埋拉 fixip.sh 的触发命令）
    @Published var lvmAgent = "ssh"

    // 配置页
    @Published var cfg: CfgDump?
    @Published var cfgLoading = false
    @Published var cfgMsg = ""
    @Published var restoringConfig = false
    @Published var writingConfig = false

    // 自定义命令
    @Published var cmdOutput = "（等待命令）"
    @Published var cmdHistory: [String] = []

    // 文件管理
    @Published var files: [FileEntry] = []
    @Published var filePath = "/home/tesla"
    @Published var fileMsg = ""
    @Published var fileText = ""
    @Published private(set) var openedPath: String?
    var openedFileID: Data? { openedPath.map { Data($0.utf8) } }
    @Published private(set) var directoryReady = false
    @Published private(set) var savingFile = false
    @Published private(set) var readingFiles = false
    private var fileRequest = UUID()
    private var hasUnconfirmedDraft = false
    private var openedOriginal: Data?
    private var refreshingStatus = false

    // 远程哨兵回放（mcu-mods）
    @Published var mcuStatus: [String: Any] = [:]
    @Published var mcuMsg = "点「读取现状」查看车机当前补丁 / xpin / 标志文件状态"
    @Published var mcuBusy = false
    @Published var mcuLocateMsg = ""

    // 车机库补丁组（car_patch.py：vent / theater / drivemodes / otahide / summon / fsd / noelon）
    @Published var cgList: [[String: Any]] = []
    @Published var cgStatus: [String: Any] = [:]
    @Published var cgMsg = "点「读取现状」查看各组补丁状态"
    @Published var cgBusy = false
    @Published var cgPicked = ""

    // SR 显示增强（sr_enhance.py：libApVizGodot + ap_visualization.zip）
    @Published var srStatus: [String: Any] = [:]
    @Published var srMsg = "点「读取现状」查看 SR 增强状态"
    @Published var srBusy = false
    @Published var srSide = 2          // 路口鸟瞰门限：0 关 / 2 / 3

    @Published var apBusy = false
    @Published var apToken = ""
    @Published var apMfiDir: String?
    @Published var apMsg = ""

    // EAP 无模块（eap_mod.py：sdv VAPI_autopilot=2 + keepalive + 开机自启）
    @Published var eapStatus: [String: Any] = [:]
    @Published var eapMsg = "点「读取现状」查看 EAP keepalive 状态"
    @Published var eapBusy = false

    // 车机重启后一键恢复（restore.py）
    @Published var restoreMsg = "点「查看记录」看已安装补丁记录"
    @Published var restoreBusy = false

    // 豆包语音控车（assistant_mod.py：D-Bus 直调车控 + 豆包开关）
    @Published var assistantStatus: [String: Any] = [:]
    @Published var assistantMsg = "点「读取现状」查看豆包语音 / car-assist 状态"
    @Published var assistantBusy = false

    private var agentProc: Process?
    private var revProc: Process?

    // MARK: 执行
    nonisolated static func run(_ cmd: String, env: [String: String]? = nil, fileContent: Bool = false) -> (Int32, String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", cmd]
        if let env = env {
            var e = ProcessInfo.processInfo.environment
            for (k, v) in env { e[k] = v }
            p.environment = e
        }
        let pipe = Pipe()
        p.standardOutput = pipe
        if fileContent { p.standardError = FileHandle.nullDevice }
        else { p.standardError = pipe }
        do { try p.run() } catch { return (1, "run error: \(error)") }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        guard let output = String(data: data, encoding: .utf8) else {
            return (fileContent ? 1 : p.terminationStatus, "")
        }
        return (p.terminationStatus, output)
    }

    nonisolated static func runAsync(_ cmd: String, env: [String: String]? = nil, fileContent: Bool = false) async -> (Int32, String) {
        await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                cont.resume(returning: Backend.run(cmd, env: env, fileContent: fileContent))
            }
        }
    }

    nonisolated static func q(_ s: String) -> String {
        "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }

    /// AppleScript 的字符串字面量必须用双引号，且内部反斜杠与双引号要转义。
    /// 直接把 shell 的单引号形式塞进 `do shell script ...` 会报 -2741 语法错误。
    nonisolated static func osaq(_ s: String) -> String {
        "\"" + s.replacingOccurrences(of: "\\", with: "\\\\")
                  .replacingOccurrences(of: "\"", with: "\\\"") + "\""
    }

    /// 把 make_usb.py 的 JSON 结果转成用户能直接看懂的提示。
    /// 关键：不要把整段 JSON 塞进界面（会被截断，恰好丢掉最有用的字段）。
    nonisolated static func friendly(_ o: String) -> String {
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return String(o.suffix(300))
        }
        let msg = (j["msg"] as? String) ?? ""
        let log = (j["diag_log"] as? String) ?? ""
        var out = msg.isEmpty ? "写盘失败（未返回原因）" : msg
        if let euid = j["euid"] as? Int { out += "\n（进程 euid=\(euid)）" }
        if !log.isEmpty { out += "\n诊断日志：\(log)" }
        return out
    }

    nonisolated static func jsonMsg(_ o: String) -> String {
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return "" }
        return (j["msg"] as? String) ?? ""
    }

    struct RunResult {
        let markerCount: Int
        let exitCode: Int?
        let json: [String: Any]?
        let raw: String
        let msg: String
    }

    nonisolated static func jsonBool(_ j: [String: Any]?, _ k: String) -> Bool? {
        return ResultParser.strictBool(j, k)
    }

    nonisolated static func jsonString(_ j: [String: Any]?, _ k: String) -> String? {
        return ResultParser.strictString(j, k)
    }

    /// 统一 CR/LF 后严格解析：必须唯一 __EXIT=<码> 标记与完整 JSON 对象；缺失即 nil/未知。
    nonisolated static func parseRunResult(_ o: String) -> RunResult {
        let p = ResultParser.parse(o)
        return RunResult(markerCount: p.markerCount, exitCode: p.exitCode,
                         json: p.json, raw: p.raw, msg: p.msg)
    }

    /// 确认前无提权预检（不提升权限，仅基于 diskutil 信息与备份目录，不读原始盘面/不校验 CRC 与空闲）：
    /// 只对明确支持的非 GPT MBR 布局允许进入确认；退出码非 0、JSON 缺字段/类型不对或未知结果一律阻止。
    nonisolated static func preflight(_ dev: String)
        -> (blocked: Bool, reason: String, hasBackup: Bool, backupState: String, candidate: String) {
        let cmd = "cd \(q(Paths.scriptsDir)) && \(Paths.python) "
            + "\(q(Paths.scriptsDir + "/make_usb.py")) --preflight \(q(dev))"
        let (rc, o) = run(cmd, env: ["PYTHONPATH": Paths.vendor])
        let p = ResultParser.parse(o)
        guard let j = p.json else {
            return (true, "预检失败/结果未知（退出码 \(rc)）：" + String(o.suffix(200)), false, "", "")
        }
        guard let okV = ResultParser.strictBool(j, "ok"),
              let forbiddenV = ResultParser.strictBool(j, "forbidden") else {
            return (true, "预检结果缺少严格布尔字段 ok/forbidden，已阻止：" + String(o.suffix(200)), false, "", "")
        }
        let hasBackup = ResultParser.strictBool(j, "needs_overwrite_confirmation")
            ?? ResultParser.strictBool(j, "has_backup") ?? false
        let backupState = ResultParser.strictString(j, "backup_state") ?? ""
        let candidate = ResultParser.strictString(j, "backup_candidate") ?? ""
        let reason = ResultParser.strictString(j, "reason") ?? ""
        if rc != 0 || forbiddenV || !okV {
            return (true, reason.isEmpty ? "预检未通过（退出码 \(rc)，禁止的布局或目标盘不可用）" : reason,
                    hasBackup, backupState, candidate)
        }
        return (false, reason, hasBackup, backupState, candidate)
    }

    /// 写入/恢复前的明确确认（默认按钮为取消，必须主动点继续）
    @MainActor
    func confirmDedicated(title: String, text: String, okTitle: String) -> Bool {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = title
        alert.informativeText = text
        let cancel = alert.addButton(withTitle: "取消")
        let ok = alert.addButton(withTitle: okTitle)
        cancel.keyEquivalent = "\r"
        ok.keyEquivalent = ""
        return alert.runModal() == .alertSecondButtonReturn
    }

    /// lvm_usb.py --inspect 的 JSON → 一行可读的判读。
    /// 最关键的是 ran：LBA 131329 首字节 'L' = 越界写命中过（加载器跑过）。
    /// 扇区邮箱盘（agent_mode=sector）再读命令区 / 输出区 / 状态区：out 里有 uid=0(root) 就是 ROOT。
    nonisolated static func lvmFriendly(_ o: String) -> String {
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return String(o.suffix(300))
        }
        let chip = (j["chip"] as? String) ?? ""
        let hosts = (j["hosts"] as? String) ?? ""
        let mode = (j["agent_mode"] as? String) ?? ""
        var out = "设备 \((j["model"] as? String) ?? "?")  \(j["size_gb"] ?? "?") GB"
        if j["is_lvm_boot"] as? Bool == true {
            let cn = chip == "atom" ? "Atom（Intel MCU2 · ice）" : (chip == "amd" ? "AMD（Ryzen · infoz）" : chip)
            out += "\n✅ 300.12 LVM 触发盘，芯片 \(cn.isEmpty ? "?" : cn)"
        } else {
            out += "\n❌ 不是 300.12 的 LVM 触发盘（blob 的 sha256 不匹配任何芯片）"
        }
        if mode == "sector" { out += "；代理 = 扇区邮箱（免网络）" }
        else if j["has_agent"] as? Bool == true { out += "；代理 = SSH 反连 ssh_agent.sh" }
        if mode != "sector" {
            if hosts.isEmpty { out += "；REV_HOSTS 为空" } else { out += "；REV_HOSTS=\(hosts)" }
        }
        if j["ran"] as? Bool == true {
            out += "\n✅ 车机跑过这个盘（LBA 131329 = 0x4C）——越界写命中了 cmd->filter"
        } else if let m = j["marker_byte"] as? Int {
            out += String(format: "\n⚠️ 车机没跑过这个盘（LBA 131329 = 0x%02X，不是 0x4C）"
                          + "——芯片/pe 不匹配，或 udev 没起 pvscan；看 esp32/README.md 的分段判读", m)
        }
        if mode == "sector" {
            let cmd = (j["cmd"] as? String) ?? ""
            let st = (j["status"] as? String) ?? ""
            let outTxt = (j["out"] as? String) ?? ""
            if !cmd.isEmpty { out += "\n命令区 131200：" + cmd.replacingOccurrences(of: "\n", with: " ⏎ ").prefix(160) }
            if !st.isEmpty { out += "\n状态 131328：\(st)" }
            if !outTxt.isEmpty { out += "\n输出区 131264：\n\(outTxt.prefix(1200))" }
            if j["root_confirmed"] as? Bool == true {
                out += "\n✅ ROOT CONFIRMED：输出区含 uid=0(root)"
            } else if j["ran"] as? Bool == true && outTxt.isEmpty {
                out += "\n⚠️ 加载器跑过但输出区还空：插车等 10 秒以上再拔；或检查 131200 的 id 是否递增（改命令要换 id）"
            }
        }
        return out
    }

    func pyScript(_ name: String, _ args: [String] = []) async -> (Int32, String) {
        let a = args.map(Backend.q).joined(separator: " ")
        let cmd = "cd \(Backend.q(Paths.scriptsDir)) && \(Paths.python) \(Backend.q(name)) \(a)"
        return await Backend.runAsync(cmd, env: ["PYTHONPATH": Paths.vendor])
    }

    // MARK: 服务
    private func launch(_ script: String) -> Process? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: Paths.python)
        p.arguments = [Paths.scriptsDir + "/" + script]
        p.currentDirectoryURL = URL(fileURLWithPath: Paths.scriptsDir)
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = Paths.vendor
        p.environment = env
        let logPath = Paths.scriptsDir + "/" + script + ".out"
        FileManager.default.createFile(atPath: logPath, contents: nil)
        if let fh = FileHandle(forWritingAtPath: logPath) {
            p.standardOutput = fh; p.standardError = fh
        }
        do { try p.run(); return p } catch { return nil }
    }

    func startServices(silent: Bool = false) async {
        guard !Paths.scriptsDir.isEmpty else { statusLine = "资源缺失"; return }
        statusLine = "启动中…"
        stopServices(quiet: true)
        _ = await pyScript("make_fixip.py", ["--nics", selectedNic])
        agentProc = launch("agent_server.py")
        revProc = launch("rev_ssh_server.py")
        servicesRunning = true
        statusLine = "后台服务已就绪：HTTP 8000 / 反向 SSH 2222"
        refreshStatus()
    }

    func stopServices(quiet: Bool = false) {
        // 仅终止本实例持有的进程，不能根据脚本名终止其它工作区。
        if let p = agentProc, p.isRunning { p.terminate() }
        if let p = revProc, p.isRunning { p.terminate() }
        agentProc = nil
        revProc = nil
        servicesRunning = false
        if !quiet { statusLine = "已停止后台服务" }
        refreshStatus()
    }

    func refreshStatus() {
        guard !refreshingStatus else { return }
        refreshingStatus = true
        Task {
            defer { refreshingStatus = false }
            await readStatus()
        }
    }

    private func readStatus() async {
        let (_, o1) = await Backend.runAsync("lsof -nP -iTCP:8000 -sTCP:LISTEN 2>/dev/null | grep -c Python")
        httpUp = (Int(o1.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0) > 0
        let (_, o2) = await Backend.runAsync("lsof -nP -iTCP:2222 -sTCP:LISTEN 2>/dev/null | grep -c Python")
        sshUp = (Int(o2.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0) > 0
        let cmd3 = "cd \(Backend.q(Paths.scriptsDir)) && \(Paths.python) "
            + "\(Backend.q(Paths.scriptsDir + "/car_config.py")) --tunnel-status"
        let (rc3, o3) = await Backend.runAsync(cmd3)
        if rc3 == 0, let d3 = o3.data(using: .utf8),
           let j3 = try? JSONSerialization.jsonObject(with: d3) as? [String: Any],
           let up3 = j3["up"] as? Bool {
            tunnelUp = up3
            tunnelError = (j3["error"] as? String) ?? ""
        } else {
            let (rc4, _) = await Backend.runAsync("nc -z -G 1 127.0.0.1 2200 2>/dev/null")
            tunnelUp = (rc4 == 0)
            tunnelError = ""
        }
    }
}

extension Backend {
    // MARK: 网卡 / 磁盘
    func refreshNics() async {
        let (rc, o) = await pyScript("netinfo.py", ["--json"])
        guard rc == 0, let d = o.data(using: .utf8),
              let arr = try? JSONDecoder().decode([NicInfo].self, from: d) else { return }
        nics = arr
        if selectedNic.isEmpty || !arr.contains(where: { $0.ip == selectedNic }) {
            selectedNic = arr.first(where: { $0.ip == arr.first?.ip })?.ip ?? (arr.first?.ip ?? "")
        }
    }

    func refreshDisks() async {
        let prev = disks.first { $0.device == selectedDisk }
        let (rc, o) = await pyScript("make_usb.py", ["--info"])
        guard rc == 0, let d = o.data(using: .utf8),
              let arr = try? JSONDecoder().decode([DiskInfo].self, from: d) else { return }
        let usable = arr.filter { $0.eligible ?? false }
        disks = usable
        // 初始不选盘；刷新只按唯一身份+几何保留原选择，换盘复用设备名/编号也不沿用
        if let prev = prev, let same = usable.first(where: {
            $0.device == prev.device && $0.media_id == prev.media_id
            && $0.total_bytes == prev.total_bytes && $0.bps == prev.bps
            && $0.lba == prev.lba && $0.in_sector == prev.in_sector
        }) {
            selectedDisk = same.device
        } else {
            selectedDisk = ""
        }
    }

    func diskDesc(_ d: DiskInfo) -> String {
        let m = d.model ?? "外接盘"
        let gb = d.size_gb.map { String(format: "%.1f GB", $0) } ?? "?"
        let lba = d.lba.map(String.init) ?? "—"
        let lb = d.logical_blocks.map(String.init) ?? "—"
        let bps = d.bps.map(String.init) ?? "—"
        let ins = d.in_sector.map(String.init) ?? "—"
        return "\(d.device) | \(m) | \(gb) | LBA \(lba)（逻辑块 \(lb) 个，每块 \(bps) 字节，块内偏移 \(ins) 字节）"
    }

    func expectArgs(_ t: DiskInfo) -> String {
        return "--expect-id \(Backend.q(t.media_id ?? "")) --expect-total \(t.total_bytes ?? 0)"
            + " --expect-bps \(t.bps ?? 0) --expect-lba \(t.lba ?? 0) --expect-in-sector \(t.in_sector ?? 0)"
    }

    // MARK: 一键制作 U 盘并启动 SSH
    func createUSB() async {
        guard !selectedDisk.isEmpty else { usbMsg = "⚠️ 先选择 U 盘（点“刷新 U 盘”）"; return }
        guard let target = disks.first(where: { $0.device == selectedDisk }) else {
            selectedDisk = ""; usbMsg = "⚠️ 所选 U 盘已不在列表，已清空选盘，请刷新后重选"; return
        }
        let ip = selectedNic.isEmpty ? (nics.first?.ip ?? "") : selectedNic
        guard !ip.isEmpty else { usbMsg = "⚠️ 未探测到电脑 IP，请检查网络"; return }
        if (target.id_source ?? "") != "uuid" {
            selectedDisk = ""
            usbMsg = "❌ 所选 U 盘缺少可靠 UUID 介质标识，已清空选盘，请刷新后重选。"
            return
        }
        let pre = Backend.preflight(target.device)
        if pre.blocked {
            usbMsg = "❌ 预检未通过（确认前已阻止）：\n" + pre.reason
            return
        }
        let desc = diskDesc(target)
        if !confirmDedicated(
            title: "确认写入专用 U 盘",
            text: "将向 \(desc) 的末尾 N-2 扇区写入触发载荷。\n\n本工具不保证保留盘上原有文件：若目标区间落在分区/文件系统内，可能覆盖文件内容或分区元数据。\n\n仅支持带可靠 UUID、非 GPT（目标不得落在 GPT 元数据区域）的有效 MBR 布局专用空盘。预检不提升权限，也不替代实际写入前的严格校验。确认继续写入？",
            okTitle: "继续写入") {
            usbMsg = "已取消写入。"; return
        }
        // 已有备份的覆盖确认不在这里基于预检布尔值做：由实际提权写入身份按候选/布局状态返回，
        // UI 再绑定具体候选与状态进行确认与重试，避免把旧确认用到已更换的备份上。
        var overwriteBackup = false
        var overwriteCandidate = ""
        var overwriteState = ""
        var overwriteLayout = ""
        var confirmCount = 0
        busy = true
        defer { busy = false }
        usbMsg = "① 准备后台服务…"
        await startServices(silent: true)
        // 写前复核：起服务的这几秒里 U 盘可能被拔掉 / 重新枚举（盘号变了），
        // 提权后拿旧盘号去写会报「读不到设备几何信息」
        if !FileManager.default.fileExists(atPath: target.device) {
            let old = target.device
            await refreshDisks()
            usbMsg = "⚠️ U 盘 \(old) 已不在（拔出 / 重新枚举，盘号变了），已刷新列表，请确认新盘号后再点一次。"
                   + (selectedDisk.isEmpty ? "" : "\n当前选中：\(selectedDisk)")
            return
        }
        usbMsg = "② 只写末 512 字节到 \(target.device)，请输入系统密码…"
        // 用 App 自身二进制写盘（不是 python）：TCC 的授权归属是真正执行 open() 的进程，
        // 走 python 时归属 python3.13，用户在「完全磁盘访问」里给 RootSSH.app 勾选不生效。
        let exe = Bundle.main.executablePath ?? Paths.scriptsDir + "/../MacOS/RootSSH"
        while true {
            let owArg = overwriteBackup
                ? " --overwrite-backup --overwrite-candidate \(Backend.q(overwriteCandidate))"
                    + " --overwrite-state \(Backend.q(overwriteState)) --overwrite-layout \(Backend.q(overwriteLayout))"
                : ""
            let inner = "\(Backend.q(exe)) --write-tail \(Backend.q(target.device)) \(Backend.q(ip)) --allow-dedicated\(owArg) \(expectArgs(target))"
            let wrapped = inner + "; echo __EXIT=$?"
            let osa = "do shell script \(Backend.osaq(wrapped)) with administrator privileges"
            let (rc, o) = Backend.run("osascript -e \(Backend.q(osa))")
            let res = Backend.parseRunResult(o)
            // 只在完全没有 JSON/退出码标记时才把 -128 视为用户取消，避免搜索 JSON 文本
            if res.markerCount == 0 && res.json == nil && o.contains("-128") {
                usbMsg = "已取消写入。"; return
            }
            if res.markerCount != 1 || res.exitCode == nil || res.json == nil {
                let why = res.markerCount != 1 ? "缺少唯一退出码标记（marker=\(res.markerCount)，外层 rc=\(rc)）"
                    : (res.json == nil ? "未收到完整 JSON（外层 rc=\(rc)）" : "退出码缺失")
                usbMsg = "❌ 制作结果未知：\(why)\n" + String(res.raw.suffix(300))
                return
            }
            let code = res.exitCode!
            if Backend.jsonBool(res.json, "identity_mismatch") == true {
                selectedDisk = ""
                usbMsg = "❌ 已取消写入：设备身份/几何与确认时不一致，已清空选盘。\n\(res.msg)"
                return
            }
            guard let okV = Backend.jsonBool(res.json, "ok") else {
                usbMsg = "❌ 制作结果未知：JSON 缺少严格布尔类型 ok 字段\n" + res.msg
                return
            }
            if !okV {
                // 实际写入身份发现已有备份、布局变化或确认后候选/状态变化：显示当时状态并要求再次确认
                if Backend.jsonBool(res.json, "needs_overwrite_confirmation") == true {
                    if confirmCount >= 8 {
                        usbMsg = "❌ 备份候选或磁盘状态在确认过程中反复变化，已停止写入（未修改原盘），请人工核对。"
                        return
                    }
                    let st = Backend.jsonString(res.json, "backup_state") ?? ""
                    let tok = Backend.jsonString(res.json, "backup_candidate") ?? ""
                    let lay = Backend.jsonString(res.json, "backup_layout_sha256") ?? ""
                    if tok.isEmpty || lay.isEmpty {
                        usbMsg = "❌ 备份冲突结果缺少候选或布局标识，已停止写入（未修改原盘），请人工核对。"
                        return
                    }
                    let extra: String
                    if st == "layout_changed" {
                        extra = "当前磁盘布局与已有备份时不一致，请特别核对是否仍是同一用途的专用盘；旧备份布局与当前不符。\n\n"
                    } else if confirmCount > 0 {
                        extra = "确认后备份候选、状态或磁盘布局已发生变化，请重新核对。\n\n"
                    } else {
                        extra = ""
                    }
                    if confirmDedicated(
                        title: "该盘已有原始备份",
                        text: extra + "继续写入将把当前盘面（本次操作前状态）保存为新的唯一原始备份，并把旧原始备份归档为 .old（不参与自动恢复；若前次尚未恢复，之后自动恢复只会回到上次制作后的盘面）。\n\n\(res.msg)\n\n确认覆盖原始备份？",
                        okTitle: "确认覆盖原始备份") {
                        overwriteBackup = true
                        overwriteCandidate = tok
                        overwriteState = st
                        overwriteLayout = lay
                        confirmCount += 1
                        usbMsg = "③ 已确认覆盖候选（\(st)），正在重试写入…"
                        continue
                    }
                    usbMsg = "已取消写入（该盘已有原始备份，未修改原盘）。"
                    return
                }
                let reason = res.msg.isEmpty ? String(res.raw.suffix(300)) : res.msg
                usbMsg = "❌ 制作失败（退出码 \(code)）：\n" + reason
                return
            }
            guard let ws = Backend.jsonString(res.json, "write_state"),
                  let vs = Backend.jsonString(res.json, "verify_state") else {
                usbMsg = "❌ 制作结果未知：成功 JSON 缺少严格字符串 write_state/verify_state\n" + res.msg
                return
            }
            if rc == 0 && code == 0 && okV && ResultParser.isSuccessState(ws, vs) {
                usbMsg = "✅ 制作成功：插到车机 USB 口，等 3~5 秒再拔掉。\n" + res.msg
            } else {
                usbMsg = "❌ 制作结果异常（退出码 \(code)，外层 rc=\(rc)）：写入=\(ws)，验证=\(vs)\n" + res.msg
            }
            return
        }
    }

    func inspectDisk() async {
        guard !selectedDisk.isEmpty else { usbMsg = "⚠️ 先选择 U 盘"; return }
        let py = "\(Paths.python) \(Backend.q(Paths.scriptsDir + "/make_usb.py")) --inspect \(Backend.q(selectedDisk))"
        let script = "cd \(Backend.q(Paths.scriptsDir)) && " + py
        let osa = "do shell script \(Backend.osaq(script)) with administrator privileges"
        let (_, o) = Backend.run("osascript -e \(Backend.q(osa))")
        usbMsg = "扇区检查：\n" + o
    }

    func restoreDisk() async {
        guard !selectedDisk.isEmpty else { usbMsg = "⚠️ 先选择 U 盘"; return }
        guard let target = disks.first(where: { $0.device == selectedDisk }) else {
            selectedDisk = ""; usbMsg = "⚠️ 所选 U 盘已不在列表，已清空选盘，请刷新后重选"; return
        }
        if (target.id_source ?? "") != "uuid" {
            selectedDisk = ""
            usbMsg = "❌ 所选 U 盘缺少可靠 UUID 介质标识，恢复会拒绝；已清空选盘，请刷新后重选。"
            return
        }
        let pre = Backend.preflight(target.device)
        if pre.blocked {
            usbMsg = "❌ 恢复预检未通过（确认前已阻止）：\n" + pre.reason
            return
        }
        let desc = diskDesc(target)
        if !confirmDedicated(
            title: "确认恢复 U 盘原扇区",
            text: "将把唯一的原始扇区备份写回 \(desc)。\n\n只接受与当前盘 UUID 强标识、容量、块长、位置、布局和摘要均匹配的当前版本（v6）原始扇区备份（旧版 v2/v3/v4/v5 及裸 .bak 不兼容，请保留旧件并人工核对；重新制作备份只能备份当前盘面、无法找回历史内容；残缺、身份不符及 GPT 元数据布局一律拒绝）；找不到或多份匹配时停止自动选择并提示人工核对；恢复前核对布局与盘面状态，只替换目标区并整块回读验证；盘面已是原文时直接返回不写。\n\n恢复写入仍可能覆盖该盘当前内容，请确认这是要恢复的专用盘。确认继续恢复？",
            okTitle: "继续恢复") {
            usbMsg = "已取消恢复。"; return
        }
        busy = true
        defer { busy = false }
        let py = "\(Paths.python) \(Backend.q(Paths.scriptsDir + "/make_usb.py")) --restore \(Backend.q(target.device)) --yes \(expectArgs(target))"
        let script = "cd \(Backend.q(Paths.scriptsDir)) && " + py
        let wrapped = script + "; echo __EXIT=$?"
        let osa = "do shell script \(Backend.osaq(wrapped)) with administrator privileges"
        let (rc, o) = Backend.run("osascript -e \(Backend.q(osa))")
        let res = Backend.parseRunResult(o)
        if res.markerCount == 0 && res.json == nil && o.contains("-128") {
            usbMsg = "已取消恢复。"; return
        }
        if res.markerCount != 1 || res.exitCode == nil || res.json == nil {
            let why = res.markerCount != 1 ? "缺少唯一退出码标记（marker=\(res.markerCount)，外层 rc=\(rc)）"
                : (res.json == nil ? "未收到完整 JSON（外层 rc=\(rc)）" : "退出码缺失")
            usbMsg = "❌ 恢复结果未知：\(why)\n" + String(res.raw.suffix(300))
            return
        }
        let code = res.exitCode!
        if Backend.jsonBool(res.json, "identity_mismatch") == true {
            selectedDisk = ""
            usbMsg = "❌ 已取消恢复：设备身份/几何与确认时不一致，已清空选盘。\n\(res.msg)"
            return
        }
        guard let okV = Backend.jsonBool(res.json, "ok") else {
            usbMsg = "❌ 恢复结果未知：JSON 缺少严格布尔类型 ok 字段\n" + res.msg
            return
        }
        if !okV {
            // 明确失败（找不到备份/旧版拒绝/布局不符等）直接展示原因
            let reason = res.msg.isEmpty ? String(res.raw.suffix(300)) : res.msg
            usbMsg = "❌ 恢复失败（退出码 \(code)）：\n" + reason
            return
        }
        guard let ws = Backend.jsonString(res.json, "write_state"),
              let vs = Backend.jsonString(res.json, "verify_state") else {
            usbMsg = "❌ 恢复结果未知：成功 JSON 缺少严格字符串 write_state/verify_state\n" + res.msg
            return
        }
        if rc == 0 && code == 0 && okV && ResultParser.isSuccessState(ws, vs) {
            usbMsg = "✅ 恢复成功：" + res.msg
        } else {
            usbMsg = "❌ 恢复结果异常（退出码 \(code)，外层 rc=\(rc)）：写入=\(ws)，验证=\(vs)\n" + res.msg
        }
    }

    // MARK: 300.12（LVM 触发链，整盘 128 MiB，会清空 U 盘）
    /// ① 用当前选中的网卡 IP 生成 128 MiB LVM 镜像（lvm_usb.py --build，含 REV_HOSTS）
    /// ② 以 App 自身身份 osascript 提权整盘写入（TCC 归属同 createUSB）。
    func createLVMUSB() async {
        guard !selectedDisk.isEmpty else { lvmMsg = "⚠️ 先选择 U 盘（点“刷新 U 盘”）"; return }
        let ip = selectedNic.isEmpty ? (nics.first?.ip ?? "") : selectedNic
        guard !ip.isEmpty else { lvmMsg = "⚠️ 未探测到电脑 IP，请检查网络"; return }
        lvmBusy = true
        lvmMsg = "① 准备后台服务（HTTP 8000 / 反向 SSH 2222）…"
        // 和 200.x 的「一键制作」一样先起服务：root 代理会来 HTTP 8000 拉 fixip.sh（EAP 开机自启用它），
        // 隧道也要靠本机的 rev_ssh_server 2222 接车机反连。
        await startServices(silent: true)
        lvmMsg = lvmAgent == "ssh"
            ? "② 生成 128 MiB LVM 镜像（REV_HOSTS=\(ip)）…"
            : "② 生成 128 MiB LVM 镜像（扇区邮箱，\(lvmAgent == "sector_trigger" ? "预埋触发命令 IP=\(ip)" : "预埋 id; uname -a")）…"
        // 选中的网卡 IP 排最前（revwatch 先试它），其余 IP 依次兜底
        var ipArgs = [ip]
        for n in nics where !n.ip.isEmpty && !ipArgs.contains(n.ip) { ipArgs.append(n.ip) }
        var buildArgs = ["--build", "--ips", ipArgs.joined(separator: " "), "--chip", lvmChip]
        if lvmAgent == "sector" { buildArgs += ["--agent", "sector"] }
        if lvmAgent == "sector_trigger" { buildArgs += ["--agent", "sector", "--trigger"] }
        let (brc, bo) = await pyScript("lvm_usb.py", buildArgs)
        guard brc == 0, let bd = bo.data(using: .utf8),
              let bj = try? JSONSerialization.jsonObject(with: bd) as? [String: Any],
              let img = bj["path"] as? String else {
            lvmBusy = false
            lvmMsg = "❌ 生成镜像失败：\n\(bo)"
            return
        }
        // 写前复核：生成镜像这几秒里 U 盘可能被拔掉 / 重新枚举，盘号可能已变化
        if !FileManager.default.fileExists(atPath: selectedDisk) {
            let old = selectedDisk
            await refreshDisks()
            lvmBusy = false
            lvmMsg = "⚠️ U 盘 \(old) 已不在（拔出 / 重新枚举，盘号变了），已刷新列表，请确认新盘号后再点一次。"
                   + (selectedDisk.isEmpty ? "" : "\n当前选中：\(selectedDisk)")
            return
        }
        lvmMsg = "③ 整盘写入 128 MiB 到 \(selectedDisk)（会清空该 U 盘），请输入系统密码…"
        let exe = Bundle.main.executablePath ?? Paths.scriptsDir + "/../MacOS/RootSSH"
        let inner = "\(Backend.q(exe)) --write-lvm \(Backend.q(selectedDisk)) \(Backend.q(img))"
        let osa = "do shell script \(Backend.osaq(inner)) with administrator privileges"
        let (rc, o) = Backend.run("osascript -e \(Backend.q(osa))")
        lvmBusy = false
        if o.contains("-128") { lvmMsg = "已取消写入。"; return }
        if rc == 0 && o.contains("\"ok\": true") {
            lvmMsg = "✅ 300.12 LVM 触发盘制作成功：整盘 128 MiB，会清空 U 盘原有数据。"
                  + "\n插到车机 USB 口，等 5~10 秒再拔掉。"
            if lvmAgent != "ssh" {
                lvmMsg += "\n扇区邮箱模式：插车 10 秒后拔回电脑，点「LVM 盘检查」看输出区有没有 uid=0(root)"
                       + "（或 Linux ice 5.4.302-PLK）。"
            }
        } else {
            lvmMsg = "❌ LVM 写盘失败：\n\(Backend.friendly(o))"
        }
    }

    func inspectLVM() async {
        guard !selectedDisk.isEmpty else { lvmMsg = "⚠️ 先选择 U 盘"; return }
        let (_, o) = await pyScript("lvm_usb.py", ["--inspect", selectedDisk])
        lvmMsg = "LVM 盘检查：\n" + Backend.lvmFriendly(o)
    }

    // MARK: Root SSH
    func openRootSSH() {
        Backend.ensureSSHKey()
        let inner = "ssh -i \(Paths.sshKey) -p 2200 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@127.0.0.1"
        let esc = inner.replacingOccurrences(of: "\"", with: "\\\"")
        let osa = "tell application \"Terminal\" to do script \"\(esc)\"\ntell application \"Terminal\" to activate"
        _ = Backend.run("osascript -e \(Backend.q(osa))")
    }

    // MARK: 日志
    func refreshLogs() {
        let (_, o) = Backend.run("cd \(Backend.q(Paths.scriptsDir)) && tail -n 40 rev_ssh_server.py.out agent_server.py.out rev_ssh.log agent_srv.log 2>/dev/null")
        logs = o.isEmpty ? "（暂无日志）" : o
    }

    // MARK: 车机配置开关
    func loadConfig() async {
        guard !cfgLoading, !restoringConfig, !writingConfig else { return }
        cfgLoading = true; cfgMsg = "正在读取内置配置表 / 车机当前值…"
        let (rc, o) = await pyScript("car_config.py", ["--dump"])
        cfgLoading = false
        guard rc == 0, let d = o.data(using: .utf8),
              let dump = try? JSONDecoder().decode(CfgDump.self, from: d) else {
            cfg = nil
            cfgMsg = "读取失败"; return
        }
        cfg = dump
        if dump.offline {
            cfgMsg = "未读取到车机数据，当前显示内置默认值"
        } else {
            cfgMsg = "已读取车机当前值（共 \(dump.total) 项，可改 \(dump.editable)）"
            if let lm = dump.liveMissing, lm > 0 {
                cfgMsg += "；本构建缺少 \(lm) 个 catalog 键（当前显示为默认值）"
            }
        }
    }

    @discardableResult
    func writeConfig(_ item: CfgItem, _ value: String) async -> Bool {
        let key = item.key
        guard !restoringConfig, !cfgLoading, !writingConfig,
              let id = cfg?.vehicle, let snapshot = item.snapshot,
              cfg?.items.contains(where: { $0.key == key && $0.editable && $0.snapshot == snapshot }) == true else {
            cfgMsg = "请重新读取并选择可改配置"
            return false
        }
        writingConfig = true
        cfgMsg = "写入 \(key) = \(value) …"
        let (rc, o) = await pyScript("car_config.py", ["--write", key, value,
            "--expect-vehicle", id, "--expect-snapshot", snapshot])
        writingConfig = false
        let result = try? JSONSerialization.jsonObject(with: Data(o.utf8)) as? [String: Any]
        let ok = rc == 0 && (result?["ok"] as? Bool) == true
        await loadConfig()
        cfgMsg = ok ? "\(key) 已回读确认" : "\(key) 写入失败，未确认生效"
        return ok
    }

    func restoreConfig(_ items: [CfgItem]) async {
        guard !cfgLoading, !restoringConfig, !writingConfig, let current = cfg, !current.offline,
              let vehicle = current.vehicle, !items.isEmpty else { return }
        restoringConfig = true
        var completed = 0
        var failure: String?
        for item in items {
            let key = item.key
            guard let snapshot = item.snapshot,
                  current.items.contains(where: { $0.key == key && $0.changed && $0.snapshot == snapshot }) else {
                failure = "所选配置已变化"
                break
            }
            cfgMsg = "正在核对并还原 \(key)…"
            let (rc, o) = await pyScript("car_config.py", ["--restore", key,
                "--expect-vehicle", vehicle, "--expect-snapshot", snapshot])
            let result = try? JSONSerialization.jsonObject(with: Data(o.utf8)) as? [String: Any]
            guard rc == 0, result?["ok"] as? Bool == true else {
                failure = "\(key) 未完成，\(result?["msg"] as? String ?? "请核对当前值")"
                break
            }
            completed += 1
        }
        restoringConfig = false
        await loadConfig()
        cfgMsg = "还原核对完成 \(completed)/\(items.count)" + (failure.map { "，已停止。"+$0 } ?? "")
    }

    func exportConfig(dest: String) async {
        let (rc, o) = await pyScript("car_config.py", ["--export", dest])
        let result = try? JSONSerialization.jsonObject(with: Data(o.utf8)) as? [String: Any]
        cfgMsg = rc == 0 && result?["ok"] as? Bool == true ? "已导出到：\(dest)" : "导出失败，请选择独立的 CSV 文件"
    }
}

extension Backend {
    /// 确保本机密钥存在（缺失时用 ssh_keys.py 生成到 app 私有目录；issue #44）。
    nonisolated static func ensureSSHKey() {
        if FileManager.default.fileExists(atPath: Paths.sshKey) { return }
        let cmd = "cd \(Backend.q(Paths.scriptsDir)) && \(Paths.python) \(Backend.q("ssh_keys.py"))"
        _ = Backend.run(cmd, env: ["PYTHONPATH": Paths.vendor])
    }

    // 车机上执行（经反向 SSH 隧道 2200）
    func ssh(_ inner: String, fileContent: Bool = false) async -> (Int32, String) {
        Backend.ensureSSHKey()
        let s = "ssh -i \(Backend.q(Paths.sshKey)) -p 2200 " +
                "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=6 " +
                "root@127.0.0.1 \(Backend.q(inner))"
        return await Backend.runAsync(s, fileContent: fileContent)
    }

    // MARK: 自定义命令
    func runRemote(_ cmd: String) async {
        let c = cmd.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !c.isEmpty else { return }
        if !cmdHistory.contains(c) { cmdHistory.insert(c, at: 0) }
        let (rc, o) = await ssh(c)
        let tag = rc != 0 ? "\n[exit \(rc)]" : ""
        cmdOutput += "\n\n$ \(c)\n\(o)\(tag)"
    }

    // MARK: 文件管理
    fileprivate func canReplaceFileText() -> Bool {
        let edited = openedOriginal.map { !$0.elementsEqual(fileText.utf8) } ?? false
        guard edited || hasUnconfirmedDraft else { return true }
        return confirmDedicated(title: "放弃未保存的修改？",
                                text: "编辑器里的修改尚未确认保存。取消后会保留当前内容。",
                                okTitle: "放弃修改")
    }

    fileprivate func canCloseWindow() -> Bool {
        if savingFile {
            fileMsg = "文件操作尚未完成，请稍后关闭"
            return false
        }
        return canReplaceFileText()
    }

    func listFiles(_ path: String) async {
        guard !savingFile else { return }
        let request = UUID()
        fileRequest = request
        readingFiles = true
        defer { if fileRequest == request { readingFiles = false } }
        let inner = "cd \(Backend.q(path)) 2>/dev/null && for f in * .*; do " +
            "case \"$f\" in .|..) continue;; esac; [ -e \"$f\" ] || continue; " +
            "if [ -d \"$f\" ]; then t=d; else t=f; fi; " +
            "sz=$(wc -c <\"$f\" 2>/dev/null); echo \"$t|$sz|$f\"; done"
        let (rc, o) = await ssh(inner, fileContent: true)
        guard fileRequest == request else { return }
        guard rc == 0 else { fileMsg = "无法进入 \(path)，已保留当前目录"; return }
        var out: [FileEntry] = []
        var seen = Set<Data>()
        var p = path
        if !p.hasSuffix("/") { p += "/" }
        for line in o.split(separator: "\n") {
            let parts = line.split(separator: "|", maxSplits: 2, omittingEmptySubsequences: false)
            guard parts.count == 3, ["d", "f"].contains(String(parts[0])),
                  !parts[2].isEmpty, !parts[2].contains("/"),
                  !parts[2].unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else {
                fileMsg = "目录内容不完整，已保留原列表"
                return
            }
            let isDir = parts[0] == "d"
            let sz = Int(parts[1].trimmingCharacters(in: .whitespaces)) ?? 0
            let name = String(parts[2])
            let entry = FileEntry(name: name, path: p + name, isDir: isDir, size: sz, mode: "", mtime: nil)
            guard seen.insert(entry.id).inserted else {
                fileMsg = "目录中存在重复路径，已保留原列表"
                return
            }
            out.append(entry)
        }
        out.sort { ($0.isDir ? 0 : 1, $0.name) < ($1.isDir ? 0 : 1, $1.name) }
        if let openedFileID, !out.contains(where: { $0.id == openedFileID && !$0.isDir }) {
            guard canReplaceFileText(), fileRequest == request else {
                fileMsg = "已保留当前文件和未保存的修改"
                return
            }
            self.openedPath = nil
            openedOriginal = nil
            fileText = ""
        }
        filePath = path
        files = out
        directoryReady = true
        fileMsg = "\(path)（\(out.count) 项）"
    }

    private func readEditorText(_ path: String) async -> String? {
        let (rc, o) = await ssh("stat -c '%s' \(Backend.q(path)) 2>/dev/null; echo __CUT__; cat \(Backend.q(path))", fileContent: true)
        guard rc == 0, let split = o.range(of: "__CUT__\n"),
              let size = Int(o[..<split.lowerBound].trimmingCharacters(in: .whitespacesAndNewlines)) else {
            return nil
        }
        let body = String(o[split.upperBound...])
        guard size <= 2_000_000, size == body.utf8.count, !body.utf8.contains(0) else {
            return nil
        }
        return body
    }

    func readFile(_ path: String) async {
        guard !savingFile else { return }
        let request = UUID()
        fileRequest = request
        readingFiles = true
        defer { if fileRequest == request { readingFiles = false } }
        fileMsg = "正在读取文件…"
        let content = await readEditorText(path)
        guard fileRequest == request else { return }
        guard let body = content else {
            fileMsg = "读取失败、内容不完整或超过 2 MB，已保留原有内容"
            return
        }
        guard canReplaceFileText(), fileRequest == request else {
            fileMsg = "已保留未保存的修改"
            return
        }
        hasUnconfirmedDraft = false
        openedPath = path
        openedOriginal = Data(body.utf8)
        fileText = body
        fileMsg = "已打开 \(path)"
    }

    func saveFile(_ path: String) async {
        guard openedFileID == Data(path.utf8), let original = openedOriginal, !savingFile, !readingFiles else { fileMsg = "请先打开目标文件"; return }
        savingFile = true
        defer { savingFile = false }
        // 成功后清理临时原件。中断时保留独立的只读原件，重试不会覆盖它。
        let next = Data(fileText.utf8)
        if next == original { fileMsg = "内容没有变化"; return }
        guard let current = await readEditorText(path), original.elementsEqual(current.utf8) else {
            fileMsg = "原文件有变化或无法核对，已停止保存并保留草稿。请先复制草稿并重新打开文件。"
            return
        }
        let recovery: URL
        do {
            recovery = try FileRecovery.stage(original)
        } catch {
            fileMsg = "无法保护原文件，已取消保存：\(error.localizedDescription)"
            return
        }
        let b64 = next.base64EncodedString()
        let (rc, _) = await ssh("cp -f \(Backend.q(path)) \(Backend.q(path + ".bak")) 2>/dev/null && echo \(Backend.q(b64)) | base64 -d > \(Backend.q(path))")
        guard rc == 0 else {
            openedPath = nil
            openedOriginal = nil
            hasUnconfirmedDraft = true
            fileMsg = "保存未确认，请先核对文件。原文保留在 \(recovery.path)"
            return
        }
        openedOriginal = next
        do {
            try FileManager.default.removeItem(at: recovery)
            fileMsg = "已保存（原文件备份为 .bak）"
        } catch {
            fileMsg = "已保存，临时原文未清理：\(recovery.path)"
        }
    }

    func exportFile(_ path: String) async {
        let (rc, o) = await ssh("base64 \(Backend.q(path)) 2>/dev/null", fileContent: true)
        guard rc == 0 else { fileMsg = "导出失败"; return }
        let b64 = o.replacingOccurrences(of: "\n", with: "")
        guard let data = Data(base64Encoded: b64) else { fileMsg = "导出解码失败"; return }
        let name = (path as NSString).lastPathComponent
        let dest = NSHomeDirectory() + "/Desktop/" + name
        do {
            try data.write(to: URL(fileURLWithPath: dest), options: .withoutOverwriting)
            fileMsg = "已导出到：\(dest)"
        } catch {
            fileMsg = "导出失败：\(error.localizedDescription)"
        }
    }

    func uploadFile(localPath: String, remoteDir: String) async {
        guard directoryReady, !savingFile, !readingFiles,
              filePath.utf8.elementsEqual(remoteDir.utf8) else {
            fileMsg = "请先确认目标目录"; return
        }
        let name = (localPath as NSString).lastPathComponent
        var dir = remoteDir; if !dir.hasSuffix("/") { dir += "/" }
        let destination = dir + name
        if openedPath == destination || hasUnconfirmedDraft {
            fileMsg = "当前有同名文件或待核对的草稿，已取消上传。请先核对修改，再打开其他文件。"
            return
        }
        if files.contains(where: { $0.name == name && $0.isDir }) {
            fileMsg = "目标目录中已有同名文件夹"; return
        }
        guard confirmDedicated(title: "确认上传文件？",
                text: "目标路径为 \(destination)。如果已存在同名文件，上传会直接覆盖它，且不会生成 .bak。",
                okTitle: "确认上传") else { fileMsg = "已取消上传"; return }
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: localPath)) else { fileMsg = "读取本地文件失败"; return }
        let b64 = data.base64EncodedString()
        savingFile = true
        let (rc, _) = await ssh("echo \(Backend.q(b64)) | base64 -d > \(Backend.q(dir + name))")
        savingFile = false
        guard rc == 0 else { fileMsg = "上传失败，请核对目标文件"; return }
        await listFiles(remoteDir)
    }
}

// MARK: - 远程哨兵回放（mcu-mods）
extension Backend {
    /// 把 mcu_mod.py 的 JSON 结果转成一段可读文本（步骤 / 校验 / 提示）。
    nonisolated static func mcuFriendly(_ o: String) -> String {
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return String(o.suffix(400))
        }
        var out = (j["msg"] as? String) ?? ""
        if let steps = j["steps"] as? [[String: Any]] {
            for st in steps {
                let mark = (st["ok"] as? Bool) == true ? "✅" : "❌"
                let name = (st["step"] as? String) ?? ""
                let det = (st["detail"] as? String) ?? ""
                out += "\n\(mark) \(name)"
                if !det.isEmpty { out += "  — \(det)" }
            }
        }
        if let checks = j["checks"] as? [[String: Any]] {
            for c in checks {
                let ok = (c["ok"] as? Bool) == true
                out += "\n\(ok ? "✅" : "❌") 补丁#\(c["id"] as? Int ?? 0) 期望 \(c["expect"] as? String ?? "") 实得 \(c["got"] as? String ?? "")"
            }
        }
        if let missing = j["missing"] as? [String], !missing.isEmpty {
            out += "\n⚠️ " + missing.joined(separator: "；")
        }
        if let groups = j["groups"] as? [String: Any] {
            for gid in groups.keys.sorted() {
                guard let g = groups[gid] as? [String: Any],
                      let sk = g["skipped"] as? [[String: Any]], !sk.isEmpty else { continue }
                var order: [String] = []
                var counts: [String: Int] = [:]
                for x in sk {
                    let sub = (x["sub"] as? String) ?? ""
                    if sub.isEmpty { continue }
                    if counts[sub] == nil { order.append(sub); counts[sub] = 0 }
                    counts[sub, default: 0] += 1
                }
                let subs = order.map { s -> String in
                    let n = counts[s] ?? 1
                    return n > 1 ? "\(s) ×\(n)" : s
                }
                let line = "⚠️ \(gid) 安全跳过 \(sk.count) 项" + (subs.isEmpty ? "" : "：" + subs.joined(separator: "；"))
                out += (out.isEmpty ? "" : "\n") + line
            }
        }
        return out.isEmpty ? "（未返回内容）" : out
    }

    func mcuRefresh() async {
        mcuBusy = true
        defer { mcuBusy = false }
        let (rc, o) = await pyScript("mcu_mod.py", ["--status"])
        guard rc == 0, let d = o.data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            mcuMsg = "读取现状失败"; mcuStatus = [:]; return
        }
        mcuStatus = j
        mcuMsg = Backend.mcuFriendly(o)
    }

    func mcuApply() async {
        mcuBusy = true; mcuMsg = "正在打补丁并重启 QtCarServer / qtcar，约 40 秒…"
        defer { mcuBusy = false }
        let (rc, o) = await pyScript("mcu_mod.py", ["--apply"])
        _ = rc
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    func mcuRevert() async {
        mcuBusy = true; mcuMsg = "正在回滚…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--revert"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    /// 实时画面（Live Camera）：hermes-livestream 去 factory 门控 + 摄像头 DataValue。
    func mcuLive() async {
        mcuBusy = true; mcuMsg = "正在开启实时画面（hermes-livestream 去厂测门控）…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--live"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    func mcuLiveRevert() async {
        mcuBusy = true; mcuMsg = "正在回滚实时画面…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--live-revert"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    /// 摄像头能力全放开（三库按符号名打 10 个 VehicleUtils 能力函数）。
    func mcuWebcamFull() async {
        mcuBusy = true; mcuMsg = "正在按符号名放开三库能力函数并重启，约 30~60 秒…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--webcam-full"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    func mcuWebcamFullRevert() async {
        mcuBusy = true; mcuMsg = "正在回滚摄像头全放开…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--webcam-full-revert"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    /// 开摄像头不闪灯：headlightTimerTick 入口短路（31 c0 c3），只关「开摄像头那一下」的闪灯。
    func mcuNoflash() async {
        mcuBusy = true; mcuMsg = "正在关掉开摄像头时的闪灯（短路 headlightTimerTick 入口）…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--noflash"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    func mcuNoflashRevert() async {
        mcuBusy = true; mcuMsg = "正在回滚不闪灯…"
        defer { mcuBusy = false }
        let (_, o) = await pyScript("mcu_mod.py", ["--noflash-revert"])
        let result = Backend.mcuFriendly(o)
        await mcuRefresh()
        mcuMsg = result
    }

    // MARK: EAP（eap_mod.py）
    func eapRefresh() async {
        eapBusy = true; defer { eapBusy = false }
        let (rc, o) = await pyScript("eap_mod.py", ["--status"])
        guard rc == 0, let d = o.data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            eapMsg = "读取 EAP 状态失败"; eapStatus = [:]; return
        }
        eapStatus = j
        eapMsg = Backend.mcuFriendly(o)
    }

    func eapApply() async {
        eapBusy = true; eapMsg = "正在启用 EAP（写 sdv + 起 keepalive + 挂开机自启）…"
        defer { eapBusy = false }
        let (_, o) = await pyScript("eap_mod.py", ["--apply"])
        let result = Backend.mcuFriendly(o)
        await eapRefresh()
        eapMsg = result
    }

    func eapRevert() async {
        eapBusy = true; eapMsg = "正在停用 EAP keepalive 并还原…"
        defer { eapBusy = false }
        let (_, o) = await pyScript("eap_mod.py", ["--revert"])
        let result = Backend.mcuFriendly(o)
        await eapRefresh()
        eapMsg = result
    }

    // MARK: 一键恢复（restore.py）
    func restoreShow() async {
        restoreBusy = true; defer { restoreBusy = false }
        let (_, o) = await pyScript("restore.py", ["--status"])
        restoreMsg = o.isEmpty ? "（无输出）" : o
    }

    func restoreRun() async {
        restoreBusy = true; restoreMsg = "正在按记录重放已装补丁并恢复自定义组件（全屏模型可能需约 1 分钟）…"
        defer { restoreBusy = false }
        let (_, o) = await pyScript("restore.py", ["--restore"])
        restoreMsg = Backend.mcuFriendly(o)
        await mcuRefresh()
        await cgRefresh()
        await srRefresh()
        await eapRefresh()
    }

    /// 拉车机上的 QtCarServer 到本机并重新定位补丁偏移（换固件后用）。
    func mcuLocate() async {
        mcuBusy = true; mcuLocateMsg = "正在从车机拉取 QtCarServer 并定位偏移…"
        defer { mcuBusy = false }
        let (rc, o) = await pyScript("mcu_mod.py", ["--locate"])
        _ = rc
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            mcuLocateMsg = String(o.suffix(300)); return
        }
        guard (j["ok"] as? Bool) == true else {
            mcuLocateMsg = "定位失败：\(j["msg"] as? String ?? "未知原因")"; return
        }
        var out = "来源：\(j["source"] as? String ?? "?")"
        if let note = j["note"] as? String, !note.isEmpty { out += "（\(note)）" }
        if let ps = j["patches"] as? [[String: Any]] {
            for p in ps {
                let off = p["offset"] as? Int ?? 0
                out += "\n#\(p["id"] as? Int ?? 0) \(p["what"] as? String ?? "")"
                out += String(format: "  偏移 0x%X  %@ → %@", off,
                              p["old"] as? String ?? "", p["new"] as? String ?? "")
            }
        }
        mcuLocateMsg = out
    }
}

// MARK: - 库补丁组（vent / theater / drivemodes / otahide / summon / fsd / noelon）
extension Backend {
    /// --list：组清单（id / title / desc / kind）
    func cgLoadList() async {
        let (_, o) = await pyScript("car_patch.py", ["--list"])
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
              let gs = j["groups"] as? [[String: Any]] else { return }
        cgList = gs
    }

    func cgRefresh() async {
        cgBusy = true
        defer { cgBusy = false }
        if cgList.isEmpty { await cgLoadList() }
        let (_, o) = await pyScript("car_patch.py", ["--status"])
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            cgMsg = "读取补丁组状态失败"; cgStatus = [:]; return
        }
        cgStatus = j
        cgMsg = Backend.cgFriendly(o)
    }

    func cgApply(_ id: String) async {
        cgBusy = true; cgMsg = "正在启用 \(id)（打补丁 + bind-mount + 重启服务）…"
        defer { cgBusy = false }
        let (_, o) = await pyScript("car_patch.py", ["--apply", "--id", id])
        let result = Backend.cgFriendly(o)
        await cgRefresh()
        cgMsg = result
    }

    func cgRevert(_ id: String) async {
        cgBusy = true; cgMsg = "正在回滚 \(id)…"
        defer { cgBusy = false }
        let (_, o) = await pyScript("car_patch.py", ["--revert", "--id", id])
        let result = Backend.cgFriendly(o)
        await cgRefresh()
        cgMsg = result
    }

    /// car_patch.py 的结果文本：msg + steps + checks + missing（与 mcuFriendly 同构）。
    nonisolated static func cgFriendly(_ o: String) -> String {
        return mcuFriendly(o)
    }

    /// 从 cgStatus 取某组状态：off / on / staged / partial / unknown
    func cgState(_ id: String) -> String {
        let gs = (cgStatus["groups"] as? [String: Any]) ?? [:]
        let g = (gs[id] as? [String: Any]) ?? [:]
        return (g["state"] as? String) ?? "unknown"
    }
}

// MARK: - SR 显示增强（libApVizGodot + ap_visualization.zip）
extension Backend {
    func srRefresh() async {
        srBusy = true
        defer { srBusy = false }
        let (_, o) = await pyScript("sr_enhance.py", ["--status"])
        guard let s = o.range(of: "{"),
              let d = String(o[s.lowerBound...]).data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            srMsg = "读取 SR 状态失败"; srStatus = [:]; return
        }
        srStatus = j
        let flags = (j["flags"] as? [String: Any]) ?? [:]
        let juncSupported = flags["junc_supported"] as? Bool ?? true
        let libPatched = flags["lib_patched"] as? Bool ?? false
        if juncSupported, libPatched,
           let raw = j["raw"] as? [String: Any],
           let side = raw["junc_side"] as? Int,
           [0, 2, 3].contains(side) {
            srSide = side
        }
        srMsg = Backend.mcuFriendly(o)
    }

    func srApply() async {
        srBusy = true
        srMsg = "正在车机上原地构建（读 ELF 头 + zip 条目，回传约几十 KB）…通常 20~40 秒"
        defer { srBusy = false }
        let (_, o) = await pyScript("sr_enhance.py", ["--apply", "--side", String(srSide)])
        let result = Backend.mcuFriendly(o)
        await srRefresh()
        srMsg = result
    }

    func srRevert() async {
        srBusy = true; srMsg = "正在回滚 SR 增强…"
        defer { srBusy = false }
        let (_, o) = await pyScript("sr_enhance.py", ["--revert"])
        let result = Backend.mcuFriendly(o)
        await srRefresh()
        srMsg = result
    }
}

// MARK: - 豆包语音控车（assistant_mod.py）
extension Backend {
    func assistantRefresh() async {
        assistantBusy = true; defer { assistantBusy = false }
        let (rc, o) = await pyScript("assistant_mod.py", ["--status"])
        guard rc == 0, let d = o.data(using: .utf8),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            assistantMsg = "读取豆包语音状态失败"; assistantStatus = [:]; return
        }
        assistantStatus = j
        assistantMsg = Backend.mcuFriendly(o)
    }

    func assistantApply() async {
        assistantBusy = true; assistantMsg = "正在启用豆包（grok → grok.bak + speechrec 特征 + 重启 car-assist）…"
        defer { assistantBusy = false }
        let (_, o) = await pyScript("assistant_mod.py", ["--apply"])
        let result = Backend.mcuFriendly(o)
        await assistantRefresh()
        assistantMsg = result
    }

    func assistantRevert() async {
        assistantBusy = true; assistantMsg = "正在还原 grok 开关…"
        defer { assistantBusy = false }
        let (_, o) = await pyScript("assistant_mod.py", ["--revert"])
        let result = Backend.mcuFriendly(o)
        await assistantRefresh()
        assistantMsg = result
    }
}

// MARK: - ⑦ AllPlay
extension Backend {
    func clearAllPlayIdentity() {
        apMfiDir = nil
        apToken = ""
        apMsg = "未选择本地身份文件。检查安装条件时将读取车机已有身份状态。"
    }

    func chooseAllPlayIdentity() {
        let panel = NSOpenPanel()
        panel.title = "选择包含 identity.pk8 和 certificate.p7b 的文件夹"
        panel.prompt = "选择并校验"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let folder = panel.url else { return }
        clearAllPlayIdentity()
        Task { await allPlay("mfi", message: "正在本机校验 MFi 文件…", folder: folder.path) }
    }

    func allPlay(_ action: String, message: String, folder: String? = nil) async {
        guard !apBusy else { return }
        var args = action == "install" ? [action, apToken] : [action]
        if ["mfi", "check", "install"].contains(action), let path = folder ?? apMfiDir {
            args += ["--mfi-dir", path]
        }
        apToken = ""
        apBusy = true
        apMsg = message
        defer { apBusy = false }
        let (code, output) = await pyScript("allplay.py", args)
        guard let result = try? JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any],
              let msg = result["msg"] as? String else {
            apMsg = "无法读取检查结果。请确认应用已完整打包。"
            return
        }
        apMsg = msg
        guard code == 0, result["ok"] as? Bool == true else { return }
        switch action {
        case "mfi": apMfiDir = folder
        case "check": apToken = result["token"] as? String ?? ""
        case "install": apMfiDir = nil
        default: break
        }
    }
}

struct AllPlayView: View {
    @ObservedObject var backend: Backend

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                Text("AllPlay · 无线 CarPlay").font(.largeTitle).bold()
                Text("仅适用于 Intel Atom MCU2。安装前请挂入 P 挡，并在①页确认 SSH 通道已连通。")
                GroupBox {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Button(backend.apMfiDir == nil ? "选择文件夹…" : "重新选择…") {
                                backend.chooseAllPlayIdentity()
                            }
                            if backend.apMfiDir != nil {
                                Label("已选择匹配的证书和私钥", systemImage: "checkmark.circle.fill")
                                    .foregroundStyle(.green)
                                Spacer()
                                Button("清除选择") { backend.clearAllPlayIdentity() }
                            } else {
                                Text("未选择，更新时保留车机已有身份").foregroundStyle(.secondary)
                            }
                        }.disabled(backend.apBusy)
                        Text("选择含有授权 identity.pk8 和 certificate.p7b 的文件夹。仅在确认安装后传至车机。")
                            .font(.callout).foregroundStyle(.secondary)
                    }.padding(8).frame(maxWidth: .infinity, alignment: .leading)
                } label: { Label("MFi 身份文件（可选）", systemImage: "key.fill") }
                GroupBox {
                    VStack(alignment: .leading, spacing: 14) {
                        Text("无需登录 GitHub。下载并校验可在连接车机前完成，也可以直接检查安装条件。")
                            .foregroundStyle(.secondary)
                        HStack(spacing: 10) {
                            Button("刷新最新版本") {
                                Task { await backend.allPlay("latest", message: "正在查询 GitHub Releases…") }
                            }
                            Button("下载并校验") {
                                Task { await backend.allPlay("verify", message: "正在下载并校验最新完整包…") }
                            }
                            Button("检查安装条件") {
                                Task { await backend.allPlay("check", message: "正在校验安装包并检查车机…") }
                            }
                            Button("安装 / 更新") {
                                guard backend.confirmDedicated(title: "确认已安全驻车并安装 AllPlay？",
                                    text: backend.apMsg + "\n\n将备份已有目录并切换程序文件。安装后不会自动启动服务。",
                                    okTitle: "确认安装") else { return }
                                Task { await backend.allPlay("install", message: "正在复核版本、备份并安装…") }
                            }.buttonStyle(.borderedProminent).disabled(backend.apToken.isEmpty)
                            if backend.apBusy { ProgressView().controlSize(.small) }
                        }.disabled(backend.apBusy)
                        Text(backend.apMsg).textSelection(.enabled).lineSpacing(5)
                            .frame(maxWidth: .infinity, minHeight: 86, alignment: .topLeading)
                            .padding(12).background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
                    }.padding(10)
                } label: { Label("AllPlay 最新正式版", systemImage: "shippingbox") }
                Text("安装后如何生效").font(.headline)
                Text("首次安装写入 /tmp/allplay-tesla，重启后失效。已有受支持的自启安装会更新持久副本，下次按原方式启动时生效。安装包不含 MFi 身份文件。")
                Text("上游启动流程可能重启中控和蓝牙、屏蔽 OTA，并向 U 盘写入诊断数据。启动前请阅读项目说明。")
                    .foregroundStyle(.secondary)
                Link("查看 AllPlay 安装与使用说明", destination: URL(string: "https://github.com/birdmichael/allplay-tesla")!)
            }.padding(24).frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

// MARK: - 页签
enum Page: String, CaseIterable, Identifiable {
    case home, config, cmd, files, ai, mcu, allplay, assistant
    var id: String { rawValue }
    var title: String {
        switch self {
        case .home:   return "U 盘 / SSH 通道"
        case .config: return "车机配置开关"
        case .cmd:    return "自定义命令"
        case .files:  return "文件管理"
        case .ai:     return "AI 帮改"
        case .mcu:    return "车机补丁"
        case .allplay: return "AllPlay"
        case .assistant: return "豆包语音控车"
        }
    }
    var num: String {
        switch self {
        case .home: return "①"; case .config: return "②"; case .cmd: return "③"
        case .files: return "④"; case .ai: return "⑤"; case .mcu: return "⑥"
        case .allplay: return "⑦"
        case .assistant: return "⑧"
        }
    }
    var icon: String {
        switch self {
        case .home:   return "externaldrive.connected.to.line.below"
        case .config: return "switch.2"
        case .cmd:    return "terminal"
        case .files:  return "folder"
        case .ai:     return "sparkles"
        case .mcu:    return "video.badge.checkmark"
        case .allplay: return "carplay"
        case .assistant: return "waveform"
        }
    }
}

// 窗口与编辑会话一一对应，切到其他页面后也要保护草稿。
@MainActor
private final class DraftAppDelegate: NSObject, NSApplicationDelegate {
    static let editors = NSHashTable<Backend>.weakObjects()

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        for editor in Self.editors.allObjects where !editor.canCloseWindow() {
            return .terminateCancel
        }
        return .terminateNow
    }
}

private struct DraftWindowGuard: NSViewRepresentable {
    let backend: Backend

    final class Anchor: NSView, NSWindowDelegate {
        weak var editor: Backend?
        private weak var original: NSWindowDelegate?
        private weak var attached: NSWindow?

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            guard attached !== window else { return }
            detach()
            guard let window, let editor else { return }
            attached = window
            original = window.delegate
            window.delegate = self
            DraftAppDelegate.editors.add(editor)
        }

        func detach() {
            if let editor { DraftAppDelegate.editors.remove(editor) }
            if let attached, attached.delegate === self { attached.delegate = original }
            attached = nil
            original = nil
        }

        func windowShouldClose(_ sender: NSWindow) -> Bool {
            guard editor?.canCloseWindow() != false else { return false }
            return original?.windowShouldClose?(sender) ?? true
        }

        // SwiftUI 仍负责其余的窗口生命周期及布局事件。
        override func responds(to selector: Selector!) -> Bool {
            super.responds(to: selector) || original?.responds(to: selector) == true
        }

        override func forwardingTarget(for selector: Selector!) -> Any? {
            if original?.responds(to: selector) == true { return original }
            return super.forwardingTarget(for: selector)
        }
    }

    func makeNSView(context: Context) -> Anchor {
        let anchor = Anchor()
        anchor.editor = backend
        return anchor
    }

    func updateNSView(_ view: Anchor, context: Context) {}
    static func dismantleNSView(_ view: Anchor, coordinator: ()) { view.detach() }
}

struct ContentView: View {
    @StateObject private var backend = Backend()
    @State private var page: Page? = Page(rawValue: ProcessInfo.processInfo.environment["ROOTSSH_PAGE"] ?? "") ?? .home

    var body: some View {
        HStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 2) {
                ForEach(Page.allCases) { p in
                    Button { page = p } label: {
                        HStack(spacing: 8) {
                            Image(systemName: p.icon).frame(width: 20)
                            Text("\(p.num) \(p.title)")
                            Spacer()
                        }
                        .padding(.vertical, 7).padding(.horizontal, 12)
                        .background(page == p ? Color.accentColor.opacity(0.16) : Color.clear)
                        .contentShape(Rectangle())
                    }.buttonStyle(.plain)
                }
                Spacer()
                VStack(alignment: .leading, spacing: 2) {
                    Text("Tesla 一键 Root + SSH 通道").font(.caption).bold()
                    Text("macOS 移植版 · 无卡密").font(.caption2).foregroundStyle(.secondary)
                }.padding(12)
            }
            .padding(.top, 10)
            .frame(width: 216)
            .background(Color(nsColor: .windowBackgroundColor))
            Divider()
            Group {
                switch page ?? .home {
                case .home:   HomeView(backend: backend)
                case .config: ConfigView(backend: backend)
                case .cmd:    CmdView(backend: backend)
                case .files:  FilesView(backend: backend)
                case .ai:     AIView(backend: backend)
                case .mcu:    MCUView(backend: backend)
                case .allplay: AllPlayView(backend: backend)
                    .task {
                        if backend.apMsg.isEmpty {
                            await backend.allPlay("latest", message: "正在查询 GitHub Releases…")
                        }
                    }
                case .assistant: AssistantView(backend: backend)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .frame(minWidth: 1080, minHeight: 700)
        .background(DraftWindowGuard(backend: backend).frame(width: 0, height: 0))
        .onAppear {
            backend.refreshStatus()
            Task { await backend.refreshNics(); await backend.refreshDisks() }
        }
        .task {
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 2_000_000_000) }
                catch { return }
                backend.refreshStatus()
            }
        }
    }
}

// MARK: - ① U 盘 / SSH 通道
struct HomeView: View {
    @ObservedObject var backend: Backend
    @State private var timer: Timer?

    private var curNic: NicInfo? { backend.nics.first { $0.ip == backend.selectedNic } }
    private var curDisk: DiskInfo? { backend.disks.first { $0.device == backend.selectedDisk } }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Tesla 一键 Root + SSH 通道").font(.largeTitle).bold()
                    Text("一键制作 U 盘触发盘、启动 HTTP + 反向 SSH；SSH 连通后自动读取车机配置表并生成可改开关。")
                        .font(.subheadline).foregroundStyle(.secondary)
                }

                GroupBox {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text("网卡").frame(width: 44, alignment: .leading)
                            Picker("", selection: $backend.selectedNic) {
                                if backend.nics.isEmpty { Text("未检测到网卡").tag("") }
                                ForEach(backend.nics) { n in Text(n.label).tag(n.ip) }
                            }.labelsHidden()
                            Button("刷新") { Task { await backend.refreshNics() } }
                        }
                        Text("电脑 IP：\(curNic?.ip ?? "—")    MAC：\(curNic?.mac ?? "—")    （自动尝试全部 IP）")
                            .font(.system(.caption, design: .monospaced)).foregroundStyle(.secondary)
                    }.padding(4)
                } label: { Label("1. 电脑网络（车机必须和电脑在同一个 Wi-Fi）", systemImage: "wifi") }

                GroupBox {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text("U 盘").frame(width: 44, alignment: .leading)
                            Picker("", selection: $backend.selectedDisk) {
                                if backend.disks.isEmpty {
                                    Text("未检测到外接盘").tag("")
                                } else {
                                    Text("（未选择 U 盘）").tag("")
                                    ForEach(backend.disks) { d in Text(d.label).tag(d.device) }
                                }
                            }.labelsHidden().disabled(backend.busy)
                            Button("刷新 U 盘") { Task { await backend.refreshDisks() } }
                                .disabled(backend.busy)
                        }
                        Text("目标 LBA = \(curDisk?.lba.map(String.init) ?? "—")（逻辑块 \(curDisk?.logical_blocks.map(String.init) ?? "—") 个，每块 \(curDisk?.bps.map(String.init) ?? "—") 字节，块内偏移 \(curDisk?.in_sector.map(String.init) ?? "—") 字节；512B 扇区 \(curDisk?.sectors.map(String.init) ?? "—") 个 - 2），只写末尾 512 字节；不保证保留盘上原有文件，仅用专用空盘")
                            .font(.system(.caption, design: .monospaced)).foregroundStyle(.secondary)
                        HStack(spacing: 10) {
                            Button("扇区检查") { Task { await backend.inspectDisk() } }
                                .disabled(backend.busy || backend.selectedDisk.isEmpty)
                            Button("恢复 U 盘原扇区") { Task { await backend.restoreDisk() } }
                                .disabled(backend.busy || backend.selectedDisk.isEmpty)
                        }
                    }.padding(4)
                } label: { Label("2. 200.11 及以下车机 · REMOVE_CMD 盘（只写末尾 N-2 扇区，不保证保留现有文件，仅用专用空盘）", systemImage: "sdcard") }

                GroupBox {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("2026.26.300.12 车机走 LVM 触发链（恶意 PV 元数据 → LBA0 加载器 → LBA 131072 代理），"
                             + "和上面 200.11 的 REMOVE_CMD 末扇区链是两条独立的路：U 盘只能二选一（整盘被识别成 LVM2_member 就不再是 isw_raid_member）。")
                            .font(.caption).foregroundStyle(.secondary)
                        Text("整盘写入 128 MiB 镜像，会清空该 U 盘原有文件（专用盘，≥ 128 MiB）。"
                             + "电脑和车机同一个 Wi-Fi；换 IP 要重做。")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack(spacing: 8) {
                            Text("车机芯片").font(.caption).foregroundStyle(.secondary)
                            Picker("", selection: $backend.lvmChip) {
                                Text("AMD（Ryzen · infoz）").tag("amd")
                                Text("Atom（Intel MCU2 · ice）").tag("atom")
                            }.labelsHidden().frame(width: 190)
                            Text("选错芯片 = pvscan 读完元数据就退出（不执行加载器）")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        HStack(spacing: 8) {
                            Text("代理").font(.caption).foregroundStyle(.secondary)
                            Picker("", selection: $backend.lvmAgent) {
                                Text("SSH 反连（需本机 HTTP 8000 + 2222）").tag("ssh")
                                Text("扇区邮箱（预埋 id; uname -a，免网络）").tag("sector")
                                Text("扇区邮箱 + 预埋触发命令（拉 fixip.sh）").tag("sector_trigger")
                            }.labelsHidden().frame(width: 320)
                            Text("邮箱版插车 10 秒 → 拔回电脑 →「LVM 盘检查」看输出区")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        HStack(spacing: 10) {
                            Button {
                                Task { await backend.createLVMUSB() }
                            } label: { Label("制作 300.12 LVM 触发盘（整盘写）", systemImage: "externaldrive.badge.plus").frame(minWidth: 220) }
                            .buttonStyle(.borderedProminent).controlSize(.large)
                            .disabled(backend.lvmBusy || backend.selectedDisk.isEmpty || backend.busy)
                            Button("LVM 盘检查") { Task { await backend.inspectLVM() } }.controlSize(.large)
                            if backend.lvmBusy { ProgressView().controlSize(.small) }
                        }
                        if !backend.lvmMsg.isEmpty {
                            Text(backend.lvmMsg).font(.callout).foregroundStyle(.secondary)
                                .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }.padding(4)
                } label: { Label("2b. 300.12 车机 · LVM 触发盘（整盘 128 MiB，会清空 U 盘）", systemImage: "internaldrive") }

                GroupBox {
                    VStack(alignment: .leading, spacing: 10) {
                        HStack(spacing: 10) {
                            Button {
                                Task { await backend.createUSB() }
                            } label: { Label("一键制作 U 盘并启动 SSH", systemImage: "bolt.fill").frame(minWidth: 180) }
                            .buttonStyle(.borderedProminent).controlSize(.large)
                            .disabled(backend.busy || backend.selectedDisk.isEmpty)

                            Button("只启动 SSH 通道") { Task { await backend.startServices() } }
                                .controlSize(.large)
                            Button("进入 Root SSH") { backend.openRootSSH() }
                                .controlSize(.large).disabled(!backend.tunnelUp)
                            Button("检查状态") { backend.refreshStatus() }.controlSize(.large)
                        }
                        HStack(spacing: 8) {
                            Button(role: .destructive) { backend.stopServices() } label: { Text("停止后台服务") }
                            Text(statusText).font(.callout)
                        }.padding(.top, 2)
                        if backend.busy { ProgressView().controlSize(.small) }
                        if !backend.usbMsg.isEmpty {
                            Text(backend.usbMsg).font(.callout).foregroundStyle(.secondary)
                                .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                        }
                        Text("日志").font(.caption).foregroundStyle(.secondary)
                        ScrollView {
                            Text(backend.logs).font(.system(.caption, design: .monospaced))
                                .frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled).padding(8)
                        }
                        .frame(height: 210)
                        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
                    }.padding(4)
                } label: { Label("3. 一键操作", systemImage: "gearshape.2") }

                Text("先对固件选路：车机 软件 → 版本号 是 2026.26.200.11 及以下 → 用 2 区 + 3 区「一键制作 U 盘并启动 SSH」（只写末扇区，不清盘）；"
                     + "是 2026.26.300.12 → 用 2b 区（整盘写，会清空 U 盘，插车机等 5~10 秒再拔）。"
                     + "两条链互斥：U 盘整盘被认成 LVM2_member 时 REMOVE_CMD 不会触发，反之亦然。"
                     + "电脑和车机必须在同一个可互通的 Wi-Fi；换 Wi-Fi / 换 IP 后要重新制作一次。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            .padding(22)
        }
        .onAppear {
            backend.refreshLogs()
            timer = Timer.scheduledTimer(withTimeInterval: 1.8, repeats: true) { _ in
                Task { @MainActor in backend.refreshLogs() }
            }
        }
        .onDisappear { timer?.invalidate() }
    }

    private var statusText: String {
        let tText = backend.tunnelUp ? "已连通"
            : (backend.tunnelError.isEmpty ? "未连接" : "未连接（\(backend.tunnelError)）")
        return "HTTP 8000：\(backend.httpUp ? "正常" : "未启动")   |   反向 SSH 2222：\(backend.sshUp ? "正常" : "未启动")   |   车机隧道 2200：\(tText)"
    }
}

// MARK: - ② 车机配置开关
struct ConfigView: View {
    @ObservedObject var backend: Backend
    @State private var search = ""
    @State private var kindFilter = "全部大类"
    @State private var moduleFilter = "全部模块"
    @State private var editableOnly = false
    @State private var liveMonitor = false
    @State private var selectedKey: String?
    @State private var timer: Timer?

    private var items: [CfgItem] { backend.cfg?.items ?? [] }
    private var kinds: [String] { ["全部大类"] + Array(Set(items.map { $0.kind })).sorted() }
    private var modules: [String] { ["全部模块"] + Array(Set(items.map { $0.module })).sorted() }
    private var filtered: [CfgItem] {
        items.filter { it in
            (kindFilter == "全部大类" || it.kind == kindFilter) &&
            (moduleFilter == "全部模块" || it.module == moduleFilter) &&
            (!editableOnly || it.editable) &&
            (search.isEmpty || it.key.localizedCaseInsensitiveContains(search)
             || it.desc.contains(search) || it.module.contains(search))
        }
    }

    var body: some View {
        let rows = filtered
        let rowKeys = rows.map(\.key)
        let selectedItem = rows.first { $0.key == selectedKey }
        let changes = rows.filter(\.changed)
        VStack(alignment: .leading, spacing: 10) {
            Text("车机配置开关").font(.largeTitle).bold()
            Text("SSH 通道连通后自动读取车机全量配置表并生成可改开关。")
                .font(.subheadline).foregroundStyle(.secondary)

            // 工具条
            HStack(spacing: 10) {
                Text("搜索").foregroundStyle(.secondary)
                TextField("键名 / 中文说明 / 模块", text: $search)
                    .textFieldStyle(.roundedBorder).frame(width: 220)
                Picker("", selection: $kindFilter) { ForEach(kinds, id: \.self) { Text($0) } }
                    .labelsHidden().frame(width: 120)
                Picker("", selection: $moduleFilter) { ForEach(modules, id: \.self) { Text($0) } }
                    .labelsHidden().frame(width: 140)
                Toggle("只看可改", isOn: $editableOnly)
                Toggle("实时监听", isOn: $liveMonitor)
                Spacer()
                Button { Task { await backend.loadConfig() } } label: { Label("重新读取", systemImage: "arrow.clockwise") }
            }

            // 状态行
            HStack {
                Text(backend.cfgMsg.isEmpty ? "离线：内置配置表已载入，SSH 通道连通后自动读取车机当前值" : backend.cfgMsg)
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                if let c = backend.cfg {
                    Text("显示 \(filtered.count)/\(c.total)   |   可改 \(rows.filter(\.editable).count)   |   已改 \(changes.count)"
                         + ((c.liveMissing ?? 0) > 0 ? "   |   本构建无 \(c.liveMissing ?? 0)" : ""))
                        .font(.caption).bold()
                }
                if backend.cfgLoading { ProgressView().controlSize(.small) }
            }

            if let warning = backend.cfg?.backupWarning, !warning.isEmpty {
                Text(warning).font(.caption).foregroundStyle(.orange)
            }
            // 行集合变化时重建表格，避免 AppKit 在委托回调中增删行。
            // 同一组键的值刷新不重建表格，保留滚动位置。
            Group {
                if rows.isEmpty {
                    Text(backend.cfgLoading ? "正在读取配置…" : "没有符合当前筛选条件的配置")
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    configTable(rows).id(rowKeys)
                }
            }
            .frame(minHeight: 260)
            .task(id: rowKeys) {
                if !Task.isCancelled, let selectedKey, !rowKeys.contains(selectedKey) {
                    self.selectedKey = nil
                }
            }

            // 选中项操作区
            GroupBox {
                if let it = selectedItem {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(it.key).font(.headline).textSelection(.enabled)
                        Text("[\(it.kind) / \(it.module)] \(it.desc)")
                            .font(.callout).foregroundStyle(.secondary)
                        HStack(spacing: 20) {
                            Text(it.source != "live" ? "内置默认值：\(valText(it.current))"
                                                  : "车机当前值：\(valText(it.current))").font(.callout)
                            Text("初读值：\(it.initial.map(valText) ?? "暂无本车记录")").font(.callout).foregroundStyle(.secondary)
                            if it.changed { Text("已改动").font(.caption).foregroundStyle(.orange) }
                        }
                        if it.isLiveMissing {
                            Text("⚠️ 本构建的 ldvs 里没有此键（如 fsd-cn 缺失键）：当前显示的是 catalog 默认值，已禁止修改。")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        HStack(spacing: 10) {
                            Button { Task { await backend.writeConfig(it, "true") } }
                                label: { Text("✓ 已打开 (true)").frame(minWidth: 110) }
                                .buttonStyle(.borderedProminent).tint(it.current.lowercased() == "true" ? .green : .gray)
                            Button { Task { await backend.writeConfig(it, "false") } }
                                label: { Text("关闭 (false)").frame(minWidth: 110) }
                                .buttonStyle(.borderedProminent).tint(it.current.lowercased() == "false" ? .red : .gray)
                            Spacer()
                        }.disabled(!it.editable || backend.cfgLoading || backend.restoringConfig || backend.writingConfig)
                        HStack(spacing: 10) {
                            Button("还原此项初读值") { Task { await backend.restoreConfig([it]) } }
                                .disabled(!it.changed || backend.restoringConfig || backend.writingConfig || backend.cfgLoading)
                            Button("还原当前列表（\(changes.count) 项）") { Task { await restoreVisible(changes) } }
                                .disabled(changes.isEmpty || backend.restoringConfig || backend.writingConfig || backend.cfgLoading)
                            Button("导出当前表") { exportTable() }
                        }
                        Text("仅可修改和还原已核对本车初读值的布尔开关。其他类型可查看和导出。")
                            .font(.caption).foregroundStyle(.secondary)
                    }.padding(6).frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    Text(rows.isEmpty ? "请调整或清除筛选条件。" : "选中上方任意一项，即可改开关 / 还原 / 导出。")
                        .foregroundStyle(.secondary).padding(10)
                }
            }

            if !backend.cfgMsg.isEmpty {
                Text(backend.cfgMsg).font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(20)
        .onAppear {
            if backend.cfg == nil { Task { await backend.loadConfig() } }
            timer = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { _ in
                Task { @MainActor in
                    if liveMonitor, backend.tunnelUp { await backend.loadConfig() }
                }
            }
        }
        .onDisappear { timer?.invalidate() }
    }

    private func configTable(_ rows: [CfgItem]) -> some View {
        Table(rows, selection: $selectedKey) {
            TableColumn("可改") { it in Text(it.editable ? "是" : "否").foregroundStyle(it.editable ? .primary : .secondary) }.width(44)
            TableColumn("原始键名") { it in Text(it.key).font(.system(.caption, design: .monospaced)) }.width(min: 240, ideal: 300)
            TableColumn("当前值") { it in
                Text(it.source == "live" ? valText(it.current) : "默认值")
                    .foregroundStyle(it.isLiveMissing ? .secondary : valColor(it.current))
                    .help(it.isLiveMissing ? "本构建 ldvs 无此键，当前显示的是 catalog 默认值" : "")
            }.width(80)
            TableColumn("中文说明") { it in Text(it.desc) }
            TableColumn("模块") { it in Text(it.module).foregroundStyle(.secondary) }.width(90)
        }
    }

    private func restoreVisible(_ changes: [CfgItem]) async {
        guard let c = backend.cfg, !c.offline, let id = c.vehicle, !changes.isEmpty else { return }
        func stillVisible() -> Bool {
            let current = filtered.filter(\.changed)
            return backend.cfg?.vehicle == id && current.elementsEqual(changes) {
                $0.key == $1.key && $0.snapshot != nil && $0.snapshot == $1.snapshot
            }
        }
        guard stillVisible(), backend.confirmDedicated(title: "还原当前列表中的 \(changes.count) 项配置？",
            text: "仅还原当前筛选结果中有变化的开关，其他项目保持不变。任一项目核对失败将停止。", okTitle: "确认还原"),
              stillVisible() else { return }
        await backend.restoreConfig(changes)
    }

    private func exportTable() {
        let p = NSSavePanel()
        p.nameFieldStringValue = "车机配置表.csv"
        p.directoryURL = URL(fileURLWithPath: NSHomeDirectory() + "/Desktop")
        if p.runModal() == .OK, let url = p.url {
            Task { await backend.exportConfig(dest: url.path) }
        }
    }

    private func valText(_ v: String) -> String {
        let l = v.lowercased()
        if l == "true" || l == "1" { return "开 (true)" }
        if l == "false" || l == "0" { return "关 (false)" }
        return v
    }
    private func valColor(_ v: String) -> Color {
        let l = v.lowercased()
        if l == "true" || l == "1" { return .green }
        if l == "false" || l == "0" { return .secondary }
        return .primary
    }
}

// onKeyPress 是 macOS 14+ API；低系统（13）上退化为无上下键历史但不影响输入
struct CmdHistoryKeys: ViewModifier {
    @Binding var input: String
    @Binding var hi: Int
    let history: [String]

    @ViewBuilder
    func body(content: Content) -> some View {
        if #available(macOS 14.0, *) {
            content
                .onKeyPress(.upArrow) {
                    if hi < history.count { hi += 1; input = history[hi - 1] }
                    return .handled
                }
                .onKeyPress(.downArrow) {
                    if hi > 1 { hi -= 1; input = history[hi - 1] } else { hi = 0; input = "" }
                    return .handled
                }
        } else {
            content
        }
    }
}

// MARK: - ③ 自定义命令
struct CmdView: View {
    @ObservedObject var backend: Backend
    @State private var input = ""
    @State private var hi = 0

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("自定义命令").font(.largeTitle).bold()
            Text("输入任意单行 Linux 命令，按 Enter 或点「发送 (Enter)」，通过 SSH 在车机上执行，输出/报错实时显示。")
                .font(.subheadline).foregroundStyle(.secondary)
            HStack(spacing: 8) {
                Text("快捷填入：").foregroundStyle(.secondary)
                Button("系统信息") { input = "cat /proc/version" }
                Button("磁盘空间") { input = "df" }
                Button("内存信息") { input = "cat /proc/meminfo" }
                Button("配置表") { input = "/usr/local/bin/ldvs | head -n 30" }
                Spacer()
                Button("停止") { backend.cmdOutput += "\n[已请求停止]" }.disabled(!backend.tunnelUp)
            }
            HStack(spacing: 8) {
                TextField("输入车机命令，如：cat /proc/version", text: $input)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { send() }
                    .modifier(CmdHistoryKeys(input: $input, hi: $hi, history: backend.cmdHistory))
                Button { send() } label: { Label("发送 (Enter)", systemImage: "paperplane.fill") }
                    .buttonStyle(.borderedProminent)
                    .disabled(input.isEmpty || !backend.tunnelUp)
            }
            ScrollView {
                Text(backend.cmdOutput).font(.system(.caption, design: .monospaced))
                    .frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled).padding(8)
            }
            .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
        }
        .padding(20)
    }

    private func send() {
        let c = input; input = ""; hi = 0
        Task { await backend.runRemote(c) }
    }
}

// MARK: - ④ 文件管理
struct FilesView: View {
    @ObservedObject var backend: Backend
    @State private var pathField = "/home/tesla"
    @State private var selID: Data?

    private var selectedFile: FileEntry? { backend.files.first { $0.id == selID } }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("文件管理").font(.largeTitle).bold()
            Text("浏览 / 编辑 / 导出 / 上传车机文件（需隧道连通）。保存前自动生成 .bak 备份。")
                .font(.subheadline).foregroundStyle(.secondary)
            HStack(spacing: 8) {
                Button("↑ 上一级") { up() }
                Button("刷新") { browse(backend.filePath) }
                TextField("路径，如 /home/tesla", text: $pathField)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { browse(pathField) }
                Button("前往") { browse(pathField) }
            }
            HStack(spacing: 8) {
                Text("常用：").foregroundStyle(.secondary)
                ForEach(["/", "/home/tesla", "/etc", "/usr/local/bin", "/tmp"], id: \.self) { p in
                    Button(p) { browse(p) }.controlSize(.small)
                }
                Spacer()
                Button("导出选中") {
                    if let f = selectedFile, !f.isDir { Task { await backend.exportFile(f.path) } }
                }.disabled((selectedFile?.isDir ?? true))
                Button("上传文件…") { upload() }.disabled(!backend.directoryReady || backend.readingFiles || backend.savingFile)
            }
            Text(backend.fileMsg).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
            HSplitView {
                List(backend.files, selection: $selID) { f in
                    Label(f.isDir ? f.name : f.name, systemImage: f.isDir ? "folder" : "doc.text")
                        .onTapGesture(count: 2) { open(f) }
                        .tag(f.id)
                }
                .frame(minWidth: 260, idealWidth: 300)
                VStack(spacing: 0) {
                    HStack {
                        Text(backend.openedPath ?? "（双击左侧文件打开 / 文件夹进入）").font(.caption).foregroundStyle(.secondary)
                        Spacer()
                        Button("保存") {
                            if let f = selectedFile, !f.isDir { Task { await backend.saveFile(f.path) } }
                        }.disabled(backend.readingFiles || backend.savingFile || backend.openedPath == nil || selectedFile?.id != backend.openedFileID)
                            .controlSize(.small)
                    }.padding(6)
                    Divider()
                    TextEditor(text: $backend.fileText)
                        .disabled(backend.readingFiles || backend.openedPath == nil || backend.openedFileID != selectedFile?.id || backend.savingFile)
                        .font(.system(.body, design: .monospaced))
                }
                .frame(minWidth: 420)
            }
        }
        .padding(20)
        .onAppear {
            pathField = backend.filePath
            selID = backend.openedFileID
            if backend.files.isEmpty && !backend.readingFiles { browse(backend.filePath) }
        }
    }

    private func browse(_ path: String) {
        Task {
            await backend.listFiles(path)
            guard !backend.readingFiles else { return }
            pathField = backend.filePath
            selID = backend.openedFileID
        }
    }

    private func up() {
        let par = (backend.filePath as NSString).deletingLastPathComponent
        let np = par.isEmpty ? "/" : par
        browse(np)
    }
    private func open(_ f: FileEntry) {
        if f.isDir { browse(f.path) }
        else {
            Task {
                await backend.readFile(f.path)
                if !backend.readingFiles { selID = backend.openedFileID }
            }
        }
    }
    private func upload() {
        let p = NSOpenPanel(); p.allowsMultipleSelection = false
        if p.runModal() == .OK, let u = p.url {
            let destination = backend.filePath
            Task { await backend.uploadFile(localPath: u.path, remoteDir: destination) }
        }
    }
}

// MARK: - ⑤ AI 帮改
struct AIView: View {
    @ObservedObject var backend: Backend
    @AppStorage("ai_base") private var base = "https://你的中转/v1"
    @AppStorage("ai_key") private var key = ""
    @AppStorage("ai_model") private var model = ""
    @State private var req = ""
    @State private var candidates: [CfgItem] = []
    @State private var picked = Set<String>()
    @State private var msg = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Text("AI 帮改").font(.largeTitle).bold()
                Text("候选按关键词在本地筛选。勾选项将统一设为 true，请逐项核对。")
                    .font(.subheadline).foregroundStyle(.secondary)

                GroupBox {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack { Text("中转地址").frame(width: 66, alignment: .leading)
                            TextField("https://你的中转/v1", text: $base).textFieldStyle(.roundedBorder) }
                        HStack { Text("API Key").frame(width: 66, alignment: .leading)
                            SecureField("sk-...", text: $key).textFieldStyle(.roundedBorder) }
                        HStack { Text("模型").frame(width: 66, alignment: .leading)
                            TextField("自动 / 不填", text: $model).textFieldStyle(.roundedBorder) }
                        HStack(spacing: 8) {
                            Button("自动检测模型和推理等级") { test() }
                            Button("测试连接") { test() }
                            Button("填入示例") {
                                base = "https://你的中转/v1"; key = "sk-填你自己的"; model = ""
                                msg = "示例仅用于看界面，请换成真实配置"
                            }
                            Spacer()
                        }
                    }.padding(6)
                } label: { Label("API 配置（只保存在本机，不打包进 EXE，不上传）", systemImage: "key") }

                HStack(spacing: 8) {
                    Text("需求").frame(width: 44, alignment: .leading)
                    TextField("例如：打开摄像头实时查看 / 把语言改成英文", text: $req)
                        .textFieldStyle(.roundedBorder).onSubmit { match() }
                    Button("匹配候选") { match() }.buttonStyle(.borderedProminent)
                }
                HStack(spacing: 8) {
                    Text("快捷：").foregroundStyle(.secondary)
                    Button("摄像头实时查看") { req = "摄像头实时查看"; match() }
                    Button("改成英文") { req = "把语言改成英文"; match() }
                    Button("语音助手") { req = "语音助手"; match() }
                }
                if !msg.isEmpty { Text(msg).font(.caption).foregroundStyle(.secondary) }

                if !candidates.isEmpty {
                    Text("匹配到 \(candidates.count) 个候选（勾选后点确认写入）").font(.callout).bold()
                    ScrollView {
                        VStack(alignment: .leading, spacing: 6) {
                            ForEach(candidates) { it in
                                HStack {
                                    Toggle("", isOn: Binding(
                                        get: { picked.contains(it.key) },
                                        set: { on in if on { picked.insert(it.key) } else { picked.remove(it.key) } }))
                                        .labelsHidden()
                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(it.key).font(.system(.caption, design: .monospaced))
                                        Text(it.desc).font(.caption).foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    Text(it.isLiveMissing ? "本构建无此键（默认值）" : it.current)
                                        .font(.caption).foregroundStyle(.secondary)
                                }.padding(4)
                            }
                        }
                    }.frame(maxHeight: 220)
                    Button("确认设为 true（\(picked.count) 项）") {
                        let ks = candidates.filter { picked.contains($0.key) }
                        Task {
                            var confirmed = 0
                            for k in ks {
                                guard await backend.writeConfig(k, "true") else { break }
                                confirmed += 1
                            }
                            msg = "回读确认 \(confirmed)/\(ks.count) 项"
                        }
                    }.buttonStyle(.borderedProminent).disabled(picked.isEmpty || !backend.tunnelUp)
                }
            }.padding(20)
        }
        .onAppear { if backend.cfg == nil { Task { await backend.loadConfig() } } }
    }

    private func match() {
        let q = req.trimmingCharacters(in: .whitespaces)
        picked.removeAll()
        candidates.removeAll()
        if q.isEmpty { return }
        let words = q.lowercased().split(whereSeparator: { " ，,;；/、".contains($0) }).map(String.init)
        let items = backend.cfg?.items ?? []
        candidates = items.filter { it in
            guard it.editable else { return false }
            let hay = (it.key + " " + it.desc + " " + it.module).lowercased()
            if words.contains(where: { w in !w.isEmpty && hay.contains(w) }) { return true }
            if q.contains("摄像头") && it.key.lowercased().contains("camera") { return true }
            if q.contains("语音") && it.desc.contains("语音") { return true }
            if q.contains("召唤") && it.desc.contains("召唤") { return true }
            return false
        }
        msg = "匹配到 \(candidates.count) 个候选"
    }

    private func test() {
        let u = base.hasSuffix("/") ? base + "models" : base + "/models"
        guard let url = URL(string: u) else { msg = "中转地址无效"; return }
        var r = URLRequest(url: url)
        r.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        Task {
            do {
                let (data, resp) = try await URLSession.shared.data(for: r)
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                await MainActor.run { msg = code == 200 ? "连接成功（返回 \(data.count) 字节）" : "HTTP \(code)" }
            } catch {
                await MainActor.run { msg = "连接失败：\(error.localizedDescription)" }
            }
        }
    }
}

// MARK: - ⑥ 车机补丁（哨兵回放 / 库补丁组 / SR 显示增强）
struct MCUView: View {
    @ObservedObject var backend: Backend

    private var flags: [String: Any] { (backend.mcuStatus["flags"] as? [String: Any]) ?? [:] }
    private var raw: [String: String] {
        (backend.mcuStatus["raw"] as? [String: Any])?.compactMapValues { $0 as? String } ?? [:]
    }
    private var cgGroups: [String: Any] {
        (backend.cgStatus["groups"] as? [String: Any]) ?? [:]
    }
    private var srFlags: [String: Any] {
        (backend.srStatus["flags"] as? [String: Any]) ?? [:]
    }
    private var srRaw: [String: Any] {
        (backend.srStatus["raw"] as? [String: Any]) ?? [:]
    }
    private var srJuncLabel: String {
        guard srFlags["junc_supported"] as? Bool ?? true else {
            return "路口鸟瞰（本构建跳过）"
        }
        let on = srFlags["junc"] as? Bool ?? false
        let side = srRaw["junc_side"] as? Int ?? 0
        return (on && (side == 2 || side == 3)) ? "路口鸟瞰（≥ \(side)）" : "路口鸟瞰"
    }

    private func chip(_ on: Bool, _ title: String) -> some View {
        Text((on ? "● " : "○ ") + title)
            .font(.caption).padding(.horizontal, 8).padding(.vertical, 4)
            .background((on ? Color.green : Color.secondary).opacity(0.14),
                        in: Capsule())
            .foregroundStyle(on ? Color.green : Color.secondary)
    }

    /// 组状态 → 中文标签
    private func stateText(_ s: String) -> String {
        switch s {
        case "on": return "已启用"
        case "off": return "未启用"
        case "staged": return "已打补丁未挂载"
        case "partial": return "部分"
        default: return "未知"
        }
    }

    private func stateColor(_ s: String) -> Color {
        switch s {
        case "on": return .green
        case "staged": return .orange
        case "partial": return .orange
        default: return .secondary
        }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("车机补丁").font(.largeTitle).bold()
                Text("都是「改车机自带的二进制 / 库 → bind-mount 覆盖 → 重启服务」，"
                     + "不改 /usr 原件，车机重启后失效需重跑。前置：① 页已完成 U 盘 Root，"
                     + "SSH 隧道（:2200）连通。")
                    .font(.subheadline).foregroundStyle(.secondary)

                // ───────────────────────── A. 哨兵回放
                GroupBox {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("原理：QtCarServer 与 libQtCarGUI 里各有一份 hasMobileDashcamViewer / "
                             + "mobileDashcamViewerEnabled，硬编码「CN → false」；patch 七处字节并绕过 xpin。"
                             + "GUI 那份不动的话，DashCamManager::remoteFeaturesChanged() 会 clearSentinel "
                             + "把标志文件删掉（标志文件过一会儿变灰 → App 看不了远程视频）。"
                             + "实时哨兵另去 hermes-livestream 的 is-factory-gated 门控，"
                             + "并把 hasWebcamFeature 置真、GUI_mobileCameraAccessEnabled 置 true。"
                             + "「不闪灯」：WebcamCommandHandler::headlightTimerTick 入口 3 字节换成 "
                             + "xor eax,eax; ret（按符号名定位，跟本区共用 QtCarServer 副本）——"
                             + "只关开摄像头那一下的闪灯，接近灯 / 回家照明 / 远光 / 转向灯原厂不动。"
                             + "（参考 981773252/tesla-cn-live-camera-mod）")
                            .font(.caption).foregroundStyle(.secondary)

                        HStack(spacing: 8) {
                            chip(flags["xpin_off"] as? Bool ?? false, "xpin 已关")
                            chip(flags["patched_bin"] as? Bool ?? false, "补丁文件在")
                            chip(flags["bind_mounted"] as? Bool ?? false, "已 bind-mount")
                            chip(flags["flag_file"] as? Bool ?? false, "标志文件")
                            chip(flags["gui_guarded"] as? Bool ?? false, "GUI 守卫")
                            chip(flags["live_ready"] as? Bool ?? false, "实时哨兵")
                            chip(flags["webcam_full_ready"] as? Bool ?? false, "能力全放开")
                            chip(flags["noflash_ready"] as? Bool ?? false, "不闪灯")
                            Spacer()
                            Button { Task { await backend.mcuRefresh() } } label: {
                                Label("读取现状", systemImage: "arrow.clockwise")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)
                        }

                        HStack(spacing: 10) {
                            Button { Task { await backend.mcuApply() } } label: {
                                Label("一键启用", systemImage: "play.circle.fill")
                            }.buttonStyle(.borderedProminent)
                             .disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuRevert() } } label: {
                                Label("回滚", systemImage: "arrow.uturn.backward")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuLocate() } } label: {
                                Label("定位偏移（换固件后用）", systemImage: "scope")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuLive() } } label: {
                                Label("实时哨兵", systemImage: "livephoto.video")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuLiveRevert() } } label: {
                                Label("回滚实时", systemImage: "livephoto.slash")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuWebcamFull() } } label: {
                                Label("能力全放开", systemImage: "video.badge.checkmark")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuWebcamFullRevert() } } label: {
                                Label("回滚全放开", systemImage: "video.badge.ellipsis")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            if backend.mcuBusy { ProgressView().controlSize(.small) }
                            Spacer()
                        }

                        HStack(spacing: 10) {
                            Button { Task { await backend.mcuNoflash() } } label: {
                                Label("不闪灯", systemImage: "light.beacon.max")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Button { Task { await backend.mcuNoflashRevert() } } label: {
                                Label("回滚不闪灯", systemImage: "light.beacon.max.fill")
                            }.disabled(backend.mcuBusy || !backend.tunnelUp)

                            Text("headlightTimerTick 入口 3 字节换 31 c0 c3（xor eax,eax; ret，按符号名定位）——"
                                 + "只关开摄像头那一下的闪灯；接近灯 / 回家照明 / 远光 / 转向灯原厂不动。")
                                .font(.caption2).foregroundStyle(.secondary)
                            Spacer()
                        }

                        if !backend.mcuLocateMsg.isEmpty {
                            Text(backend.mcuLocateMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled).padding(8)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(Color(nsColor: .textBackgroundColor),
                                            in: RoundedRectangle(cornerRadius: 6))
                        }

                        ScrollView {
                            Text(backend.mcuMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                        }
                        .frame(height: 110)
                        .background(Color(nsColor: .textBackgroundColor),
                                    in: RoundedRectangle(cornerRadius: 8))

                        if !raw.isEmpty {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("原始状态").font(.caption).bold()
                                ScrollView {
                                    VStack(alignment: .leading, spacing: 2) {
                                        ForEach(raw.keys.sorted(), id: \.self) { k in
                                            Text("\(k) = \(raw[k] ?? "")")
                                                .font(.system(.caption2, design: .monospaced))
                                                .textSelection(.enabled)
                                        }
                                    }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                                }
                                .frame(height: 90)
                                .background(Color(nsColor: .textBackgroundColor),
                                            in: RoundedRectangle(cornerRadius: 8))
                            }
                        }
                    }.padding(6)
                } label: { Label("A. 行车记录仪远程回放（QtCarServer）", systemImage: "video") }

                // ───────────────────────── B. 库补丁组
                GroupBox {
                    VStack(alignment: .leading, spacing: 10) {
                        Text("十组共用 /home/tesla/car-menu/libGUI.patch 等副本（偏移互不重叠，各自启用 / 回滚互不影响）；"
                             + "每次下发都是绝对目标字节并先核对原版字节，不符即中止；"
                             + "fsd-cn 下无法 100% 确认的条目会安全跳过并在结果中明确列出。")
                            .font(.caption).foregroundStyle(.secondary)

                        HStack {
                            Button { Task { await backend.cgRefresh() } } label: {
                                Label("读取现状", systemImage: "arrow.clockwise")
                            }.disabled(backend.cgBusy || !backend.tunnelUp)
                            if backend.cgBusy { ProgressView().controlSize(.small) }
                            Spacer()
                        }

                        if backend.cgList.isEmpty {
                            Text("（组清单还没读到，点「读取现状」）")
                                .font(.caption).foregroundStyle(.secondary)
                        } else {
                            ForEach(backend.cgList.indices, id: \.self) { i in
                                let g = backend.cgList[i]
                                let id = (g["id"] as? String) ?? ""
                                let st = backend.cgState(id)
                                HStack(alignment: .top, spacing: 8) {
                                    Circle().fill(stateColor(st)).frame(width: 8, height: 8)
                                        .padding(.top, 5)
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text((g["title"] as? String) ?? id)
                                            .font(.callout).bold()
                                        Text((g["desc"] as? String) ?? "")
                                            .font(.caption2).foregroundStyle(.secondary)
                                            .fixedSize(horizontal: false, vertical: true)
                                    }
                                    Spacer()
                                    Text(stateText(st)).font(.caption)
                                        .foregroundStyle(stateColor(st))
                                    Button("启用") {
                                        backend.cgPicked = id
                                        Task { await backend.cgApply(id) }
                                    }.disabled(backend.cgBusy || !backend.tunnelUp || st == "on")
                                    Button("回滚") {
                                        backend.cgPicked = id
                                        Task { await backend.cgRevert(id) }
                                    }.disabled(backend.cgBusy || !backend.tunnelUp || st == "off")
                                }
                                .padding(.vertical, 4)
                                Divider()
                            }
                        }

                        ScrollView {
                            Text(backend.cgMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                        }
                        .frame(height: 130)
                        .background(Color(nsColor: .textBackgroundColor),
                                    in: RoundedRectangle(cornerRadius: 8))
                    }.padding(6)
                } label: { Label("B. 库补丁组（GUI / VAPI / Utils + 服务桩）",
                                 systemImage: "wrench.and.screwdriver") }

                // ───────────────────────── C. SR 显示增强
                GroupBox {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("原理：libApVizGodot 打 18 处 dd 补丁 + 10 处 hook + 注入 lane_smooth 代码页"
                             + "（车道灰底稳定、标线平滑淡入淡出），资源包 ap_visualization.zip "
                             + "改 shader 与三套配色（Type 4 横线修正）。上游只发脚本不发产物，"
                             + "所以在车机上原地构建（只回传几十 KB，不搬 155 MB 资源包）。"
                             + "构建全程 apviz 照常跑，仅最后换挂载那几秒是停的。"
                             + "路口鸟瞰：左右车道数之和 ≥ 门限且停止线距离 0~25 m 时切 SR 鸟瞰视角（pose 0x13）；"
                             + "原构建打 3 块代码（0x141b10 决策块 + 两处跳板），"
                             + "fsd-cn 构建使用纯 SSE2 尾桩（0x2624a0，245 B + 两处跳板，6 帧进/15 帧出滞后防抖，保留 UICarModel 校验，覆盖 Model 3 / Y / Cybertruck）；"
                             + "其余不支持该能力的构建（junc_supported=false）会自动跳过。")
                            .font(.caption).foregroundStyle(.secondary)

                        HStack(spacing: 8) {
                            chip(srFlags["md_lib"] as? Bool ?? false, "lib 已挂载")
                            chip(srFlags["md_zip"] as? Bool ?? false, "zip 已挂载")
                            chip(srFlags["svc"] as? Bool ?? false, "apviz 运行中")
                            chip(srFlags["xpin_off"] as? Bool ?? false, "xpin 已关")
                            chip(srFlags["junc"] as? Bool ?? false, srJuncLabel)
                            Spacer()
                            Button { Task { await backend.srRefresh() } } label: {
                                Label("读取现状", systemImage: "arrow.clockwise")
                            }.disabled(backend.srBusy || !backend.tunnelUp)
                        }

                        if !(srFlags["junc_supported"] as? Bool ?? true) {
                            Text("当前构建不支持路口鸟瞰：启用 SR 增强时会自动安全跳过该部分，"
                                 + "只应用 18 处补丁 / hook / 代码页与资源包；路口鸟瞰门限选择不会生效。")
                                .font(.caption).foregroundStyle(.orange)
                        }

                        Picker("路口鸟瞰门限（左右车道数之和）", selection: $backend.srSide) {
                            Text("关闭").tag(0)
                            Text("≥ 2 条").tag(2)
                            Text("≥ 3 条").tag(3)
                        }
                        .pickerStyle(.segmented).frame(maxWidth: 420)
                        .disabled(backend.srBusy || !(srFlags["junc_supported"] as? Bool ?? true))
                        .help("左右车道数之和达到该值、且停止线距离在 0~25 m 时，自动切 SR 鸟瞰视角")

                        HStack(spacing: 10) {
                            Button { Task { await backend.srApply() } } label: {
                                Label("一键启用 SR 增强", systemImage: "play.circle.fill")
                            }.buttonStyle(.borderedProminent)
                             .disabled(backend.srBusy || !backend.tunnelUp)

                            Button { Task { await backend.srRevert() } } label: {
                                Label("回滚到原版", systemImage: "arrow.uturn.backward")
                            }.disabled(backend.srBusy || !backend.tunnelUp)

                            if backend.srBusy { ProgressView().controlSize(.small) }
                            Spacer()
                        }

                        ScrollView {
                            Text(backend.srMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                        }
                        .frame(height: 110)
                        .background(Color(nsColor: .textBackgroundColor),
                                    in: RoundedRectangle(cornerRadius: 8))
                    }.padding(6)
                } label: { Label("C. SR 显示增强（libApVizGodot + ap_visualization）",
                                 systemImage: "road.lanes") }

                // ───────────────────────── D. EAP 无模块
                let eflags = (backend.eapStatus["flags"] as? [String: Any]) ?? [:]
                GroupBox {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("原理：不碰证书/.so，只把 VAPI_autopilot 写 Enhanced 并保持一组 EAP FEATURE_* 开关；"
                             + "常驻 keepalive 每 5 秒核对写回，开机自启挂在 /home/tesla/fixip.sh 末尾。"
                             + "刻意不碰 FSD 专属开关（实测会 DAS_autopilotState=Unavailable）。")
                            .font(.caption).foregroundStyle(.secondary)

                        HStack(spacing: 8) {
                            chip(eflags["eap_running"] as? Bool ?? false, "keepalive 运行中")
                            chip(eflags["eap_enhanced"] as? Bool ?? false, "VAPI Enhanced")
                            chip(eflags["eap_hook"] as? Bool ?? false, "开机自启")
                            chip(eflags["eap_summon"] as? Bool ?? false, "召唤就绪")
                            chip(eflags["eap_autopark"] as? Bool ?? false, "自动泊车")
                            Spacer()
                            Button { Task { await backend.eapRefresh() } } label: {
                                Label("读取现状", systemImage: "arrow.clockwise")
                            }.disabled(backend.eapBusy || !backend.tunnelUp)
                        }
                        if (eflags["eap_vapi_gaveup"] as? Bool ?? false) {
                            HStack {
                                Text("⚠ VAPI 被反复抹回，keepalive 已退避停写（防重启循环）")
                                    .font(.caption).padding(.horizontal, 8).padding(.vertical, 4)
                                    .background(Color.orange.opacity(0.16), in: Capsule())
                                    .foregroundStyle(Color.orange)
                                    .fixedSize(horizontal: false, vertical: true)
                                Spacer()
                            }
                        }

                        HStack(spacing: 10) {
                            Button { Task { await backend.eapApply() } } label: {
                                Label("启用 EAP", systemImage: "play.circle.fill")
                            }.buttonStyle(.borderedProminent)
                             .disabled(backend.eapBusy || !backend.tunnelUp)
                            Button { Task { await backend.eapRevert() } } label: {
                                Label("停用并还原", systemImage: "arrow.uturn.backward")
                            }.disabled(backend.eapBusy || !backend.tunnelUp)
                            if backend.eapBusy { ProgressView().controlSize(.small) }
                            Spacer()
                        }

                        ScrollView {
                            Text(backend.eapMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                        }
                        .frame(height: 100)
                        .background(Color(nsColor: .textBackgroundColor),
                                    in: RoundedRectangle(cornerRadius: 8))
                    }.padding(6)
                } label: { Label("D. EAP 无模块（sdv 开关法）", systemImage: "steeringwheel") }

                // ───────────────────────── E. 车机重启后一键恢复
                GroupBox {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("车机重启后 bind-mount / xpin / 标志文件全丢，但 /home 保留：每次启用都会记进 "
                             + "/home/tesla/.trs_state.json，重启后点这里照单重放（哨兵回放 / 能力全放开 / 库补丁组 / SR / EAP）。"
                             + "所有 QtCar 补丁写完后统一重启受影响服务一次，不再每个补丁组重启；"
                             + "自定义组件按车机上是否安装自动检测并恢复：Tailscale、车辆模型/全屏 UI、AllPlay。")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack(spacing: 10) {
                            Button { Task { await backend.restoreShow() } } label: {
                                Label("查看记录", systemImage: "list.bullet")
                            }.disabled(backend.restoreBusy || !backend.tunnelUp)
                            Button { Task { await backend.restoreRun() } } label: {
                                Label("一键恢复已装补丁", systemImage: "arrow.clockwise.circle.fill")
                            }.buttonStyle(.borderedProminent)
                             .disabled(backend.restoreBusy || !backend.tunnelUp)
                            if backend.restoreBusy { ProgressView().controlSize(.small) }
                            Spacer()
                        }
                        ScrollView {
                            Text(backend.restoreMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                        }
                        .frame(height: 110)
                        .background(Color(nsColor: .textBackgroundColor),
                                    in: RoundedRectangle(cornerRadius: 8))
                    }.padding(6)
                } label: { Label("E. 车机重启后一键恢复", systemImage: "clock.arrow.circlepath") }

                Text("注意：xpin、bind-mount、标志文件在车机重启后失效，重启后需重跑（补丁副本保留在 /home/tesla/car-menu，"
                     + "固件升级后会自动校验并清理陈旧副本）；"
                     + "固件升级会覆盖 QtCarServer / libQtCarGUI / libApVizGodot，补丁偏移可能变化，"
                     + "先看上面的状态是否「未知」。哨兵回放的实时画面（Live Camera）另有 App 端地区判断，本页不覆盖。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            .padding(20)
        }
        .onAppear {
            if backend.mcuStatus.isEmpty { Task { await backend.mcuRefresh() } }
            if backend.cgList.isEmpty { Task { await backend.cgRefresh() } }
            if backend.srStatus.isEmpty { Task { await backend.srRefresh() } }
            if backend.eapStatus.isEmpty { Task { await backend.eapRefresh() } }
            // ROOTSSH_SCROLL=bottom：截图调试用，滚到底（都是 C 区）
            if ProcessInfo.processInfo.environment["ROOTSSH_SCROLL"] == "bottom" {
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
                    for w in NSApp.windows {
                        for sv in Self._scrollViews(w.contentView) {
                            let maxY = sv.documentView?.frame.height ?? 0
                            sv.contentView.scroll(to: NSPoint(x: 0, y: max(0, maxY - sv.bounds.height)))
                            sv.reflectScrolledClipView(sv.contentView)
                        }
                    }
                }
            }
        }
    }

    /// SwiftUI 的 ScrollView 在 AppKit 里就是 NSScrollView，递归找出来。
    private static func _scrollViews(_ v: NSView?) -> [NSScrollView] {
        guard let v = v else { return [] }
        var out: [NSScrollView] = []
        if let sv = v as? NSScrollView { out.append(sv) }
        for c in v.subviews { out += _scrollViews(c) }
        return out
    }
}

// MARK: - ⑧ 豆包语音控车（启用 / 禁用 + 状态回读）
struct AssistantView: View {
    @ObservedObject var backend: Backend

    private var flags: [String: Any] { (backend.assistantStatus["flags"] as? [String: Any]) ?? [:] }
    private var raw: [String: String] {
        (backend.assistantStatus["raw"] as? [String: Any])?.compactMapValues { $0 as? String } ?? [:]
    }

    private func chip(_ on: Bool, _ title: String) -> some View {
        Text((on ? "● " : "○ ") + title)
            .font(.caption).padding(.horizontal, 8).padding(.vertical, 4)
            .background((on ? Color.green : Color.secondary).opacity(0.14), in: Capsule())
            .foregroundStyle(on ? Color.green : Color.secondary)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Text("豆包语音控车").font(.largeTitle).bold()
                Text("启用 = /var/etc/features/grok 改名留备份（car-assist 启动参数变 --ass=doubao，"
                     + "DV GUI_assistant=doubao）+ 开 speechrec 特征拉起语音识别 + 补 sentry runlevel 的语音服务软链"
                     + " + 在 /home/thirdparty/doubao-bridge 装控车桥（听 ASR 文本自己调车控 D-Bus，"
                     + "因为 CN 云端从不下发车控指令）+ 写 fixip.sh 开机自启。"
                     + "禁用 = 把 grok 备份改回原名、删 speechrec 特征、停桥卸载、重启 car-assist。")
                    .font(.subheadline).foregroundStyle(.secondary)

                GroupBox {
                    VStack(alignment: .leading, spacing: 12) {
                        HStack(spacing: 8) {
                            chip(flags["assistant_doubao"] as? Bool ?? false, "豆包已启用")
                            chip(flags["speechrec"] as? Bool ?? false, "speechrec 特征")
                            chip(flags["car_assist_running"] as? Bool ?? false, "car-assist")
                            chip(flags["speechrec_running"] as? Bool ?? false, "语音识别")
                            chip(flags["wake_word_running"] as? Bool ?? false, "唤醒词")
                            chip(flags["tts_running"] as? Bool ?? false, "TTS")
                            chip(flags["sentry_links"] as? Bool ?? false, "sentry 链接")
                            chip(flags["bridge_running"] as? Bool ?? false, "控车桥")
                            Spacer()
                            Button { Task { await backend.assistantRefresh() } } label: {
                                Label("读取现状", systemImage: "arrow.clockwise")
                            }.disabled(backend.assistantBusy || !backend.tunnelUp)
                        }

                        HStack(spacing: 10) {
                            Button { Task { await backend.assistantApply() } } label: {
                                Label("启用豆包控车", systemImage: "play.circle.fill")
                            }.buttonStyle(.borderedProminent)
                             .disabled(backend.assistantBusy || !backend.tunnelUp)
                            Button { Task { await backend.assistantRevert() } } label: {
                                Label("禁用并还原 grok", systemImage: "arrow.uturn.backward")
                            }.disabled(backend.assistantBusy || !backend.tunnelUp)
                            if backend.assistantBusy { ProgressView().controlSize(.small) }
                            Spacer()
                        }

                        Text("当前：GUI_assistant=\(raw["GUI_assistant"] ?? "—")  "
                             + "GUI_carAssistState=\(raw["GUI_carAssistState"] ?? "—")  "
                             + "GUI_carAssistErrorCode=\(raw["GUI_carAssistErrorCode"] ?? "—")")
                            .font(.system(.caption2, design: .monospaced)).foregroundStyle(.secondary)
                        Text("控车桥日志（/home/thirdparty/doubao-bridge/bridge.log 末行）：\(raw["blast"] ?? "—")")
                            .font(.system(.caption2, design: .monospaced)).foregroundStyle(.secondary)
                        Text("控车怎么走：长按方向盘语音键 ≥650ms（STW_rightTop）→ VoiceButtonPressed + "
                             + "GrokModeEngaged(\"doubao\") 建 chat 会话；桥监听 updateUserRequest 的识别文本，"
                             + "命中「打开空调 / 温度调到二十六度 / 解锁 / 下一首 / 导航去…」等就调 "
                             + "CarAssistHVAC / CarAssistControls / CarAssistMedia / CarAssistNavigationV2，"
                             + "再用 TextToSpeech.sayVoiceCommandAck 播报。CN 云端只回语音不下发车控，"
                             + "GUI_carAssistState 停在 Error/ClientDisconnected 是已知的。")
                            .font(.caption2).foregroundStyle(.secondary)

                        ScrollView {
                            Text(backend.assistantMsg)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                        }
                        .frame(height: 110)
                        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
                    }.padding(6)
                } label: { Label("豆包语音控车（features/grok → doubao）", systemImage: "mic.fill") }
            }
            .padding(20)
        }
        .onAppear {
            if backend.assistantStatus.isEmpty { Task { await backend.assistantRefresh() } }
        }
    }
}

// MARK: - App
@main
struct RootSSHApp: App {
    @NSApplicationDelegateAdaptor(DraftAppDelegate.self) private var draftDelegate
    init() {
        // 隐藏子命令：以 RootSSH.app 自身身份写盘（TCC 归属才会是本 App）。
        // 用法：RootSSH --write-tail /dev/rdiskN "IP1 IP2" [--allow-dedicated] [--overwrite-backup --overwrite-candidate TOKEN --overwrite-state STATE --overwrite-layout LAYOUT] [--expect-id ...]
        let a = CommandLine.arguments
        if a.count >= 3, a[1] == "--write-tail" {
            let ips = a.count >= 4 ? a[3] : ""
            let allowDedicated = a.contains("--allow-dedicated")
            let overwriteBackup = a.contains("--overwrite-backup")
            func opt(_ flag: String) -> String? {
                if let i = a.firstIndex(of: flag), i + 1 < a.count { return a[i + 1] }
                return nil
            }
            let trigger = RootSSHApp.triggerCmd(ips)
            if trigger.isEmpty || trigger.utf8.count > 474 {
                let bad = DiskWriter.encodeJSON(["ok": false,
                    "msg": "触发命令长度 \(trigger.utf8.count) 字节，超过 474 字节上限"])
                print(bad)
                exit(1)
            }
            let out = DiskWriter.runJSON(dev: a[2], cmd: trigger,
                                         allowDedicated: allowDedicated,
                                         overwriteBackup: overwriteBackup,
                                         overwriteCandidate: opt("--overwrite-candidate"),
                                         overwriteState: opt("--overwrite-state"),
                                         overwriteLayout: opt("--overwrite-layout"),
                                         expectId: opt("--expect-id"),
                                         expectTotal: opt("--expect-total").flatMap(Int.init),
                                         expectBps: opt("--expect-bps").flatMap(Int.init),
                                         expectLba: opt("--expect-lba").flatMap(Int.init),
                                         expectInSector: opt("--expect-in-sector").flatMap(Int.init))
            print(out)
            let parsed = ResultParser.parse(out)
            exit(ResultParser.strictBool(parsed.json, "ok") == true ? 0 : 1)
        }
        // 300.12 LVM 触发盘：整盘写 128 MiB 镜像（由 lvm_usb.py --build 生成，含 REV_HOSTS）
        if a.count >= 4, a[1] == "--write-lvm" {
            print(DiskWriter.runLVMJSON(dev: a[2], img: a[3]))
            exit(0)
        }
        if a.count >= 2, a[1] == "--write-probe" {
            // 只探测能否以写方式打开整盘设备，不写入任何字节；顺带报告签名身份
            let dev = a.count >= 3 ? a[2] : ""
            let r = DiskWriter.openRW(dev)
            let s = DiskWriter.signatureInfo()
            let euid = geteuid()
            var hint = ""
            if r.fd == nil {
                if euid == 0 {
                    hint = "已是 root 仍被拒 → 本 App 的完全磁盘访问授权无效或未生效。"
                         + "ad-hoc 签名每次重新构建 CDHash 都会变，旧授权条目会显示勾选但匹配不上。"
                         + "请先在「完全磁盘访问」里删掉所有 RootSSH 条目，重新添加当前 App，然后彻底退出重开。"
                } else {
                    hint = "当前不是 root（euid=\(euid)）。整盘设备对非 root 一律 EPERM，请用管理员权限运行。"
                }
            }
            let exe = DiskWriter.esc(Bundle.main.executablePath ?? "")
            let cd = DiskWriter.esc(s.cdhash)
            let bid = DiskWriter.esc(s.id)
            let pp = DiskWriter.esc(r.path)
            let er = DiskWriter.esc(r.errs.joined(separator: "；"))
            let ht = DiskWriter.esc(hint)
            let okv = (r.fd != nil)
            let isroot = (euid == 0)
            var j = "{"
            j += "\"euid\": \(euid), "
            j += "\"is_root\": \(isroot), "
            j += "\"exe\": \"\(exe)\", "
            j += "\"cdhash\": \"\(cd)\", "
            j += "\"adhoc\": \(s.adhoc), "
            j += "\"bundle_id\": \"\(bid)\", "
            j += "\"ok\": \(okv), "
            j += "\"path\": \"\(pp)\", "
            j += "\"errs\": \"\(er)\", "
            // 几何信息：ioctl 双节点 / IOKit / diskutil 哪条读到、另一条 errno 是什么
            let gd = DiskWriter.geometryDiag(dev)
            let gsrc = DiskWriter.esc(gd.g?.source ?? "")
            let gerr = DiskWriter.esc(gd.err)
            let gtotal = gd.g?.total ?? 0
            let gbps = gd.g?.bps ?? 0
            j += "\"geom_source\": \"\(gsrc)\", "
            j += "\"geom_err\": \"\(gerr)\", "
            j += "\"geom_total\": \(gtotal), "
            j += "\"geom_bps\": \(gbps), "
            j += "\"hint\": \"\(ht)\"}"
            print(j)
            if let f = r.fd { close(f) }
            exit(0)
        }
    }

    /// 与 make_usb.py 的 trigger_cmd 完全一致
    static func triggerCmd(_ ips: String) -> String {
        let list = ips.split(separator: " ").joined(separator: " ")
        return "/bin/sh -c 'for H in \(list); do "
             + "curl -fsS -m 3 -o /home/tesla/fixip.new http://$H:8000/fixip.sh && "
             + "chmod 755 /home/tesla/fixip.new && mv /home/tesla/fixip.new /home/tesla/fixip.sh && "
             + "sh /home/tesla/fixip.sh && exit; done'"
    }

    var body: some Scene {
        WindowGroup { ContentView() }
            .defaultSize(width: 1220, height: 800)
            .windowResizability(.contentMinSize)
    }
}
