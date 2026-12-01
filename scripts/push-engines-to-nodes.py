#!/usr/bin/env python3
"""节点引擎版本收敛：把服务器 engines/ 推平到所有在线启用节点。

背景：后段部署只重建 163 容器，外部裸二进制节点（112）的引擎目录不会自动更新，
历史上靠人在「工作节点」页手动点推送——忘记即长期跑旧引擎（同配置不同行为）。
本脚本把「检查 → 推送 → 轮询收敛」固化，可直接接在部署后。

用法：
  CLIP_PW=xxx python3 scripts/push-engines-to-nodes.py            # 检查并对不一致节点推送
  python3 scripts/push-engines-to-nodes.py --check                 # 只报告，不写任何东西
  python3 scripts/push-engines-to-nodes.py --only slice-worker-linux-112
  python3 scripts/push-engines-to-nodes.py --include-busy          # 明知有在跑任务也推

环境变量：
  CLIP_API  后端 API 基址，默认 http://127.0.0.1/api（在 163 上直接可用；本机跑填内网地址）
  CLIP_USER 用户名，默认 admin
  CLIP_PW   密码，必填，只从环境读取，不落盘、不打日志

退出码：0 = 应在线节点全部一致或已收敛；1 = 有节点未收敛/推送失败；2 = 登录或参数错误
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

POLL_SEC = 15


def api(base, path, token=None, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base.rstrip('/') + path, data=body,
        method='POST' if body else 'GET',
        headers={'Content-Type': 'application/json',
                 **({'Authorization': 'Bearer ' + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {'__http_error': e.code, 'detail': e.read().decode()[:300]}
    except Exception as e:  # noqa: BLE001 - 部署脚本里要把网络失败显式化而非 traceback
        return {'__error': repr(e)[:200]}


def snapshot(base, token):
    st = api(base, '/workers/engines/status', token)
    rows = api(base, '/workers/', token)
    if '__http_error' in st or '__http_error' in rows:
        return None, None, None
    return st.get('version'), st.get('file_count'), rows


def table(rows, target):
    print('%-26s %-14s %-8s %-7s %-6s %s' % ('node', 'engine_version', 'status', 'enabled', 'busy', 'verdict'))
    for x in sorted(rows, key=lambda r: str(r.get('node_id'))):
        nid = x.get('node_id')
        busy = int(x.get('current_tasks') or 0)
        if not x.get('enabled'):
            v = '跳过（已停用）'
        elif x.get('status') != 'online':
            v = '跳过（离线）'
        elif x.get('engine_version') == target:
            v = '一致'
        else:
            v = '待推送'
        print('%-26s %-14s %-8s %-7s %-6d %s'
              % (nid, x.get('engine_version'), x.get('status'), x.get('enabled'), busy, v))


def main():
    p = argparse.ArgumentParser(description='推送并核验节点引擎版本收敛')
    p.add_argument('--check', action='store_true', help='只报告，不推送')
    p.add_argument('--only', action='append', default=[], help='仅处理指定 node_id（可重复）')
    p.add_argument('--include-busy', action='store_true',
                   help='节点有在跑任务时也推送（拉包是覆盖式解压，可能与在跑子进程抢文件）')
    p.add_argument('--timeout', type=int, default=240, help='等待节点回报新版本的秒数')
    a = p.parse_args()

    base = os.environ.get('CLIP_API', 'http://127.0.0.1/api')
    pw = os.environ.get('CLIP_PW')
    if not pw:
        print('需要环境变量 CLIP_PW（后端管理员密码）', file=sys.stderr)
        return 2
    login = api(base, '/auth/login', payload={'username': os.environ.get('CLIP_USER', 'admin'), 'password': pw})
    token = login.get('access_token') or login.get('token')
    if not token:
        print('登录失败：%s' % json.dumps(login, ensure_ascii=False)[:200], file=sys.stderr)
        return 2

    target, fcount, rows = snapshot(base, token)
    if not target or rows is None:
        print('读取服务器引擎状态/节点列表失败', file=sys.stderr)
        return 2
    print('服务器引擎版本: %s（%s 个下发文件）' % (target, fcount))
    table(rows, target)

    pending = []
    for x in rows:
        nid = x.get('node_id')
        if a.only and nid not in a.only:
            continue
        if not x.get('enabled') or x.get('status') != 'online':
            continue
        if x.get('engine_version') == target:
            continue
        if int(x.get('current_tasks') or 0) > 0 and not a.include_busy:
            print('⚠️  %s 有 %d 个在跑任务，跳过推送（确认要推加 --include-busy）'
                  % (nid, int(x.get('current_tasks') or 0)))
            continue
        pending.append(nid)

    if a.check:
        print('--check 模式：不推送。待推送节点: %s' % (pending or '无'))
        return 0
    if not pending:
        print('✓ 全部启用在线节点引擎版本已一致')
        return 0

    print('推送节点: %s' % ', '.join(pending))
    for nid in pending:
        r = api(base, '/workers/%s/push-update' % nid, token, {})
        ok = r.get('ok')
        print('  push %-26s %s %s' % (nid, 'ok' if ok else 'FAIL',
                                      json.dumps(r, ensure_ascii=False)[:160]))

    deadline = time.time() + a.timeout
    converged = set()
    while time.time() < deadline:
        time.sleep(POLL_SEC)
        target2, _, rows2 = snapshot(base, token)
        if not rows2:
            continue
        for x in rows2:
            if x.get('node_id') in pending and x.get('engine_version') == target2:
                converged.add(x.get('node_id'))
                print('  ✓ %s 已收敛到 %s' % (x.get('node_id'), target2))
        if len(converged) == len(pending):
            break

    target3, _, rows3 = snapshot(base, token)
    print('\n--- 收敛后 ---')
    table(rows3, target3)
    failed = [n for n in pending if n not in converged]
    if failed:
        print('✗ 未在 %ds 内收敛: %s（节点只在消费推送指令时重算版本；手动热修过引擎的节点需再推一次才回报）'
              % (a.timeout, ', '.join(failed)), file=sys.stderr)
        return 1
    print('✓ 节点引擎版本已推平')
    return 0


if __name__ == '__main__':
    sys.exit(main())
