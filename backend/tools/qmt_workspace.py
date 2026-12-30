"""Generate a QMT-native entry point; never execute the selected strategy locally."""

import argparse
from pathlib import Path


BACKEND = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = BACKEND / 'execution' / 'qmt_bridge' / 'probe.py'
DEFAULT_OUTPUT = BACKEND.parent / '.qmt_bridge' / 'workspace_entry.py'


def prepare(source=DEFAULT_SOURCE, output=DEFAULT_OUTPUT):
    source = Path(source).resolve(strict=True)
    output = Path(output).resolve()
    if source.suffix.lower() != '.py' or not source.is_file():
        raise ValueError('Select a Python strategy file')
    if source == output:
        raise ValueError('The entry point must not overwrite the strategy')
    # Compile bytes to honor both UTF-8 and older QMT encoding declarations.
    compile(source.read_bytes(), str(source), 'exec')
    entry = (
        '# coding: utf-8\n'
        '# Generated QMT entry. Load in QMT, not in a local Python terminal.\n'
        'import hashlib as _qws_hashlib\n'
        'import sys as _qws_sys\n'
        'from pathlib import Path as _qws_Path\n\n'
        '_qws_source = _qws_Path(' + ascii(str(source)) + ')\n'
        '_qws_backend = ' + ascii(str(BACKEND)) + '\n'
        '_qws_code = _qws_source.read_bytes()\n'
        'for _qws_dir in (_qws_backend, str(_qws_source.parent)):\n'
        '    if _qws_dir not in _qws_sys.path:\n'
        '        _qws_sys.path.insert(0, _qws_dir)\n'
        "__file__ = str(_qws_source)\n"
        "print('QMT_WORKSPACE_SOURCE:', str(_qws_source), flush=True)\n"
        "print('QMT_WORKSPACE_SHA256:', "
        "_qws_hashlib.sha256(_qws_code).hexdigest(), flush=True)\n"
        "exec(compile(_qws_code, str(_qws_source), 'exec'), globals(), globals())\n"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(entry, encoding='utf-8')
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    try:
        output = prepare(args.source, args.output)
    except (OSError, ValueError, SyntaxError) as exc:
        parser.exit(1, 'QMT entry generation failed: ' + str(exc) + '\n')
    print('Entry generated (strategy NOT started): ' + str(output))
    print('Import this entry into QMT once. Stop and reconcile before each restart.')
    print('The entry does not verify the client/account or disable strategy orders.')


if __name__ == '__main__':
    main()
