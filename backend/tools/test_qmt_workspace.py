import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

from tools.qmt_workspace import DEFAULT_SOURCE, prepare


class QmtWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'strategy.py'
        self.output = self.root / 'generated' / 'entry.py'
        original_path = sys.path[:]
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), original_path))

    def load(self, namespace):
        with contextlib.redirect_stdout(io.StringIO()):
            exec(compile(self.output.read_bytes(), str(self.output), 'exec'),
                 namespace, namespace)

    def test_native_globals_callbacks_and_source_path_are_preserved(self):
        self.source.write_text(
            "def init(ctx):\n"
            "    native_api(account, ctx, __file__)\n"
            "def order_callback(ctx, order):\n"
            "    native_api(account, ctx, order)\n", encoding='utf-8')
        prepare(self.source, self.output)
        calls = []
        namespace = {'account': 'test-account', 'native_api': lambda *a: calls.append(a)}
        self.load(namespace)
        context, order = object(), object()
        namespace['init'](context)
        namespace['order_callback'](context, order)
        self.assertEqual(calls, [
            ('test-account', context, str(self.source)),
            ('test-account', context, order),
        ])

    def test_prepare_does_not_execute_and_restart_reads_latest_saved_source(self):
        self.source.write_text("raise RuntimeError('not during generation')",
                               encoding='utf-8')
        prepare(self.source, self.output)
        self.source.write_text('version = 1', encoding='utf-8')
        running = {}
        self.load(running)
        self.source.write_text('version = 2', encoding='utf-8')
        self.assertEqual(running['version'], 1)
        restarted = {}
        self.load(restarted)
        self.assertEqual(restarted['version'], 2)

    def test_missing_source_and_runtime_errors_propagate(self):
        self.source.write_text("raise RuntimeError('strategy failed')", encoding='utf-8')
        prepare(self.source, self.output)
        with self.assertRaisesRegex(RuntimeError, 'strategy failed'):
            self.load({})
        self.source.unlink()
        with self.assertRaises(FileNotFoundError):
            self.load({})

    def test_invalid_source_does_not_replace_existing_entry(self):
        self.output.parent.mkdir()
        self.output.write_text('existing entry', encoding='utf-8')
        self.source.write_text('def broken(', encoding='utf-8')
        with self.assertRaises(SyntaxError):
            prepare(self.source, self.output)
        self.assertEqual(self.output.read_text(encoding='utf-8'), 'existing entry')
        with self.assertRaises(ValueError):
            prepare(self.output, self.output)

    def test_source_encoding_and_sibling_imports(self):
        helper = self.root / 'qws_test_helper.py'
        helper.write_text('value = 7', encoding='utf-8')
        self.addCleanup(lambda: sys.modules.pop('qws_test_helper', None))
        self.source.write_bytes(
            b'# coding: gbk\nfrom qws_test_helper import value\nlabel = "\xd6\xd0"\n')
        prepare(self.source, self.output)
        namespace = {}
        self.load(namespace)
        self.assertEqual(namespace['value'], 7)
        self.assertEqual(namespace['label'], '\u4e2d')

    def test_default_probe_has_no_trading_dependency(self):
        prepare(DEFAULT_SOURCE, self.output)
        namespace = {}
        self.load(namespace)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            namespace['init'](object())
            namespace['handlebar'](object())
            namespace['handlebar'](object())
        self.assertIn('QMT_WORKSPACE_HELLO: Hello World', output.getvalue())
        self.assertIn('QMT_WORKSPACE_PROBE_INIT', output.getvalue())
        self.assertEqual(output.getvalue().count('QMT_WORKSPACE_PROBE_BAR'), 1)


if __name__ == '__main__':
    unittest.main()
