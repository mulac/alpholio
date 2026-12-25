import subprocess
import sys
import unittest
from pathlib import Path

from trusted.job import job


class BoundaryTests(unittest.TestCase):
    def test_job(self):
        spec = job("isa", "docker.io/library/python@sha256:" + "a" * 64)["spec"]
        pod = spec["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(spec["backoffLimit"], 0)
        container, = pod["containers"]
        for item in container["env"]:
            self.assertEqual(item["valueFrom"]["secretKeyRef"]["name"], "trading212-isa")
            self.assertNotIn("value", item)
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])

    def test_reject_mutable_image(self):
        with self.assertRaises(ValueError):
            job("isa", "python:latest")

    def test_isolated_entrypoint(self):
        result = subprocess.run([sys.executable, "-I", "-S", "trusted/collect.py"],
                                env={}, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"ALPHOLIO_V1 MISSING\n")
        self.assertEqual(result.stderr, b"")

    def test_workflows(self):
        workflows = Path(".github/workflows")
        offline = (workflows / "test.yml").read_text()
        self.assertNotIn("secrets", offline.lower())
        live = (workflows / "verify-trading212.yml").read_text()
        self.assertIn("workflow_dispatch:", live)
        self.assertIn("ref: 4de60f1b1a74e52b4d163cc8332debf4028deea5", live)
        self.assertEqual([line.strip() for line in live.splitlines() if "- run:" in line],
                         ["- run: python3 -I -S trusted/collect.py"])

    def test_replay_is_opt_in_and_pinned(self):
        text = Path(".github/workflows/share-replay.yml").read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("default: false", text)
        self.assertIn("github.triggering_actor == 'mulac'", text)
        self.assertIn("github.ref == 'refs/heads/main'", text)
        self.assertIn("ref: 145cdfb5c142e06a4a5d8f3526a691fff9fc7f44", text)
        self.assertIn("if: inputs.export && hashFiles('share-replay.p7m')", text)
        self.assertIn("retention-days: 1", text)
        self.assertEqual([line.strip() for line in text.splitlines() if "path:" in line],
                         ["path: share-replay.p7m"])
        self.assertEqual([line.strip() for line in text.splitlines() if "- run:" in line],
                         ["- run: python3 -I -S trusted/refresh_actions.py data/actions.json --optional",
                          "- run: python3 -I -S trusted/share_replay.py"])

    def test_separate_feed_and_broker_steps(self):
        for name in ("share-replay", "audit-history"):
            text = Path(".github/workflows/" + name + ".yml").read_text()
            _, feed, broker = text.split("- run:")
            self.assertIn("ALPHOLIO_DATA_KEY_ID", feed)
            self.assertNotIn("TRADING212", feed)
            self.assertIn("TRADING212", broker)
            self.assertNotIn("ALPHOLIO_DATA", broker)
            self.assertIn("ref: 145cdfb5c142e06a4a5d8f3526a691fff9fc7f44", text)
