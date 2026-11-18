# coding: utf-8
"""QMT-native connectivity probe. No account queries or trading calls."""

import sys


_probe_seen_bar = False


def init(ContextInfo):
    print('QMT_WORKSPACE_HELLO: Hello World', flush=True)
    print('QMT_WORKSPACE_PROBE_INIT: python=' + sys.version.split()[0],
          'context=' + type(ContextInfo).__name__, flush=True)


def handlebar(ContextInfo):
    global _probe_seen_bar
    if not _probe_seen_bar:
        print('QMT_WORKSPACE_PROBE_BAR: native handlebar received; no orders',
              flush=True)
        _probe_seen_bar = True
