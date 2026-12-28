"""config.py：config.json 读取、校验与环境变量覆盖的单元测试。"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="judge-config-tests-")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def write_config(self, payload, name="config.json"):
        path = Path(self.tmpdir) / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_loads_values_from_json_file(self):
        path = self.write_config(
            {
                "host": "127.0.0.1",
                "port": 6100,
                "database_path": "custom.db",
                "service_token": "secret-token",
                "worker": {"work_seconds": 0.3, "idle_seconds": 0.1},
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = config.load_config(path)
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 6100)
        self.assertEqual(cfg.database_path, "custom.db")
        self.assertEqual(cfg.service_token, "secret-token")
        self.assertEqual(cfg.worker_work_seconds, 0.3)
        self.assertEqual(cfg.worker_idle_seconds, 0.1)

    def test_env_overrides_json(self):
        path = self.write_config(
            {
                "host": "0.0.0.0",
                "port": 5001,
                "database_path": "judge.db",
                "service_token": "dev-token",
                "worker": {"work_seconds": 1.0, "idle_seconds": 0.05},
            }
        )
        env = {
            "HOST": "127.0.0.1",
            "PORT": "6200",
            "JUDGE_DB": "/tmp/override.db",
            "JUDGE_TOKEN": "env-token",
            "JUDGE_WORKER_WORK_SECONDS": "0.25",
            "JUDGE_WORKER_IDLE_SECONDS": "0.02",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = config.load_config(path)
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 6200)
        self.assertEqual(cfg.database_path, "/tmp/override.db")
        self.assertEqual(cfg.service_token, "env-token")
        self.assertEqual(cfg.worker_work_seconds, 0.25)
        self.assertEqual(cfg.worker_idle_seconds, 0.02)

    def test_uses_judge_config_env_when_no_path_given(self):
        path = self.write_config({"port": 6300, "service_token": "from-env-path"})
        with mock.patch.dict(os.environ, {"JUDGE_CONFIG": str(path)}, clear=True):
            cfg = config.load_config()
        self.assertEqual(cfg.port, 6300)
        self.assertEqual(cfg.service_token, "from-env-path")
        # 未在 JSON 中出现的字段回落到内置默认值
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.database_path, "judge.db")
        self.assertEqual(cfg.worker_work_seconds, 1.0)
        self.assertEqual(cfg.worker_idle_seconds, 0.05)

    def test_missing_file_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(config.ConfigError):
                config.load_config(Path(self.tmpdir) / "missing.json")

    def test_invalid_json_raises(self):
        path = Path(self.tmpdir) / "bad.json"
        path.write_text("{not json", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(config.ConfigError):
                config.load_config(path)

    def test_rejects_invalid_values(self):
        bad_payloads = [
            {"port": 0},
            {"port": 70000},
            {"port": "5001"},
            {"port": True},
            {"host": ""},
            {"database_path": ""},
            {"service_token": ""},
            {"worker": {"work_seconds": 0}},
            {"worker": {"work_seconds": -1}},
            {"worker": {"work_seconds": "fast"}},
            {"worker": {"idle_seconds": -0.1}},
            {"worker": {"unknown": 1}},
            {"worker": "not-an-object"},
            {"unknown_top_key": 1},
        ]
        with mock.patch.dict(os.environ, {}, clear=True):
            for payload in bad_payloads:
                with self.subTest(payload=payload):
                    path = self.write_config(payload)
                    with self.assertRaises(config.ConfigError):
                        config.load_config(path)

    def test_rejects_invalid_env_overrides(self):
        path = self.write_config({})
        bad_envs = [
            {"PORT": "abc"},
            {"PORT": "0"},
            {"JUDGE_WORKER_WORK_SECONDS": "abc"},
            {"JUDGE_WORKER_WORK_SECONDS": "0"},
            {"JUDGE_WORKER_IDLE_SECONDS": "-1"},
        ]
        for env in bad_envs:
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(config.ConfigError):
                        config.load_config(path)

    def test_repo_config_json_loads_with_expected_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = config.load_config(config.DEFAULT_CONFIG_PATH)
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.port, 5001)
        self.assertEqual(cfg.database_path, "judge.db")
        self.assertEqual(cfg.service_token, "dev-token")
        self.assertEqual(cfg.worker_work_seconds, 1.0)
        self.assertEqual(cfg.worker_idle_seconds, 0.05)
