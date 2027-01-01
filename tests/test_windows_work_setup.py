import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from token_meter.services import work_setup_windows as W


class WindowsWorkSetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = {"enabled": True, "ollama_url": W.DEFAULT_OLLAMA_URL, "model": "token-meter-gemma"}
        self.setup = W.WindowsWorkSetup(root=folder.name, get_settings=lambda: self.settings,
                                        set_ollama_url=lambda url: self.settings.update(ollama_url=url))

    def test_reuses_a_compatible_owned_endpoint_with_model_without_running_a_cli(self):
        with mock.patch.object(self.setup, "_version", return_value=(0, 34, 4)), \
                mock.patch.object(self.setup, "_owned", return_value=True), \
                mock.patch.object(self.setup, "_has_model", return_value=True), \
                mock.patch.object(self.setup, "_install_ollama") as install:
            self.assertEqual(self.setup._ollama(W.DEFAULT_OLLAMA_URL), (W.DEFAULT_OLLAMA_URL, None))
        install.assert_not_called()

    def test_never_replaces_an_unverified_custom_endpoint(self):
        with mock.patch.object(self.setup, "_version", return_value=(0, 34, 4)), \
                mock.patch.object(self.setup, "_owned", return_value=False), \
                mock.patch.object(self.setup, "_install_ollama") as install:
            with self.assertRaises(W.SetupError) as error:
                self.setup._ollama("http://127.0.0.1:10000")
        self.assertEqual(error.exception.reason, "ollama_offline")
        install.assert_not_called()

    def test_unknown_ram_blocks_setup_before_touching_ollama(self):
        with mock.patch.object(self.setup, "total_memory", return_value=0), \
                mock.patch.object(self.setup, "_ollama") as endpoint:
            with self.assertRaises(W.SetupError) as error:
                self.setup.run()
        self.assertEqual(error.exception.reason, "memory")
        endpoint.assert_not_called()

    def test_cloud_alias_is_refused_even_on_an_owned_endpoint(self):
        with mock.patch.object(self.setup, "_get_json", return_value={
            "models": [{"name": "token-meter-gemma:latest", "remote_host": "example.invalid"}]
        }):
            with self.assertRaises(W.SetupError) as error:
                self.setup._has_model(W.DEFAULT_OLLAMA_URL, "token-meter-gemma")
        self.assertEqual(error.exception.detail, "remote_model")

    def test_archive_rejects_unsafe_paths_without_writing_files(self):
        for name in ("../outside", "C:/outside", "dir/outside", "dir/NUL.dll", "a:stream"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                with zipfile.ZipFile(root / "test.zip", "w") as archive:
                    archive.writestr("ollama.exe", b"exe")
                    archive.writestr(name, b"unsafe")
                if name == "dir/outside":
                    # zipfile normalizes separators when writing Windows fixtures.
                    path = root / "test.zip"
                    path.write_bytes(path.read_bytes().replace(b"dir/outside", b"dir\\outside"))
                with self.assertRaises(W.SetupError):
                    W.extract_archive(root / "test.zip", root / "out", lambda: None)
                self.assertFalse((root / "out" / "ollama.exe").exists())

    def test_archive_rejects_a_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            with zipfile.ZipFile(root / "test.zip", "w") as archive:
                archive.writestr(link, b"../outside")
            with self.assertRaises(W.SetupError):
                W.extract_archive(root / "test.zip", root / "out", lambda: None)
