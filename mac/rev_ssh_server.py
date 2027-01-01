import asyncio
import logging
import os
import asyncssh

import ssh_keys  # 本机生成的 host_rev_key / id_rev.pub（不在仓库里；issue #44）

LOG = os.path.join(ssh_keys.run_dir(), "rev_ssh.log")  # 不写进 App 包（会破签名封条，见 ssh_keys.run_dir）
KEYS = ssh_keys.ensure_keys()
HOST_KEY = str(KEYS["host_rev"])
AUTH_PUB_FILE = str(KEYS["rev"]) + ".pub"
ALLOWED_PORTS = {2200, 2201}
# 比对 wire key 的 public_data（纯 base64 材料）而不是 export_public_key() 文本：
# 文本里带注释，注释不同就永不相等（#46 密钥不符连不上 2200 的成因）。
with open(AUTH_PUB_FILE, "r", encoding="ascii") as _f:
    AUTHORIZED_PUB = asyncssh.import_public_key(_f.read()).public_data

logging.basicConfig(
    filename=LOG,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)
_note = ssh_keys.legacy_key_note()
if _note:
    logging.warning(_note)

class RevSSHServer(asyncssh.SSHServer):
    def connection_made(self, conn):
        logging.info("connection made from %s", conn.get_extra_info("peername"))

    def connection_lost(self, exc):
        logging.info("connection lost: %r", exc)

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        try:
            key_ok = key.public_data == AUTHORIZED_PUB
            fp = key.get_fingerprint() if hasattr(key, "get_fingerprint") else "?"
        except Exception:
            key_ok = False
            fp = "?"
        ok = username == "rev" and key_ok
        logging.info("auth key user=%s ok=%s fp=%s", username, ok, fp)
        return ok

    def server_requested(self, listen_host, listen_port):
        logging.info("server_requested %s:%s", listen_host, listen_port)
        if listen_host in ("127.0.0.1", "localhost", "::1") and listen_port in ALLOWED_PORTS:
            logging.info("  -> accept remote-forward %s:%s（隧道将映射到本机 → 2200 可用）",
                         listen_host, listen_port)
            return True
        logging.warning("  -> reject remote-forward %s:%s（非 127.0.0.1 或端口不在 %s）",
                        listen_host, listen_port, ALLOWED_PORTS)
        return False

async def main():
    logging.info("starting reverse SSH server on 0.0.0.0:2222（等待车机反连）")
    try:
        await asyncssh.create_server(
            RevSSHServer,
            "0.0.0.0",
            2222,
            server_host_keys=[HOST_KEY],
            reuse_address=True,
            encoding=None,
        )
    except Exception as exc:
        logging.exception("bind 0.0.0.0:2222 失败（端口被占用/无权限？）: %s", exc)
        raise
    logging.info("listening 0.0.0.0:2222")
    await asyncio.Future()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        logging.exception("server crashed: %s", exc)
        raise
