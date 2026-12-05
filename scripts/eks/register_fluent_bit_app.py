#!/usr/bin/env python3
"""Register the Fluent Bit Application (gitops#46): app logs of dev/prod to CloudWatch Logs /ureka/eks/app.

Same pattern as register_lbc_app.py. The account ID never goes to Git, any argv (this tool's or kubectl's) or
the screen: the approved ID is read from UREKA_EXPECTED_ACCOUNT_ID, compared with STS, substituted into the IRSA
role ARN placeholder in memory and passed to kubectl on standard input.
check: account/cluster/context, IAM role ureka-eks-fluent-bit present, log group /ureka/eks/app present with
       7-day retention, then server dry-run (no cluster change).
apply: same checks, then server-side apply of the Application only (a person then Syncs it in Argo CD).
Fluent Bit cannot create the log group (auto_create_group Off, no IAM permission), so the shared stack goes first.
"""
import argparse
import json
import os
import re
import subprocess
import sys

from operate import Operator, SafeError, ROOT
from bootstrap_argocd import verify_destination

APP = ROOT / "argocd/eks/fluent-bit-app.yaml"
ROLE = "ureka-eks-fluent-bit"
PLACEHOLDER = f"arn:aws:iam::ACCOUNT_ID_INJECTED_AT_REGISTRATION:role/{ROLE}"
LOG_GROUP = "/ureka/eks/app"
RETENTION_DAYS = 7


def inject_account(source, account):
    if not re.fullmatch(r"[0-9]{12}", account or ""):
        raise SafeError("승인 계정 ID 형식(12자리)이 아닙니다(값은 출력하지 않음).")
    if source.count(PLACEHOLDER) != 1 or source.count("ACCOUNT_ID_INJECTED_AT_REGISTRATION") != 1:
        raise SafeError("Application 파일의 역할 ARN 자리표시를 정확히 하나 찾지 못했습니다(Git에 값이 들어갔는지 확인).")
    return source.replace(PLACEHOLDER, f"arn:aws:iam::{account}:role/{ROLE}")


def check_log_group(groups):
    found = [g for g in groups if g.get("logGroupName") == LOG_GROUP]
    if not found:
        raise SafeError(f"로그 그룹 {LOG_GROUP}이 없습니다. shared 스택 apply를 먼저 해 주세요.")
    if found[0].get("retentionInDays") != RETENTION_DAYS:
        raise SafeError(f"로그 그룹 {LOG_GROUP}의 보관 기간이 {RETENTION_DAYS}일이 아닙니다. shared 스택을 확인해 주세요.")


class Register(Operator):
    def k(self, *args):
        return ["kubectl", "--context", self.args.context, *args]

    def preflight(self):
        identity = self.identity()
        cluster = self.aws("eks", "describe-cluster", "--name", self.args.cluster_name)["cluster"]
        config = json.loads(self.run(self.k("config", "view", "--minify", "-o", "json")))
        verify_destination(cluster, config, identity["Account"], self.args.context)
        # eks apply 전이면 역할이 없다. 없는 채로 등록하면 Fluent Bit이 STS에서 거절당해 아무 로그도 못 보낸다.
        self.aws("iam", "get-role", "--role-name", ROLE)
        groups = self.aws("logs", "describe-log-groups", "--log-group-name-prefix", LOG_GROUP)["logGroups"]
        check_log_group(groups)
        return inject_account(APP.read_text(), identity["Account"])

    def execute(self):
        if self.args.action == "apply" and self.args.confirm_cluster != self.args.cluster_name:
            raise SafeError("실제 등록은 --confirm-cluster에 클러스터 이름을 명시해야 합니다.")
        manifest = self.preflight()
        dry = ["--dry-run=server"] if self.args.action == "check" else []
        result = subprocess.run(self.k("apply", "--server-side", "--field-manager=ureka-eks-fluent-bit-register",
                                       *dry, "-f", "-"),
                                cwd=ROOT, env=self.env, input=manifest, capture_output=True, text=True)
        manifest = None
        if result.returncode:
            # kubectl output may echo the manifest (account ID); never print it.
            raise SafeError("Application 등록 실패. 출력에 계정 ID가 있을 수 있어 표시하지 않습니다.")
        if self.args.action == "check":
            print("확인 완료(서버 dry-run, 변경 없음): fluent-bit")
        else:
            print("등록 완료: fluent-bit. Argo CD에서 직접 Sync하고 DaemonSet이 노드마다 Ready인지 확인하세요.")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Register Fluent Bit Application (app logs to CloudWatch Logs).")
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
