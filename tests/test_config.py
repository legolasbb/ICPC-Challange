import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from challenge_lab._wire import ContractError
from challenge_lab.config import Settings

EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "example.toml"


class SettingsTests(unittest.TestCase):
    def test_example_config_matches_defaults(self) -> None:
        self.assertEqual(Settings.load(EXAMPLE_CONFIG), Settings())

    def test_invalid_config_is_rejected(self) -> None:
        default = 'version = 1\nprovider = "mock"\n'
        invalid = (
            default.replace("version = 1", "version = 2"),
            default.replace("version = 1", "version = true"),
            default.replace('provider = "mock"', 'provider = "agy"'),
            default + 'executable = "/usr/bin/agy"\n',
            default + "resources = 2\n",
            default + "[resources]\nmax_active_jobs = 2\n",
            default + "[resources]\nmax_processes = true\n",
            default + "[resources]\nworker_memory_mib = 6145\n",
            default + "[resources]\njob_timeout_seconds = 0\n",
            default + "[resources]\nunknown = 1\n",
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            for content in invalid:
                with self.subTest(content=content), self.assertRaises(ContractError):
                    path.write_text(content, encoding="utf-8")
                    Settings.load(path)
