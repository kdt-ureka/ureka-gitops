"""Fluent Bit registration and its Application values; no AWS or cluster access."""
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

scripts = Path(__file__).resolve().parents[2] / "scripts/eks"
sys.path.insert(0, str(scripts))
spec = importlib.util.spec_from_file_location("register_fluent_bit_app", scripts / "register_fluent_bit_app.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

ACCOUNT = "000000000000"
CLUSTER = {"arn": f"arn:aws:eks:ap-northeast-2:{ACCOUNT}:cluster/ureka-eks", "status": "ACTIVE",
           "endpoint": "https://example.invalid"}
CONFIG = ('{"current-context": "ureka-eks", "contexts": [{"context": {"cluster": "c"}}],'
          ' "clusters": [{"name": "c", "cluster": {"server": "https://example.invalid"}}]}')
GROUP = {"logGroupName": "/ureka/eks/app", "retentionInDays": 7}


# CI 러너에 PyYAML이 없을 수 있어 글자로 확인한다.
TEXT = module.APP.read_text()


def setting(name):
    lines = [l.strip() for l in TEXT.splitlines() if l.strip().startswith(name + " ")]
    if len(lines) != 1:
        raise AssertionError(f"{name} 줄이 {len(lines)}개")
    return lines[0].split(None, 1)[1]


def exclude_pattern():
    return re.compile(setting("Exclude").split(None, 1)[1])


class RegisterTests(unittest.TestCase):
    def operator(self, action="check", confirm=None, groups=(GROUP,), role=True):
        op = module.Register.__new__(module.Register)
        op.args = SimpleNamespace(action=action, cluster_name="ureka-eks", context="ureka-eks",
                                  confirm_cluster=confirm, expected_account_id=ACCOUNT)
        op.env = {}
        op.identity = Mock(return_value={"Account": ACCOUNT})
        op.run = Mock(return_value=CONFIG)

        def aws(*args, payload=None):
            if args[:2] == ("eks", "describe-cluster"):
                return {"cluster": CLUSTER}
            if args[:2] == ("iam", "get-role"):
                self.assertEqual(args[2:], ("--role-name", "ureka-eks-fluent-bit"))
                if not role:
                    raise module.SafeError("실행 실패.")
                return {"Role": {}}
            if args[:2] == ("logs", "describe-log-groups"):
                return {"logGroups": list(groups)}
            raise AssertionError(args)
        op.aws = aws
        return op

    def test_inject_replaces_exactly_the_placeholder(self):
        out = module.inject_account(module.APP.read_text(), ACCOUNT)
        self.assertIn(f"arn:aws:iam::{ACCOUNT}:role/ureka-eks-fluent-bit", out)
        self.assertNotIn("ACCOUNT_ID_INJECTED_AT_REGISTRATION", out)
        with self.assertRaises(module.SafeError):
            module.inject_account(out, ACCOUNT)
        with self.assertRaises(module.SafeError):
            module.inject_account(module.APP.read_text(), "12345")

    def test_git_file_has_no_account_id(self):
        text = module.APP.read_text()
        self.assertEqual(text.count(module.PLACEHOLDER), 1)
        self.assertIsNone(re.search(r"[0-9]{12}", text))

    def test_missing_log_group_stops_before_kubectl(self):
        for groups in ((), ({"logGroupName": "/ureka/eks/app-old", "retentionInDays": 7},),
                       ({"logGroupName": "/ureka/eks/app", "retentionInDays": 30},)):
            with patch.object(module.subprocess, "run") as run:
                with self.assertRaises(module.SafeError):
                    self.operator(groups=groups).execute()
                run.assert_not_called()

    def test_missing_role_stops_before_kubectl(self):
        with patch.object(module.subprocess, "run") as run:
            with self.assertRaises(module.SafeError):
                self.operator(role=False).execute()
            run.assert_not_called()

    def test_apply_requires_confirmation(self):
        with patch.object(module.subprocess, "run") as run:
            with self.assertRaises(module.SafeError):
                self.operator(action="apply").execute()
            run.assert_not_called()

    def test_check_is_server_dry_run_on_stdin(self):
        done = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(module.subprocess, "run", return_value=done) as run:
            self.operator().execute()
        argv = run.call_args.args[0]
        self.assertIn("--dry-run=server", argv)
        self.assertFalse(any(ACCOUNT in part for part in argv))
        self.assertIn(ACCOUNT, run.call_args.kwargs["input"])

    def test_kubectl_failure_output_not_printed(self):
        failed = subprocess.CompletedProcess([], 1, f"echo {ACCOUNT}", f"error {ACCOUNT}")
        with patch.object(module.subprocess, "run", return_value=failed):
            with self.assertRaises(module.SafeError) as error:
                self.operator(action="apply", confirm="ureka-eks").execute()
        self.assertNotIn(ACCOUNT, str(error.exception))


class ValuesTests(unittest.TestCase):
    """The Application must match the eks stack role (trust: logging:fluent-bit) and the shared log group."""

    def test_names_match_terraform(self):
        self.assertIn("  destination:\n    server: https://kubernetes.default.svc\n    namespace: logging\n", TEXT)
        self.assertIn("serviceAccount:\n          create: true\n          name: fluent-bit\n", TEXT)
        self.assertEqual(setting("log_group_name"), "/ureka/eks/app")
        self.assertEqual(setting("auto_create_group"), "Off")
        self.assertEqual(setting("region"), "ap-northeast-2")

    def test_only_dev_and_prod_containers(self):
        self.assertEqual(setting("Path"), "/var/log/containers/*_dev_*.log,/var/log/containers/*_prod_*.log")
        self.assertNotIn("Name systemd", TEXT)

    def test_probe_and_metrics_lines_are_dropped(self):
        drop = exclude_pattern()
        for line in ('INFO:     10.0.1.5:43210 - "GET /healthz HTTP/1.1" 200 OK',
                     'INFO:     10.0.1.5:43210 - "GET /readyz HTTP/1.1" 200 OK',
                     '10.0.1.5 - - [02/Dec/2026:05:00:00 +0000] "GET /healthz HTTP/1.1" 200 2 "-" "kube-probe/1.33"',
                     '10.0.1.9 - - [02/Dec/2026:05:00:00 +0000] "GET /metrics HTTP/1.1" 200 812 "-" "Prometheus/3"',
                     '10.0.1.9 - - [02/Dec/2026:05:00:00 +0000] "GET /actuator/prometheus HTTP/1.1" 200 9 "-" "-"'):
            self.assertIsNotNone(drop.search(line), line)

    def test_real_requests_are_kept(self):
        drop = exclude_pattern()
        for line in ('INFO:     10.0.1.5:43210 - "POST /api/chat/v1/conversations HTTP/1.1" 200 OK',
                     '10.0.1.5 - - [02/Dec/2026:05:00:00 +0000] "GET /healthzone HTTP/1.1" 404 0 "-" "-"',
                     '10.0.1.5 - - [02/Dec/2026:05:00:00 +0000] "GET /api/content/v1/works HTTP/1.1" 200 5 "-" "-"',
                     '{"level":"INFO","service":"ureka-auth","message":"요청 처리","path":"/api/auth/v1/login","status":401}'):
            self.assertIsNone(drop.search(line), line)

    def test_json_fields_merged_without_labels(self):
        self.assertEqual(setting("Merge_Log"), "On")
        self.assertEqual(setting("Keep_Log"), "Off")
        self.assertEqual(setting("Labels"), "Off")
        self.assertEqual(setting("Annotations"), "Off")

    def test_container_cannot_write_or_escalate(self):
        for line in ("readOnlyRootFilesystem: true", "allowPrivilegeEscalation: false", "drop: [ALL]",
                     "- name: varlog\n            mountPath: /var/log\n            readOnly: true\n"):
            self.assertIn(line, TEXT)


if __name__ == "__main__":
    unittest.main()
