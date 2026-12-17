"""Check the public launch contract and deployed package boundaries."""
import ast
from contextlib import chdir
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.improvement.policy_replay import development_data
from app.paths import APP_DIR, DATA, ROOT, WEB
from app.retrieval.reranker import Reranker
from main import app, create_app


class PackageLayoutTests(unittest.TestCase):
    def test_public_cli_works_from_an_unrelated_directory(self):
        with TemporaryDirectory() as folder:
            env = dict(os.environ, PYTHON_DOTENV_DISABLED="1", PYTHONPATH="", DEEPSEEK_API_KEY="")
            result = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(ROOT / "main.py"), "--help"],
                cwd=folder, env=env, capture_output=True, timeout=30, check=True,
            )
            self.assertIn(b"--no-schedule", result.stdout)
            self.assertIn(b"--port", result.stdout)

    def test_web_assets_and_replay_do_not_follow_the_working_directory(self):
        env = {"DEEPSEEK_API_KEY": "", "RADAR_HYBRID": "0", "RADAR_RERANK": "off", "RADAR_OTLP_ENDPOINT": ""}
        with TemporaryDirectory() as folder, chdir(folder), patch.dict(os.environ, env):
            db = Path(folder) / "temp.sqlite3"
            with TestClient(create_app(database=db, scheduler=False)) as client:
                self.assertEqual(client.get("/").content, (WEB / "index.html").read_bytes())
                self.assertEqual(client.get("/dialogue.js").content, (WEB / "dialogue.js").read_bytes())
                self.assertEqual(client.get("/papers.js").headers["content-type"].split(";")[0], "text/javascript")
                self.assertEqual(client.get("/openapi.json").json(), app.openapi())
                self.assertEqual(client.get("/api/health").json()["status"], "ok")
            self.assertTrue(db.is_file())
            self.assertEqual(Reranker().cache_dir, DATA / "reranker")
            self.assertEqual([s["version"] for s in development_data()],
                             ["holdout-v1", "holdout-v2", "policy-dev-1"])

    def test_runtime_has_no_dependency_on_offline_scripts_or_test_fixtures(self):
        for path in [ROOT / "main.py", *APP_DIR.rglob("*.py")]:
            with self.subTest(module=path.relative_to(ROOT)):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and not node.level:
                        names = [node.module]
                    elif isinstance(node, ast.Import):
                        names = [item.name for item in node.names]
                    else:
                        continue
                    for name in names:
                        self.assertNotIn(name.split(".")[0], {"tests", "eval"})
