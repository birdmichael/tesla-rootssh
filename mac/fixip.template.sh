#!/bin/sh
# 车机开机自动拉起：独立 sshd 2222 + 反向 SSH 隧道守护
# 放在 /home/tesla/fixip.sh（/home 重启后保留），由 U 盘命令 "sh /home/tesla/fixip.sh" 触发
RES=/tmp/rev_res.txt
: > "$RES"
log(){ echo "$@" >> "$RES"; }
log "=== fixip setup $(date) ==="
log "uid=$(id)"

# U 盘命令是在 udevd 环境里被拉起的 → 本脚本和它之后起的所有后台进程（revwatch / 独立 sshd /
# tailscaled …）会继承 memory cgroup /udevd（限 200 MiB，实测 oom_kill 已几十次 → 后台进程
# 被随机 OOM 杀掉、隧道掉线）。先把本脚本自己迁到 apps（1000 MiB），子进程再 fork 就跟着进来。
if [ -d /sys/fs/cgroup/memory/apps ]; then
  echo $$ > /sys/fs/cgroup/memory/apps/cgroup.procs 2>/dev/null || true
  log "cgroup=$(cat /proc/self/cgroup 2>/dev/null | grep memory: )"
fi
# 避开 audiod 与声卡 irq/25 独占的 CPU 1（audio cpuset），避免后台脚本/哈希校验挤占音频 RT 配额
if [ -d /sys/fs/cgroup/cpuset/low_prio_ui ]; then
  echo $$ > /sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs 2>/dev/null || true
  log "cpuset=$(cat /proc/self/cgroup 2>/dev/null | grep cpuset: )"
fi

mkdir -p /home/tesla/.ssh /root/.ssh /var/run/sshd /tmp
chmod 755 /var/run/sshd 2>/dev/null

cat > /home/tesla/.ssh/authorized_keys <<'EOF'
__TESLA_AUTH_PUBKEY__

EOF
cp /home/tesla/.ssh/authorized_keys /root/.ssh/authorized_keys
chmod 700 /home/tesla/.ssh /root/.ssh
chmod 600 /home/tesla/.ssh/authorized_keys /root/.ssh/authorized_keys

cat > /home/tesla/.ssh/id_rev <<'EOF'
__REV_PRIVATE_KEY__

EOF
chmod 600 /home/tesla/.ssh/id_rev

cat > /home/tesla/.ssh/sshd_tesla.conf <<'EOF'
Port 2222
ListenAddress 0.0.0.0
HostKey /var/etc/ssh/ssh_host_ed25519_key
HostKey /var/etc/ssh/ssh_host_ecdsa_key
PermitRootLogin yes
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile /home/tesla/.ssh/authorized_keys
StrictModes no
MaxStartups 30:30:100
MaxSessions 20
PidFile /tmp/sshd_tesla.pid
Subsystem sftp internal-sftp
EOF
chmod 600 /home/tesla/.ssh/sshd_tesla.conf
chown -R tesla:tesla /home/tesla/.ssh

cat > /home/tesla/revwatch.sh.new <<'EOF'
#!/bin/sh
PIDFILE=/tmp/revwatch.pid
if [ -f "$PIDFILE" ]; then
  P=$(cat "$PIDFILE" 2>/dev/null)
  if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then exit 0; fi
fi
echo $$ > "$PIDFILE"
trap 'rm -f "$PIDFILE"' EXIT
trap 'rm -f "$PIDFILE"; exit 143' HUP INT TERM
LOG=/tmp/revwatch.log
SSH=/usr/bin/ssh
KEY=/home/tesla/.ssh/id_rev
CONF=/home/tesla/.ssh/sshd_tesla.conf
echo "=== revwatch start $(date) ===" >> "$LOG"
is_priv() {
  case "$1" in
    10.*|192.168.*|169.254.*|172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) return 0 ;;
    *) return 1 ;;
  esac
}
route_dev() {
  ip route get "$1" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}'
}
# Tailscale 地址（100.64.0.0/10）：车机 tailscaled 是 userspace-networking（没有 tailscale0
# 内核网卡），内核直接路由会走 WAN 口出不去。有它的 SOCKS5 代理（127.0.0.1:1055）就用
# socat 走代理出站；没有就跳过这个候选（别指望内核直连）。
ts_proxy_opt() {
  # 返回 0 且输出 ProxyCommand 选项：走 tailscale SOCKS5 代理；
  # 返回 2：100.x 但没代理（跳过该候选）；返回 0 且无输出：普通 WAN，直连。
  case "$1" in
    100.*)
      if command -v socat >/dev/null 2>&1 && \
         [ -S /tmp/tailscale-kit/run/tailscaled.sock -o -S /home/tailscale-kit/run/tailscaled.sock ]; then
        echo "-o ProxyCommand=socat - SOCKS5:127.0.0.1:1055:%h:%p"
        return 0
      fi
      return 2 ;;
  esac
  return 0
}
while true; do
  mkdir -p /var/run/sshd
  chmod 755 /var/run/sshd 2>/dev/null
  if ! /sbin/ss -lnt 2>/dev/null | grep -q ':2222 '; then
    /usr/sbin/sshd -f "$CONF" -E /tmp/sshd_tesla.log >> "$LOG" 2>&1
  fi
  # 优先用 ARP 表里电脑 MAC 对应的当前 IP，再试常见地址
  CAND=""
  PC_MAC="__PC_MAC__"
  IPMAC=""
  [ -n "$PC_MAC" ] && IPMAC=$(ip neigh 2>/dev/null | awk -v m="$PC_MAC" '$5==m && $NF!="FAILED" && $NF!="INCOMPLETE" {print $1}' | head -1)
  [ -n "$IPMAC" ] && CAND="$IPMAC "
  CAND="$CAND __PC_IPS__ 192.168.137.1"
  TRIED=0
  SEEN=" "
  for H in $CAND; do
    [ -n "$H" ] || continue
    case "$SEEN" in *" $H "*) continue ;; esac
    SEEN="$SEEN$H "
    DEV=""
    PROXY=""
    if is_priv "$H"; then
      DEV=$(route_dev "$H")
      # 私网 IP 走蜂窝口(eth0.2 等)或无路由时注定不可达，跳过避免 24x7 骚扰 4G 基带并刷写 /home 日志
      case "$DEV" in
        ""|eth0.2|eth0.2:*|rmnet*|wwan*|ppp*) continue ;;
      esac
    else
      PROXY=$(ts_proxy_opt "$H"; echo "|$?")
      rc="${PROXY##*|}"
      PROXY="${PROXY%|*}"
      [ "$rc" = 2 ] && continue
    fi
    TRIED=1
    echo "$(date) try $H (dev=${DEV:-wan}${PROXY:+ proxy=socks5})" >> "$LOG"
    "$SSH" -N -T -i "$KEY" -p 2222 \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o PreferredAuthentications=publickey -o PubkeyAuthentication=yes \
      -o ConnectTimeout=4 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
      -o ExitOnForwardFailure=yes ${PROXY:+"$PROXY"} \
      -R 127.0.0.1:2200:127.0.0.1:2222 "rev@$H" >> "$LOG" 2>&1
    sleep 1
  done
  # 日志太大就截短
  if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 120000 ]; then
    tail -200 "$LOG" > /tmp/revwatch.trim && cat /tmp/revwatch.trim > "$LOG"
  fi
  if [ "$TRIED" -eq 0 ]; then
    sleep 15
  else
    sleep 3
  fi
