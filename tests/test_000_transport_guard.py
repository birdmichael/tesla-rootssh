"""Early guard for ordinary unittest discovery. Not a substitute for OS isolation."""
import os
import re
import sys
import unittest


def deny_transport(event, args):
    # Direct subprocess calls, including absolute Windows OpenSSH paths.
    # The isolated runner additionally restricts shells and network namespaces.
    if event == "socket.connect":
        raise PermissionError("Network disabled during test discovery")
    if event not in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.system"):
        return
    if not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    exe = os.fsdecode(args[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if exe.removesuffix(".exe") in {"ssh", "scp", "sftp", "sshpass", "plink", "pscp"}:
        raise PermissionError("Real SSH disabled during test discovery")
    if event == "os.system" or exe in {"sh", "bash", "zsh", "cmd.exe", "powershell.exe", "env"}:
        command = str(args[0] if event == "os.system" else args[1])
        if re.search(r"(?i)(?<![\w.-])(?:ssh|scp|sftp|sshpass|plink|pscp)(?:\.exe)?(?![\w.-])", command):
            raise PermissionError("SSH in shell disabled during test discovery")


sys.addaudithook(deny_transport)


class TransportGuardTests(unittest.TestCase):
    def test_discovery_guard_blocks_transport_without_spawning(self):
        for exe in ("ssh", "/usr/bin/scp", r"C:\Windows\System32\OpenSSH\ssh.exe"):
            with self.assertRaises(PermissionError):
                sys.audit("subprocess.Popen", exe, [exe], None, None)
        with self.assertRaises(PermissionError):
            sys.audit("subprocess.Popen", "/bin/sh", ["sh", "-c", "exec ssh example.invalid"], None, None)
