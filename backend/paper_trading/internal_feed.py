"""Read checksummed market frames from QMT's own output log; no xtquant."""

import base64
import hashlib
import json
import logging
import re
import time
import zlib
from pathlib import Path

LOG = logging.getLogger('local_paper')
FRAME = re.compile(
    rb'LPF1\|([a-f0-9]{32})\|([0-9]{1,10})\|([0-9]{1,5})\|([0-9]{1,5})'
    rb'\|([a-f0-9]{64})\|([A-Za-z0-9+/=]{1,900})\|END')
MAX_BYTES = 16 * 1024 * 1024


class MarketNotReady(RuntimeError):
    pass


def feed_config(strategy):
    return {
        'symbols': list(strategy.ETF_UNIVERSE),
        'history_count': strategy.HISTORY_COUNT - 1,
        'price_basis': strategy.SIGNAL_PRICE_BASIS,
        'history_source': 'qmt_server_subscription_stock_status_v1',
        'strategy': strategy._strategy_fingerprint(),
    }


def prepare_feed(output, config):
    source = Path(__file__).with_name('qmt_internal_feed.py')
    output = Path(output).resolve()
    if output == source.resolve():
        raise ValueError('Output must not overwrite the producer template')
    text = source.read_text(encoding='utf-8')
    text = text.replace('FEED_CONFIG = {}', 'FEED_CONFIG = ' + repr(config), 1)
    compile(text, str(output), 'exec')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding='utf-8')
    return output


class LogFeed:
    def __init__(self, path, config, clock=None):
        self.path = Path(path)
        self.config = config
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.files = {}
        self.parts = {}
        self.records = {}
        self.session = None
        self.sequence = 0
        self.last_timestamp = 0
        self.frames_seen = 0
        self.events_seen = {}

    def _accept(self, match):
        session, sequence, index, count, digest, chunk = match.groups()
        sequence, index, count = int(sequence), int(index), int(count)
        if not 0 <= index < count <= 10000:
            raise RuntimeError('Invalid internal feed chunk count')
        key = (session, sequence, digest, count)
        if key not in self.parts:
            if len(self.parts) >= 32:
                self.parts.pop(next(iter(self.parts)))
            self.parts[key] = {}
        parts = self.parts[key]
        if index in parts and parts[index] != chunk:
            raise RuntimeError('Conflicting internal feed chunks')
        parts[index] = chunk
        if len(parts) != count:
            return
        del self.parts[key]
        chunks = [parts[n] for n in range(count)]
        variants = [chunks]
        overlong = [index for index, value in enumerate(chunks) if len(value) > 800]
        if len(overlong) == 1 and len(chunks[overlong[0]]) <= 832:
            index = overlong[0]
            excess = len(chunks[index]) - 800
            variants.extend(
                chunks[:index] + [chunks[index][:position] + chunks[index][position + excess:]]
                + chunks[index + 1:]
                for position in range(801 - excess)
            )
        raw = None
        last_error = None
        for candidate in variants:
            try:
                payload = base64.b64decode(b''.join(candidate), validate=True)
                decoder = zlib.decompressobj()
                decoded = decoder.decompress(payload, MAX_BYTES + 1)
                if len(decoded) <= MAX_BYTES and decoder.eof and not decoder.unused_data \
                        and hashlib.sha256(decoded).hexdigest().encode() == digest:
                    raw = decoded
                    break
            except (ValueError, zlib.error) as exc:
                last_error = exc
        if raw is None:
            raise RuntimeError('Internal feed checksum/format mismatch'
                               + (': ' + str(last_error) if last_error else ''))
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise RuntimeError('Invalid internal feed envelope')
        stamp = record.get('timestamp')
        if type(stamp) is not int or stamp <= 0 or stamp > self.clock() + 5000:
            raise RuntimeError('Invalid/future internal feed clock')
        if self.clock() - stamp > 120000:
            return
        if record.get('version') != 1 or record.get('config') != self.config \
                or record.get('session') != session.decode() or record.get('sequence') != sequence:
            raise RuntimeError('Internal feed config/protocol mismatch; regenerate the QMT script')
        if stamp < self.last_timestamp:
            return
        if self.session != record['session']:
            if self.session and self.clock() - self.last_timestamp <= 10000 \
                    and record['kind'] != 'ready':
                raise RuntimeError('Multiple internal feed sessions; run only one producer')
            self.records.clear()
            self.session = record['session']
            self.sequence = 0
        if sequence <= self.sequence:
            return
        self.sequence = sequence
        self.last_timestamp = stamp
        kind = record.get('kind')
        if kind not in ('ready', 'metadata', 'ticks', 'error', 'stop'):
            raise RuntimeError('Unknown internal feed event')
        self.records[kind] = record
        self.events_seen[kind] = stamp

    def refresh(self):
        paths = (sorted(self.path.glob('XtClient_FormulaOutput_*.log'))[-2:]
                 if self.path.is_dir() else [self.path])
        if not paths or any(not path.is_file() for path in paths):
            raise MarketNotReady('QMT output log not found: ' + str(self.path))
        for path in paths:
            size = path.stat().st_size
            offset, pending = self.files.get(path, (max(0, size - MAX_BYTES), b''))
            if size < offset:
                offset, pending = 0, b''
                self.parts.clear()
                self.records.clear()
            if size - offset > MAX_BYTES:
                offset, pending = size - MAX_BYTES, b''
                self.parts.clear()
                self.records.clear()
                LOG.warning('QMT feed log backlog skipped; waiting for complete fresh frames')
            with path.open('rb') as stream:
                stream.seek(offset)
                block = stream.read(MAX_BYTES)
                offset = stream.tell()
            lines = (pending + block).split(b'\n')
            pending = lines.pop()
            if len(pending) > MAX_BYTES:
                raise RuntimeError('Internal feed log line exceeds size limit')
            self.files[path] = (offset, pending)
            for line in lines:
                for match in FRAME.finditer(line):
                    self.frames_seen += 1
                    self._accept(match)
        for kind in ('error', 'stop'):
            if kind in self.records:
                raise RuntimeError('QMT internal feed ' + kind + ': '
                                   + str(self.records[kind]['data']))

    def get(self, kind, max_age):
        self.refresh()
        record = self.records.get(kind)
        if record is None or not 0 <= self.clock() - record['timestamp'] <= max_age:
            if not self.frames_seen:
                reason = (
                    'No LPF1 frames found. In QMT run the generated '
                    '.qmt_bridge\\internal_market_feed.py, NOT internal_feed.py or '
                    'run_local_paper.py. Expected QMT_LOCAL_FEED_LOADED/INIT/READY and LPF1 output.')
            elif self.parts:
                reason = 'Incomplete log chunks; waiting for a complete checksummed frame.'
            elif 'ready' in self.events_seen and 'metadata' not in self.events_seen:
                reason = 'Producer initialized but no metadata received; inspect QMT handlebar/errors.'
            else:
                reason = 'No current complete frame; inspect producer activity and log freshness.'
            raise MarketNotReady('Waiting for fresh QMT internal ' + kind + ' frame. '
                                 + reason + ' Log: ' + str(self.path))
        return record['data']