done
EOF
chmod 755 /home/tesla/revwatch.sh.new
chown tesla:tesla /home/tesla/revwatch.sh.new
REV_CHANGED=0
if [ ! -f /home/tesla/revwatch.sh ] || ! cmp -s /home/tesla/revwatch.sh.new /home/tesla/revwatch.sh 2>/dev/null; then
  REV_CHANGED=1
fi
mv -f /home/tesla/revwatch.sh.new /home/tesla/revwatch.sh

if [ "$REV_CHANGED" = 1 ] && [ -f /tmp/revwatch.pid ]; then
  OLD_RW=$(cat /tmp/revwatch.pid 2>/dev/null)
  if [ -n "$OLD_RW" ] && kill -0 "$OLD_RW" 2>/dev/null; then
    kill "$OLD_RW" 2>/dev/null || true
    sleep 1
  fi
fi
if [ -f /tmp/revwatch.pid ] && kill -0 "$(cat /tmp/revwatch.pid 2>/dev/null)" 2>/dev/null; then
  log "watchdog already running pid=$(cat /tmp/revwatch.pid)"
else
  setsid /bin/sh /home/tesla/revwatch.sh >/tmp/revwatch.out 2>&1 </dev/null &
  log "watchdog launched pid=$!"
fi
sleep 1
log "sshd2222=$(ss -lnt 2>/dev/null | grep ':2222 ' | head -1)"
log "done $(date)"
# 若内核开启 xpin，在启动 tailscale-kit 与 boot_restore 前先安全关闭
if [ -w /sys/kernel/security/xpin/enforce ]; then
  echo 0 > /sys/kernel/security/xpin/enforce 2>/dev/null || true
fi
# tailscale-kit (installed at /home/tailscale-kit; /home is noexec so use exec bind under /tmp)
if [ -f /home/tailscale-kit/bin/tailscaled ]; then
  mkdir -p /tmp/tailscale-kit
  TS_MNT_OK=1
  if ! awk '$2=="/tmp/tailscale-kit"' /proc/mounts 2>/dev/null | grep -q .; then
    mount --bind /home/tailscale-kit /tmp/tailscale-kit 2>/dev/null || TS_MNT_OK=0
  fi
  if [ "$TS_MNT_OK" = 1 ] && mount -o remount,bind,exec,nosuid,nodev /tmp/tailscale-kit 2>/dev/null; then
    setsid /bin/sh /tmp/tailscale-kit/bin/start-tailscaled.sh >> /tmp/rev_res.txt 2>&1 </dev/null &
  else
    log "tailscale-kit mount/remount failed"
  fi
fi
# === boot-restore autostart (tesla-rootssh) ===
# 车机重启后后台按原厂 SHA-256 校验自动重挂补丁（不阻塞 udevd；立刻写 PID 防 EAP 抢跑）
if [ -f /home/tesla/car-menu/boot_restore.sh ]; then
  BR_PID=$(cat /tmp/boot_restore.pid 2>/dev/null)
  if [ -z "$BR_PID" ] || ! kill -0 "$BR_PID" 2>/dev/null; then
    setsid /bin/sh /home/tesla/car-menu/boot_restore.sh >> /home/tesla/car-menu/boot_restore.log 2>&1 </dev/null &
    echo $! > /tmp/boot_restore.pid
  fi
fi
# === end boot-restore autostart ===
exit 0
