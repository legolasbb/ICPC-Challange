import json
import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent

EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "example.toml"


class OfflineTests(unittest.TestCase):
    def test_toy_cli_and_mock_never_launch_agy_or_use_network(self) -> None:
        # Audit in a child because a Python audit hook remains active until process exit.
        guarded_cli = dedent("""\
            import sys

            attempts = []
            forbidden = {
                "subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn",
                "os.system", "os.fork", "os.forkpty", "socket.connect",
                "socket.getaddrinfo", "socket.sendto",
            }

            def guard(event, _args):
                if event in forbidden:
                    attempts.append(event)
                    raise RuntimeError(f"offline demo attempted {event}")

            sys.addaudithook(guard)
            from challenge_lab.cli import main

            code = main(sys.argv[1:])
            if attempts:
                raise RuntimeError(f"offline demo attempted {attempts}")
            raise SystemExit(code)
            """)
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                guarded_cli,
                "toy",
                "--config",
                str(EXAMPLE_CONFIG),
                "--seed",
                "42",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["provider"], "mock")
        self.assertEqual(payload["provider_result"]["status"], "ready")
        self.assertEqual(payload["score"], 213)
