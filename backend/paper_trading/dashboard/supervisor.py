"""Keep the local paper dashboard available after Windows logon."""

import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import subprocess
import sys
import time

from ..local_paper import writer_lock

BACKEND = Path(__file__).resolve().parents[2]
DATA = BACKEND / 'paper_trading' / 'local_paper_data'
PAUSE = DATA / 'dashboard.pause'
PORT = 8767
INTERVAL = 10
LOG = logging.getLogger('dashboard.supervisor')


def probe():
    """Check local HTML and config. A market outage must not restart the UI."""
    connected = False
    for route in ('/', '/api/experiments'):
        conn = http.client.HTTPConnection('127.0.0.1', PORT, timeout=3)
        try:
            conn.connect()
            connected = True
            conn.request('GET', route)
            response = conn.getresponse()
            if response.status != 200:
                return 'unhealthy'
            payload = response.read(256 * 1024)
            if route == '/':
                if b'id="experiment-title"' not in payload or b'/app.js' not in payload:
                    return 'unhealthy'
            else:
                entries = json.loads(payload)
                if not isinstance(entries, list) or not entries or not all(
                    isinstance(entry, dict) and entry.get('id') and entry.get('name') for entry in entries
                ):
                    return 'unhealthy'
        except ConnectionRefusedError:
            return 'unhealthy' if connected else 'offline'
        except (http.client.HTTPException, OSError, ValueError):
            return 'unhealthy'
        finally:
            conn.close()
    return 'ok'


def launch():
    args = [sys.executable, '-u', '-B', '-X', 'utf8', '-m',
            'paper_trading.dashboard.server', '--port', str(PORT)]
    with (DATA / 'dashboard_server.log').open('ab') as stream:
        proc = subprocess.Popen(args, cwd=BACKEND, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=stream,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    LOG.info('Started dashboard PID %s', proc.pid)
    return proc


def stop_owned(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)


def supervise():
    proc = None
    failures = 0
    last = None
    try:
        while not PAUSE.exists():
            if proc is not None and proc.poll() is not None:
                LOG.warning('Dashboard PID %s exited with %s', proc.pid, proc.returncode)
                proc = None
                failures = 0
            state = probe()
            if state != last:
                LOG.info('HTTP %s on 127.0.0.1:%s', state, PORT)
                last = state
            if proc is None:
                # Never terminate an existing listener, even if its HTTP replies fail.
                if state == 'offline':
                    proc = launch()
            elif state == 'ok':
                failures = 0
            else:
                failures += 1
                if failures >= 3:
                    LOG.warning('Three failed health checks, stopping owned PID %s', proc.pid)
                    stop_owned(proc)
                    proc = None
                    failures = 0
                    continue
            time.sleep(INTERVAL)
        LOG.info('Paused by %s', PAUSE.name)
    finally:
        stop_owned(proc)


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(DATA / 'dashboard_supervisor.log', maxBytes=1_000_000,
                                  backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    try:
        with writer_lock(DATA / 'dashboard_supervisor'):
            LOG.info('Monitoring dashboard')
            supervise()
    except Exception:
        LOG.exception('Dashboard supervisor exited')
        raise


if __name__ == '__main__':
    main()
