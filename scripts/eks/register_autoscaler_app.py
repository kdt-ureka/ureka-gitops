#!/usr/bin/env python3
"""Register the Cluster Autoscaler Application.

The account ID never goes to Git, any argv (this tool's or kubectl's), or the screen: the approved ID is read
from UREKA_EXPECTED_ACCOUNT_ID, compared with STS, substituted into the IRSA role ARN placeholder in memory and
passed to kubectl on standard input. Raw output of failed commands is kept only in the local 0600
.local/eks/last-error.log (inherited Operator.run); do not share it.
check:  account/cluster/context, IAM role present, exactly one node group tagged for autodiscovery,
        server dry-run (no cluster change).
apply:  same checks, then server-side apply of the Application only (a person then Syncs it in Argo CD).
"""
import argparse
import os
import re
import subprocess
import sys

from operate import Operator, SafeError, ROOT
from bootstrap_argocd import verify_destination

APP = ROOT / "argocd/eks/cluster-autoscaler-app.yaml"
PLACEHOLDER = "arn:aws:iam::ACCOUNT_ID_INJECTED_AT_REGISTRATION:role/ureka-eks-cluster-autoscaler"
ROLE = "ureka-eks-cluster-autoscaler"
DISCOVERY_TAG = "k8s.io/cluster-autoscaler/enabled"


def inject_account(source, account):
    if not re.fullmatch(r"[0-9]{12}", account or ""):
        raise SafeError("승인 계정 ID 형식(12자리)이 아닙니다(값은 출력하지 않음).")
    if source.count(PLACEHOLDER) != 1 or source.count("ACCOUNT_ID_INJECTED_AT_REGISTRATION") != 1:
        raise SafeError("Application 파일의 역할 ARN 자리표시를 정확히 하나 찾지 못했습니다(Git에 값이 들어갔는지 확인).")
    return source.replace(PLACEHOLDER, f"arn:aws:iam::{account}:role/{ROLE}")


def tagged_groups(groups, cluster):
    """Auto Scaling groups the autoscaler would manage: both discovery tags present."""
    found = []
    for group in groups:
        tags = {t["Key"]: t.get("Value") for t in group.get("Tags", [])}
        if DISCOVERY_TAG in tags and tags.get(f"k8s.io/cluster-autoscaler/{cluster}") is not None:
            found.append(group)
    return found


class Register(Operator):
    def k(self, *args):
        return ["kubectl", "--context", self.args.context, *args]

    def destination(self):
        import json
        identity = self.identity()
        cluster = self.aws("eks", "describe-cluster", "--name", self.args.cluster_name)["cluster"]
        config = json.loads(self.run(self.k("config", "view", "--minify", "-o", "json")))
        verify_destination(cluster, config, identity["Account"], self.args.context)
        return identity

    def preflight(self):
        identity = self.destination()
        # autoscaler_enabled=true apply 전이면 역할이 없다. 없는 채로 등록하면 STS가 거절해 컨트롤러가 일을 못 한다.
        try:
            self.aws("iam", "get-role", "--role-name", ROLE)
        except SafeError:
            raise SafeError("IAM 역할 ureka-eks-cluster-autoscaler가 없습니다. Terraform autoscaler_enabled=true apply를 먼저 해 주세요.")
        groups = self.aws("autoscaling", "describe-auto-scaling-groups",
                          "--filters", f"Name=tag-key,Values={DISCOVERY_TAG}")["AutoScalingGroups"]
        found = tagged_groups(groups, self.args.cluster_name)
        if len(found) != 1:
            raise SafeError(f"자동 탐색 태그가 붙은 노드 그룹이 정확히 하나가 아닙니다({len(found)}개). "
                            "일반 노드 그룹만 태그되어야 하고, 부하 시험용 그룹은 제외되어야 합니다.")
        if found[0].get("MaxSize", 0) <= found[0].get("DesiredCapacity", 0):
            raise SafeError("노드 그룹 최대 크기가 현재 크기와 같아 늘릴 수 없습니다. "
                            "Terraform autoscaler_enabled=true로 최대 4를 적용했는지 확인해 주세요.")
        return inject_account(APP.read_text(), identity["Account"])

    def register(self):
        if self.args.action == "apply" and self.args.confirm_cluster != self.args.cluster_name:
            raise SafeError("실제 등록은 --confirm-cluster에 클러스터 이름을 명시해야 합니다.")
        manifest = self.preflight()
        dry = ["--dry-run=server"] if self.args.action == "check" else []
        result = subprocess.run(self.k("apply", "--server-side", "--field-manager=ureka-eks-autoscaler-register",
                                       *dry, "-f", "-"),
                                cwd=ROOT, env=self.env, input=manifest, capture_output=True, text=True)
        manifest = None
        if result.returncode:
            # kubectl output may echo the manifest (account ID); never print it.
            raise SafeError("Application 등록 실패. 출력에 계정 ID가 있을 수 있어 표시하지 않습니다.")
        if self.args.action == "check":
            print("확인 완료(서버 dry-run, 변경 없음): cluster-autoscaler")
        else:
            print("등록 완료: cluster-autoscaler. Argo CD에서 직접 Sync하고 Healthy를 확인하세요.")

    def execute(self):
        self.register()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Register the Cluster Autoscaler Application.")
    parser.add_argument("action", choices=("check", "apply"))
    parser.add_argument("--profile", required=True)
    parser.add_argument("--cluster-name", default="ureka-eks")
    parser.add_argument("--context", default="ureka-eks")
    parser.add_argument("--confirm-cluster")
    args = parser.parse_args()
    try:
        # Not an argument: argv is visible to other local processes and shell history.
        args.expected_account_id = os.environ.get("UREKA_EXPECTED_ACCOUNT_ID", "")
        if not re.fullmatch(r"[0-9]{12}", args.expected_account_id):
            raise SafeError("환경 변수 UREKA_EXPECTED_ACCOUNT_ID에 승인 계정 ID(12자리)를 넣어 주세요(값은 출력하지 않음).")
        Register(args).execute()
    except SafeError as error:
        print("중단:", error, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, IndexError):
        print("중단: 접속·설정 결과를 확인해 주세요. 비공개 로그는 공유하지 마세요.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
