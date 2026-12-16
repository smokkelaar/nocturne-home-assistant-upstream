"""Both supported web server layouts must retain loopback binding."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'shared/build/prepare_web.py'
spec = importlib.util.spec_from_file_location('prepare_web', SCRIPT)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class PrepareWebTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / 'pnpm-workspace.yaml'
        self.workspace.write_text('enableGlobalVirtualStore: true\n')
        self.server = self.root / 'packages/app/server.js'
        self.server.parent.mkdir(parents=True)

    def test_patches_legacy_listener(self):
        self.server.write_text('server.listen(PORT, () => {});\n')
        prepare.prepare_web(self.root)
        self.assertIn("server.listen(PORT, '127.0.0.1',", self.server.read_text())
        self.assertIn('enableGlobalVirtualStore: false', self.workspace.read_text())

    def test_preserves_native_host_listener(self):
        source = 'const HOST = process.env.HOST || undefined;\nserver.listen(PORT, HOST, () => {});\n'
        self.server.write_text(source)
        prepare.prepare_web(self.root)
        self.assertEqual(source, self.server.read_text())
        self.assertIn('enableGlobalVirtualStore: false', self.workspace.read_text())

    def test_rejects_unknown_listener_without_writing_either_file(self):
        source = 'server.listen(PORT, HOST, () => {});\n'
        self.server.write_text(source)
        with self.assertRaisesRegex(ValueError, 'server.js'):
            prepare.prepare_web(self.root)
        self.assertEqual(source, self.server.read_text())
        self.assertEqual('enableGlobalVirtualStore: true\n', self.workspace.read_text())
