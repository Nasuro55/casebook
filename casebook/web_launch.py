"""Start or reuse the local service, then open its browser interface."""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

from .store import PROJECT


def health(url):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url + '/api/health', timeout=1) as response:
            data = json.load(response)
        return data.get('app') == 'casebook-local' and data.get('status') == 'ok'
    except (OSError, ValueError, urllib.error.URLError):
        return False


def main():
    parser = argparse.ArgumentParser(description='启动本机病例库网页')
    parser.add_argument('--no-open', action='store_true')
    args = parser.parse_args()
    url = 'http://127.0.0.1:8765'
    if not health(url):
        workspace = PROJECT / 'web-data'
        workspace.mkdir(parents=True, exist_ok=True)
        log = workspace / 'service.log'
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0
        with log.open('ab') as stream:
            child = subprocess.Popen([sys.executable, '-X', 'utf8', '-m', 'casebook.web'],
                cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                creationflags=flags, start_new_session=os.name != 'nt')
        for _ in range(100):
            if health(url):
                break
            if child.poll() is not None:
                # A simultaneous launcher may have won the workspace lock.
                time.sleep(.5)
                if health(url):
                    break
                print(f'服务未启动，请查看日志 {log}', file=sys.stderr)
                return 1
            time.sleep(.2)
        else:
            print(f'启动超时，请查看日志 {log}', file=sys.stderr)
            return 1
        (workspace / 'service.pid').write_text(str(child.pid), encoding='ascii')
    if not args.no_open:
        webbrowser.open(url)
    print(f'病例库已就绪 {url}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
