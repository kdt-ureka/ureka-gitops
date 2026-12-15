"""EKS 지표 수집 토큰 Secret 도구(#37): 가짜 kubectl·aws로만 시험한다. 클러스터·AWS 접근 없음."""
import base64
import json
import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/eks/prepare_metrics_tokens.py"
NAMES = ["dev/ureka-agent-metrics", "dev/ureka-auth-metrics", "dev/ureka-chat-metrics", "dev/ureka-content-metrics",
         "dev/ureka-recommend-metrics", "monitoring/ureka-metrics-tokens"]

# 상태를 폴더에 두는 가짜 kubectl. 받은 인자를 calls.log에 남겨 값이 인자로 새지 않는지 본다.
FAKE = textwrap.dedent('''\
    #!/usr/bin/env python3
    import base64, json, os, pathlib, sys
    home, argv = pathlib.Path(os.environ["FAKE_HOME"]), sys.argv[1:]
    with (home / "calls.log").open("a") as log:
        log.write(" ".join(argv) + "\\n")
    if argv[:2] == ["config", "current-context"]:
        print(os.environ.get("FAKE_CONTEXT", "ureka-eks")); sys.exit(0)
    if argv[:2] == ["config", "view"]:
        print(os.environ.get("FAKE_SERVER", "https://EXAMPLE.gr7.ap-northeast-2.eks.amazonaws.com")); sys.exit(0)
    assert argv[:2] == ["--context", "ureka-eks"], argv
    argv = argv[2:]
    if argv[:2] == ["get", "namespace"]:
        sys.exit(1 if argv[2] in os.environ.get("FAKE_MISSING_NS", "") else 0)
    def path(namespace, name):
        return home / f"{namespace}__{name}.json"
    if argv[0] == "create":
        doc = json.load(sys.stdin)
        name, namespace = doc["metadata"]["name"], doc["metadata"]["namespace"]
        if name == os.environ.get("FAKE_FAIL_ON"):
            sys.exit("Error from server (Forbidden): secrets is forbidden")
        if path(namespace, name).exists():
            sys.exit("Error from server (AlreadyExists)")
        data = {k: base64.b64encode(v.encode()).decode() for k, v in doc["stringData"].items()}
        path(namespace, name).write_text(json.dumps({"data": data})); sys.exit(0)
    namespace, verb, name = argv[1], argv[2], argv[4]
    if verb == "get" and path(namespace, name).exists():
        print(path(namespace, name).read_text())
    if verb == "delete":
        path(namespace, name).unlink(missing_ok=True)
''')

# 가짜 aws. 받은 인자를 aws.log에 남기고 정해 둔 접속 주소를 돌려준다.
FAKE_AWS = textwrap.dedent('''\
    #!/usr/bin/env python3
    import os, pathlib, sys
    with (pathlib.Path(os.environ["FAKE_HOME"]) / "aws.log").open("a") as log:
        log.write(" ".join(sys.argv[1:]) + "\\n")
    if os.environ.get("FAKE_AWS_FAIL"):
        sys.exit("An error occurred (ExpiredToken)")
    print(os.environ.get("FAKE_AWS_ENDPOINT", "https://EXAMPLE.gr7.ap-northeast-2.eks.amazonaws.com"))
''')


class PrepareMetricsTokensTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        for name, source in (("kubectl", FAKE), ("aws", FAKE_AWS)):
            fake = self.home / name
            fake.write_text(source)
            fake.chmod(0o755)

    def run_tool(self, *args, typed=None, **env):
        """typed를 주면 가짜 터미널에서 그 글자를 치고 Enter를 누른 것처럼 돌린다. 안 주면 터미널이 아니다."""
        stdin, master = subprocess.DEVNULL, None
        if typed is not None:
            master, stdin = pty.openpty()
            os.write(master, (typed + "\n").encode())
        try:
            result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, stdin=stdin,
                                    env={"PATH": f"{self.home}:{os.environ['PATH']}", "FAKE_HOME": str(self.home), **env})
        finally:
            if master is not None:
                os.close(master)
                os.close(stdin)
        return result.returncode, result.stdout + result.stderr

    def stored(self):
        return {p.stem.replace("__", "/"): json.loads(p.read_text())["data"] for p in self.home.glob("*.json")}

    def calls(self):
        log = self.home / "calls.log"
        return log.read_text() if log.exists() else ""

    def changed_anything(self):
        return any(f" {verb} " in f" {line} " for line in self.calls().splitlines() for verb in ("create", "delete"))

    def test_create_makes_six_matching_secrets_without_showing_values(self):
        code, output = self.run_tool("create")
        self.assertEqual(code, 0, output)
        stored = self.stored()
        self.assertEqual(sorted(stored), NAMES)
        auth = stored["dev/ureka-auth-metrics"]["METRICS_SCRAPE_TOKEN"]
        content = stored["dev/ureka-content-metrics"]["METRICS_SCRAPE_TOKEN"]
        chat = stored["dev/ureka-chat-metrics"]["CHAT_METRICS_TOKEN"]
        self.assertEqual(list(stored["dev/ureka-chat-metrics"]), ["CHAT_METRICS_TOKEN"])  # 업무용 토큰 키가 아니다
        recommend = stored["dev/ureka-recommend-metrics"]["RECOMMEND_METRICS_TOKEN"]
        self.assertEqual(list(stored["dev/ureka-recommend-metrics"]), ["RECOMMEND_METRICS_TOKEN"])
        agent = stored["dev/ureka-agent-metrics"]["AGENT_METRICS_TOKEN"]
        self.assertEqual(list(stored["dev/ureka-agent-metrics"]), ["AGENT_METRICS_TOKEN"])
        self.assertEqual(stored["monitoring/ureka-metrics-tokens"],
                         {"auth": auth, "content": content, "chat": chat, "recommend": recommend, "agent": agent})
        self.assertEqual(len({auth, content, chat, recommend, agent}), 5)
        self.assertGreaterEqual(len(base64.b64decode(chat)), 32)
        for encoded in (auth, content, chat, recommend, agent):  # 화면에도 kubectl 인자에도 값이 없다
            for text in (output, self.calls()):
                self.assertNotIn(encoded, text)
                self.assertNotIn(base64.b64decode(encoded).decode(), text)
        self.assertIn("준비됨", output)

    def test_wrong_context_stops_before_touching_the_cluster(self):
        code, output = self.run_tool("create", FAKE_CONTEXT="kind-ureka")
        self.assertNotEqual(code, 0)
        self.assertIn("context", output)
        self.assertEqual(self.calls().strip(), "config current-context")

    def test_context_name_pointing_at_non_eks_server_stops(self):
        code, output = self.run_tool("create", FAKE_SERVER="https://127.0.0.1:6443")
        self.assertNotEqual(code, 0)
        self.assertFalse(self.changed_anything())
        self.assertEqual(self.stored(), {})

    def test_other_eks_cluster_under_same_context_name_stops(self):
        # 별명도 ureka-eks, 주소 끝도 .eks.amazonaws.com 이지만 다른 클러스터다.
        code, output = self.run_tool("create", FAKE_SERVER="https://OTHER.gr7.ap-northeast-2.eks.amazonaws.com")
        self.assertNotEqual(code, 0)
        self.assertIn("주소", output)
        self.assertFalse(self.changed_anything())
        self.assertEqual(self.stored(), {})

    def test_endpoint_lookup_failure_stops(self):
        for env in ({"FAKE_AWS_FAIL": "1"}, {"FAKE_AWS_ENDPOINT": "None"}):
            code, output = self.run_tool("create", **env)
            self.assertNotEqual(code, 0)
            self.assertIn("읽지 못했습니다", output)
            self.assertFalse(self.changed_anything())
            self.assertEqual(self.stored(), {})

    def test_aws_is_only_asked_to_describe_the_cluster(self):
        self.run_tool("create", UREKA_OPS_PROFILE="ops")
        self.assertEqual((self.home / "aws.log").read_text().strip(),
                         "eks describe-cluster --name ureka-eks --region ap-northeast-2 "
                         "--query cluster.endpoint --output text --profile ops")

    def test_missing_namespace_stops_before_creating(self):
        code, output = self.run_tool("create", FAKE_MISSING_NS="monitoring")
        self.assertNotEqual(code, 0)
        self.assertIn("monitoring", output)
        self.assertEqual(self.stored(), {})

    def test_existing_secret_is_not_overwritten(self):
        self.run_tool("create")
        before = self.stored()
        (self.home / "calls.log").unlink()
        code, output = self.run_tool("create")
        self.assertNotEqual(code, 0)
        self.assertIn("이미 있습니다", output)
        self.assertEqual(self.stored(), before)
        self.assertFalse(self.changed_anything())

    def test_one_existing_secret_is_enough_to_stop(self):
        self.run_tool("create")
        for gone in ("dev__ureka-agent-metrics", "dev__ureka-auth-metrics", "dev__ureka-chat-metrics", "dev__ureka-recommend-metrics",
                     "monitoring__ureka-metrics-tokens"):
            (self.home / f"{gone}.json").unlink()
        before = self.stored()
        code, output = self.run_tool("create")
        self.assertNotEqual(code, 0)
        self.assertIn("dev/ureka-content-metrics", output)
        self.assertEqual(self.stored(), before)

    def test_recreate_replaces_all_six(self):
        self.run_tool("create")
        before = self.stored()
        code, output = self.run_tool("create", "--recreate", typed="ureka-eks")
        self.assertEqual(code, 0, output)
        after = self.stored()
        self.assertEqual(sorted(after), NAMES)
        for name in NAMES:
            self.assertNotEqual(after[name], before[name])

    def test_failure_midway_reports_what_was_made(self):
        code, output = self.run_tool("create", FAKE_FAIL_ON="ureka-metrics-tokens")
        self.assertNotEqual(code, 0)
        self.assertIn("만든 것: dev/ureka-auth-metrics, dev/ureka-content-metrics, dev/ureka-chat-metrics, "
                      "dev/ureka-recommend-metrics, dev/ureka-agent-metrics", output)
        self.assertIn("못 만든 것: monitoring/ureka-metrics-tokens", output)
        self.assertIn("--recreate", output)
        self.assertEqual(sorted(self.stored()), sorted(n for n in NAMES if not n.startswith("monitoring/")))

    def test_check_reads_only_and_reports_mismatch(self):
        code, output = self.run_tool("check")
        self.assertEqual(code, 0)
        self.assertIn("준비 안 됨", output)
        self.run_tool("create")
        path = self.home / "monitoring__ureka-metrics-tokens.json"
        doc = json.loads(path.read_text())
        doc["data"]["auth"] = base64.b64encode(b"other").decode()
        path.write_text(json.dumps(doc))
        (self.home / "calls.log").unlink()
        code, output = self.run_tool("check")
        self.assertIn("auth 값: 확인 안 됨", output)
        self.assertIn("content 값: 양쪽 같음", output)
        self.assertIn("준비 안 됨", output)
        self.assertFalse(self.changed_anything())

    def test_delete_removes_all_six_and_is_repeatable(self):
        self.run_tool("create")
        for _ in range(2):
            code, output = self.run_tool("delete", typed="ureka-eks")
            self.assertEqual(code, 0, output)
            self.assertEqual(self.stored(), {})

    def test_delete_and_recreate_stop_without_the_exact_cluster_name(self):
        self.run_tool("create")
        before = self.stored()
        (self.home / "calls.log").unlink()
        for action in (("delete",), ("create", "--recreate")):
            # None: 터미널이 아님, "": Enter만, 나머지: 다른 글자
            for typed in (None, "", "y", "ureka", "Ureka-EKS", "ureka-eks "):
                code, output = self.run_tool(*action, typed=typed)
                self.assertNotEqual(code, 0, (action, typed))
                self.assertIn("아무것도 지우지 않았습니다", output)
                for name in NAMES:  # 무엇을 지우는지 먼저 보여 준다
                    self.assertIn(name, output)
        self.assertEqual(self.stored(), before)
        self.assertFalse(self.changed_anything())

    def test_recreate_with_nothing_to_delete_does_not_ask(self):
        code, output = self.run_tool("create", "--recreate")
        self.assertEqual(code, 0, output)
        self.assertEqual(sorted(self.stored()), NAMES)

    def test_recreate_flag_only_with_create(self):
        code, _ = self.run_tool("delete", "--recreate")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.calls(), "")


if __name__ == "__main__":
    unittest.main()
