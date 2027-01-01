using System;
using System.IO;
using System.Text;

namespace TeslaRootSSH;

// 生成车机侧用的 fixip.sh：委托 make_fixip.py 统一做 SSH 密钥只读校验与占位符替换
// （__PC_IPS__ / __PC_MAC__ / __TESLA_AUTH_PUBKEY__ / __REV_PRIVATE_KEY__）。
public static class Fixip
{
    public static string TemplatePath => Path.Combine(Backend.ScriptsDir, "fixip.template.sh");
    // 输出到运行期目录（agent_server.py 也从那里读，见 ssh_keys.run_dir）
    public static string OutputPath => Path.Combine(Backend.RunDir, "fixip.sh");

    public static bool Ensure(string ips, string mac, out string err)
    {
        err = "";
        try
        {
            if (!File.Exists(TemplatePath)) { err = "缺少模板 " + TemplatePath; return false; }
            if (string.IsNullOrWhiteSpace(ips)) ips = ServiceMgr.LocalIps();
            if (string.IsNullOrWhiteSpace(ips)) { err = "没有可用的局域网 IP（检查电脑网络连接）"; return false; }
            if (string.IsNullOrWhiteSpace(mac)) mac = ServiceMgr.LocalMac();
            var (rc, outText) = Backend.RunPython("make_fixip.py",
                "--nics \"" + ips.Trim() + "\" --mac \"" + mac.Trim() + "\"");
            if (rc != 0) { err = outText.Trim(); return false; }
            return true;
        }
        catch (Exception ex) { err = ex.Message; return false; }
    }
}
