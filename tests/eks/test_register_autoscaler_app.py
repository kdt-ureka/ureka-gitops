"""Cluster Autoscaler registration; no AWS or cluster access."""
import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

scripts = Path(__file__).resolve().parents[2] / "scripts/eks"
sys.path.insert(0, str(scripts))
spec = importlib.util.spec_from_file_location("register_autoscaler_app", scripts / "register_autoscaler_app.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

ACCOUNT = "000000000000"
CLUSTER = {"arn": f"arn:aws:eks:ap-northeast-2:{ACCOUNT}:cluster/ureka-eks", "status": "ACTIVE",
           "endpoint": "https://example.invalid", "resourcesVpcConfig": {"vpcId": "vpc-1"}}
CONFIG = ('{"current-context": "ureka-eks", "contexts": [{"context": {"cluster": "c"}}],'
          ' "clusters": [{"name": "c", "cluster": {"server": "https://example.invalid"}}]}')
TAGS = [{"Key": "k8s.io/cluster-autoscaler/enabled", "Value": "true"},
        {"Key": "k8s.io/cluster-autoscaler/ureka-eks", "Value": "owned"},
        {"Key": "eks:nodegroup-name", "Value": "ureka-eks-general"}]


def group(tags=TAGS, **kwargs):
    return {"Tags": tags, "MinSize": 2, "MaxSize": 4, "DesiredCapacity": 3,
            "AutoScalingGroupName": "general-asg", **kwargs}


SPOT = group([*TAGS[:2], {"Key": "eks:nodegroup-name", "Value": "ureka-eks-loadtest"}],
             AutoScalingGroupName="spot-asg")


class RegisterTests(unittest.TestCase):
    def operator(self, action="check", confirm=None, aws=None):
        op = module.Register.__new__(module.Register)
        op.args = SimpleNamespace(action=action, cluster_name="ureka-eks", context="ureka-eks",
                                  confirm_cluster=confirm, expected_account_id=ACCOUNT)
        op.env = {}
        op.identity = Mock(return_value={"Account": ACCOUNT})
        op.run = Mock(return_value=CONFIG)
        op.aws = aws or self.aws()
        return op

    def aws(self, groups=None, role=True):
        groups = groups if groups is not None else [group()]

        def call(*args, payload=None):
            if args[:2] == ("eks", "describe-cluster"):
                return {"cluster": CLUSTER}
            if args[:2] == ("eks", "describe-nodegroup"):
                return {"nodegroup": {"clusterName": "ureka-eks", "nodegroupName": "ureka-eks-general",
                                      "status": "ACTIVE", "resources": {"autoScalingGroups": [{"name": "general-asg"}]}}}
            if args[:2] == ("iam", "get-role"):
                if not role:
                    raise module.SafeError("no role")
                return {"Role": {}}
            if args[:2] == ("autoscaling", "describe-auto-scaling-groups"):
                self.assertIn("Name=tag-key,Values=k8s.io/cluster-autoscaler/enabled", args)
                return {"AutoScalingGroups": groups}
            raise AssertionError(args)
        return call

    def test_inject_replaces_exactly_the_placeholder(self):
        source = module.APP.read_text()
        out = module.inject_account(source, ACCOUNT)
        self.assertIn(f"arn:aws:iam::{ACCOUNT}:role/ureka-eks-cluster-autoscaler", out)
        self.assertNotIn("ACCOUNT_ID_INJECTED_AT_REGISTRATION", out)
        with self.assertRaises(module.SafeError):
            module.inject_account(out, ACCOUNT)
        with self.assertRaises(module.SafeError):
            module.inject_account(source, "12345")

    def test_git_file_has_no_account_id(self):
        self.assertEqual(module.APP.read_text().count(module.PLACEHOLDER), 1)

    def test_manifest_discovery_and_scale_up_only_match_registration(self):
        values = json.loads(subprocess.check_output(
            ["yq", "-o=json", ".spec.source.helm.valuesObject", str(module.APP)], text=True))
        self.assertEqual(values["autoDiscovery"]["clusterName"], "ureka-eks")
        self.assertEqual(set(values["autoDiscovery"]["tags"]), {
            f"{tag['Key']}={tag['Value']}" for tag in TAGS})
        self.assertIs(values["extraArgs"]["scale-down-enabled"], False)
        self.assertIs(values["extraArgs"]["skip-nodes-with-system-pods"], True)
        self.assertEqual(values["rbac"]["serviceAccount"]["name"], "cluster-autoscaler")

    def test_nodegroup_identity_and_active_status_required(self):
        for overrides in ({"clusterName": "other"}, {"nodegroupName": "ureka-eks-loadtest"},
                          {"status": "UPDATING"}, {"resources": {"autoScalingGroups": []}}):
            original = self.aws()
            def aws(*args, **kwargs):
                result = original(*args, **kwargs)
                if args[:2] == ("eks", "describe-nodegroup"):
                    result["nodegroup"].update(overrides)
                return result
            with self.subTest(overrides=overrides), self.assertRaises(module.SafeError):
                self.operator(aws=aws).preflight()

    def test_tagged_groups_needs_all_exact_tags(self):
        only_enabled = {"Tags": [TAGS[0]]}
        self.assertEqual(module.tagged_groups([only_enabled], "ureka-eks"), [])
        other_cluster = {"Tags": [TAGS[0], {"Key": "k8s.io/cluster-autoscaler/other", "Value": "owned"}]}
        self.assertEqual(module.tagged_groups([other_cluster], "ureka-eks"), [])
        self.assertEqual(len(module.tagged_groups([{"Tags": TAGS}], "ureka-eks")), 1)

    def test_missing_role_stops_before_kubectl(self):
        op = self.operator(aws=self.aws(role=False))
        with patch.object(module.subprocess, "run") as run:
            with self.assertRaisesRegex(module.SafeError, "역할 조회 실패"):
                op.execute()
            run.assert_not_called()

    def test_no_tagged_group_or_two_groups_stop(self):
        for groups in ([], [group(), group()], [SPOT], [group(AutoScalingGroupName="wrong-asg")]):
            op = self.operator(aws=self.aws(groups=groups))
            with patch.object(module.subprocess, "run") as run:
                with self.assertRaises(module.SafeError):
                    op.execute()
                run.assert_not_called()

    def test_general_and_spot_coexist(self):
        op = self.operator(aws=self.aws(groups=[group(), SPOT]))
        self.assertIn(ACCOUNT, op.preflight())

    def test_wrong_tag_values_stop(self):
        for n in range(len(TAGS)):
            bad = [{**t, "Value": "wrong"} if i == n else t for i, t in enumerate(TAGS)]
            with self.subTest(tag=n), self.assertRaises(module.SafeError):
                self.operator(aws=self.aws(groups=[group(bad)])).preflight()

    def test_max_equal_to_desired_warns_and_allows_registration(self):
        op = self.operator(aws=self.aws(groups=[group(DesiredCapacity=4)]))
        with redirect_stdout(io.StringIO()) as out:
            self.assertIn(ACCOUNT, op.preflight())
        self.assertIn("추가 증설 여유가 없습니다", out.getvalue())

    def test_invalid_sizes_stop(self):
        for sizes in ({"MaxSize": 3}, {"DesiredCapacity": 5}, {"DesiredCapacity": 1},
                      {"MinSize": 1}, {"DesiredCapacity": None}):
            with self.subTest(sizes=sizes), self.assertRaises(module.SafeError):
                self.operator(aws=self.aws(groups=[group(**sizes)])).preflight()

    def test_wrong_cluster_rejected_before_access(self):
        op = self.operator()
        op.args.cluster_name = "other"
        with self.assertRaises(module.SafeError):
            op.preflight()
        op.identity.assert_not_called()

    def test_apply_requires_confirmation(self):
        op = self.operator(action="apply")
        with patch.object(module.subprocess, "run") as run:
            with self.assertRaises(module.SafeError):
                op.execute()
            run.assert_not_called()

    def test_check_is_server_dry_run_on_stdin(self):
        op = self.operator()
        done = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(module.subprocess, "run", return_value=done) as run:
            op.execute()
        argv = run.call_args.args[0]
        self.assertIn("--dry-run=server", argv)
        self.assertFalse(any(ACCOUNT in part for part in argv))
        self.assertIn(ACCOUNT, run.call_args.kwargs["input"])

    def test_kubectl_failure_output_not_printed(self):
        op = self.operator(action="apply", confirm="ureka-eks")
        failed = subprocess.CompletedProcess([], 1, f"echo {ACCOUNT}", f"error {ACCOUNT}")
        with patch.object(module.subprocess, "run", return_value=failed):
            with self.assertRaises(module.SafeError) as error:
                op.execute()
        self.assertNotIn(ACCOUNT, str(error.exception))


if __name__ == "__main__":
    unittest.main()
