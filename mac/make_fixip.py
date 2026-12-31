#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用本机 IP/MAC 与当前配对校验后的 SSH 公/私钥填充 fixip.template.sh，生成车机侧 fixip.sh。"""
import argparse
import os
import re
import sys
from pathlib import Path

import ssh_keys
from netinfo import pc_ips, pc_mac

HERE = os.path.dirname(os.path.abspath(__file__))


def _auto_ips():
    try:
        return pc_ips()
    except Exception:
        return []


def _auto_mac():
    try:
        return pc_mac() or ''
    except Exception:
        return ''


def _to_lf(text):
    """把 CRLF / 孤立 CR 统一成 LF（不改内容，只改换行）。"""
    return text.replace('\r\n', '\n').replace('\r', '\n')


def render_fixip(here, ips, mac=None, key_dir=None):
    """用本机 IP/MAC + 本机密钥渲染 fixip.template.sh → fixip.sh。
    密钥目录默认 app 私有目录（本机生成，issue #44）；key_dir 仅供测试/调用方指定。
    旧版随包的 scripts/ssh 密钥是公开过的，绝不沿用（ssh_keys.legacy_key_note() 会提示轮换）。"""
    if not ips:
        raise ValueError('没找到局域网 IPv4，检查网络连接')
    if mac is None:
        mac = _auto_mac()
    keys = ssh_keys.ensure_keys(key_dir)
    tesla_pub = ssh_keys.pub_material(
        Path(str(keys['tesla']) + '.pub').read_text(encoding='utf-8')).strip()
    rev_priv = Path(keys['rev']).read_text(encoding='utf-8').strip()
    if not tesla_pub or not rev_priv:
        raise ValueError('SSH 公钥/私钥内容为空')
    tpl_path = os.path.join(here, 'fixip.template.sh')
    with open(tpl_path, encoding='utf-8') as f:
        tpl = f.read()
    # 模板在 Windows 上可能被 Git/编辑器保存成 CRLF；统一成 LF 后再注入（对齐上游 v1.0.5）。
    tpl = _to_lf(tpl)
    out = (tpl.replace('__TESLA_AUTH_PUBKEY__', tesla_pub)
              .replace('__REV_PRIVATE_KEY__', rev_priv)
              .replace('__PC_IPS__', ' '.join(ips))
              .replace('__PC_MAC__', mac or ''))
    left = re.search(r'__[A-Z_]+__', out)
    if left:
        raise ValueError('fixip.sh 模板中仍有未替换占位符：%s' % left.group(0))
    dst = os.path.join(here, 'fixip.sh')
    # 车机是 Linux /bin/sh；必须直接写 LF 字节，不能用文本模式 open(..., 'w')，
    # 否则 Windows 会把每个 \n 翻译成 \r\n，车机脚本无法解析（对齐上游 v1.0.5）。
    data = _to_lf(out).encode('utf-8')
    with open(dst, 'wb') as f:
        f.write(data)
    os.chmod(dst, 0o755)
    return dst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--nics', default='')
    ap.add_argument('--mac', default=None)
    a = ap.parse_args()
    sel = [x for x in a.nics.split() if x]
    ips = []
    for x in sel + _auto_ips():
        if x not in ips:
            ips.append(x)
    try:
        dst = render_fixip(HERE, ips, a.mac)
    except Exception as e:
        sys.stderr.write('[!] %s\n' % e)
        sys.exit(1)
    mac = a.mac if a.mac is not None else _auto_mac()
    print('[+] 已生成 fixip.sh')
    print('    PC_IPS =', ' '.join(ips))
    print('    PC_MAC =', mac)
    print('    path   =', dst)
    print('    keys   =', ssh_keys.default_dir())
    note = ssh_keys.legacy_key_note()
    if note:
        sys.stderr.write('[!] %s\n' % note)
    print('    keys   =', ssh_keys.default_dir())
    note = ssh_keys.legacy_key_note()
    if note:
        sys.stderr.write('[!] %s\n' % note)


if __name__ == '__main__':
    main()
