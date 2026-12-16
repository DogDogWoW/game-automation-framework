from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pytest

from game_automation_framework.config import read_settings
from game_automation_framework.contracts import ApiFault


_PROFILE = """config_version = "1.0"
[model_profiles.fixture]
adapter = "deepseek_responses"
base_url = "http://127.0.0.1:8081"
model = "fixture"
"""

_TARGET_CONFIG = r'''config_version = "1.0"
[[targets]]
environment_id = "isolated"
pipe = '\\.\pipe\isolated'
expected_driver = "fixture"
'''
_STARTUP = {
    "environment_id": "isolated", "client_instance_id": "observed-client",
    "driver": "fixture", "client_build": "1.2-x64", "observed_at_utc": "2026-01-01T00:00:00Z",
    "server_pid": 4242, "client_sha256": "1" * 64, "dll_sha256": "2" * 64,
}


class PlannerConfiguration(unittest.TestCase):
    def read(self, additions):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime.toml"
            path.write_text(_PROFILE + additions, encoding="utf-8")
            return read_settings(path)

    def test_profile_defaults_and_conservative_budget_cap(self):
        defaults = self.read("").planner_policies["fixture"]
        self.assertEqual((defaults.attempt_limit, defaults.max_retries, defaults.total_deadline_ms), (3, 0, 8000))
        settings = self.read("""
max_requests_per_run = 5
max_retries = 1
total_deadline_ms = 4000
max_output_tokens = 128
context_tokens = 8192
max_cost_microusd = 5000
attempt_cost_upper_bound_microusd = 2000
max_response_bytes = 4096
""")
        policy = settings.planner_policies["fixture"]
        self.assertEqual((policy.attempt_limit, policy.max_retries, policy.total_deadline_ms), (2, 1, 4000))
        self.assertEqual((policy.context_tokens, policy.max_output_tokens), (8192, 128))
        self.assertEqual(settings.model_profiles["fixture"]["max_response_bytes"], 4096)

    def test_rejects_inconsistent_profiles_at_startup(self):
        for extra in ('api_kind = "chat_completions"', 'stream = false', 'temperature = 0',
                      'max_cost_microusd = 5000', 'context_tokens = 500'):
            with self.subTest(extra=extra), self.assertRaises(ApiFault) as caught:
                self.read(extra + "\n")
            self.assertEqual(caught.exception.details["profile"], "fixture")


def test_load_verified_startup_evidence_without_disclosing_private_path(tmp_path):
    evidence_file = tmp_path / "startup.json"
    evidence_file.write_text(json.dumps(_STARTUP), encoding="utf-8")
    config = tmp_path / "runtime.toml"
    config.write_text(_TARGET_CONFIG + f'''
[[deployment_records]]
source = "verified_startup"
environment_id = "isolated"
client_instance_id = "observed-client"
startup_evidence_file = {json.dumps(evidence_file.as_posix())}

[[deployment_records]]
source = "configured_declaration"
environment_id = "isolated"
client_instance_id = "declared-client"
server_build = "declared-v1"
''', encoding="utf-8")
    verified, declared = read_settings(config).deployment_records.values()
    assert verified == {**_STARTUP, "source": "verified_startup",
                        "evidence_sha256": sha256(evidence_file.read_bytes()).hexdigest()}
    assert declared["source"] == "configured_declaration"
    assert "evidence_sha256" not in declared

    evidence_file.write_text(json.dumps({**_STARTUP, "client_instance_id": "other"}), encoding="utf-8")
    with pytest.raises(ApiFault, match="部署启动证据与配置目标不符"):
        read_settings(config)


def test_deployment_rejects_private_paths_in_manifest_fields(tmp_path):
    config = tmp_path / "runtime.toml"
    private_path = (tmp_path / 'example-build').as_posix()
    config.write_text(_TARGET_CONFIG + f'''
[[deployment_records]]
source = "configured_declaration"
environment_id = "isolated"
client_instance_id = "declared-client"
server_build = "{private_path}"
''', encoding="utf-8")
    with pytest.raises(ApiFault):
        read_settings(config)
