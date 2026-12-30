"""Rebuild the frozen full-A inputs in this experiment only."""
import hashlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TR = HERE.parent / 'full_a_models_20261230' / 'tfregime'
PANEL = HERE.parent / 'full_a_rebuild_20261230'
CACHE = HERE / 'cache'
sys.path.insert(0, str(TR))


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, obj):
    tmp = path.with_suffix(f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    os.replace(tmp, path)


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def verify(path, expected):
    if sha(path) != expected:
        raise ValueError(f'Checksum mismatch: {path}')


def prepare():
    import build_tfregime_features as features
    import build_router_features as router
    source = read(TR / 'protocol.json')['source']
    for name in ('symbols', 'dates'):
        verify(PANEL / 'data' / (name + '.json'), source[name + '_sha256'])
    verify(PANEL / 'r3/forward20_selected_full_a.npy', source['forward_sha256'])
    if not (CACHE / 'ready.json').exists():
        features.CACHE = router.CACHE = CACHE
        features.main()
        router.main()
    meta = read(CACHE / 'meta.json')
    verify(CACHE / 'features_featuremajor_float16.npy', source['features_sha256'])
    verify(CACHE / 'router_features.npy', source['router_features_sha256'])
    for name, checksum in meta['file_sha256'].items():
        verify(CACHE / name, checksum)
    write(CACHE / 'ready.json', dict(panel=source['features_sha256'], meta=sha(CACHE/'meta.json'),
                                   original_protocol=sha(TR/'protocol.json')))
    print('Verified original feature and router panels, dates, symbols and targets.')


if __name__ == '__main__':
    prepare()
