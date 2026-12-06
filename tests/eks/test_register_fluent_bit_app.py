"""Fluent Bit registration and its Application values; no AWS or cluster access."""
import importlib.util
from pathlib import Path
import re
import shutil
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


def lua_script():
    """Application 파일 안의 mask_client_ip.lua 본문."""
    body = TEXT.split("          mask_client_ip.lua: |\n", 1)[1].split("        config:\n", 1)[0]
    return "\n".join(l[12:] for l in body.splitlines())


def lua_runner():
    """줄 하나를 넣으면 바뀐 줄(안 바뀌면 None)을 돌려주는 함수. 실행기가 없으면 None."""
    try:
        import lupa
        runtime = lupa.LuaRuntime()
        runtime.execute(lua_script())
        table = runtime.eval("function(line) local c, _, r = mask_client_ip('t', 0, {log=line}); "
                             "if c == 0 then return nil end return r.log end")
        return table
    except ImportError:
        pass
    binary = next((b for b in ("luajit", "lua", "lua5.1", "lua5.4") if shutil.which(b)), None)
    if not binary:
        return None

    def run(line):
        code = lua_script() + ("\nlocal c, _, r = mask_client_ip('t', 0, {log=io.read('*l')})\n"
                               "if c ~= 0 then io.write(r.log) end\n")
        out = subprocess.run([binary, "-e", code], input=line + "\n", capture_output=True, text=True, check=True)
        return out.stdout or None
    return run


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

    def test_only_successful_access_log_lines_are_dropped(self):
        # 본문에 헬스 체크 경로가 들어 있을 뿐인 줄, 실패한 헬스 체크 줄은 남아야 한다.
        drop = exclude_pattern()
        for line in ('에러: GET /healthz 처리 중 실패',
                     'ERROR:    Exception in ASGI application while handling GET /healthz HTTP/1.1',
                     '{"level":"ERROR","service":"ureka-content","message":"GET /readyz 처리 중 실패","status":500}',
                     'INFO:     10.0.1.5:43210 - "GET /readyz HTTP/1.1" 503 Service Unavailable',
                     '10.0.1.5 - - [02/Dec/2026:05:00:00 +0000] "GET /healthz HTTP/1.1" 500 0 "-" "kube-probe/1.33"',
                     '2026/12/02 05:00:00 [error] 7#7: *1 open() failed, request: "GET /healthz HTTP/1.1", host: "x"',
                     'INFO:     10.0.1.5:43210 - "POST /healthz HTTP/1.1" 405 Method Not Allowed',
                     'INFO:     10.0.1.5:43210 - "GET /api/chat/v1/search?next=GET /healthz HTTP/1.1" 200 OK'):
            self.assertIsNone(drop.search(line), line)
        for line in ('INFO:     10.0.1.5:43210 - "HEAD /healthz HTTP/1.1" 200 OK',
                     'INFO:     10.0.1.5:43210 - "GET /metrics?x=1 HTTP/1.1" 200 OK'):
            self.assertIsNotNone(drop.search(line), line)

    def test_image_is_pinned_by_digest(self):
        self.assertIn('        image:\n          repository: cr.fluentbit.io/fluent/fluent-bit\n'
                      '          tag: "5.1.3"\n          digest: sha256:', TEXT)
        self.assertEqual(len(re.findall(r"^ +digest: sha256:[0-9a-f]{64}$", TEXT, re.M)), 1)

    def test_client_ip_filter_runs_after_drop_and_before_kubernetes(self):
        self.assertEqual(setting("script"), "/fluent-bit/scripts/mask_client_ip.lua")
        self.assertEqual(setting("call"), "mask_client_ip")
        self.assertIn("        luaScripts:\n          mask_client_ip.lua: |\n", TEXT)
        order = [TEXT.index("Name grep"), TEXT.index("Name lua"), TEXT.index("Name kubernetes")]
        self.assertEqual(order, sorted(order))

    @unittest.skipUnless(lua_runner(), "lua 실행기가 없어 건너뜀(lua, luajit 또는 파이썬 lupa)")
    def test_client_ip_is_masked_and_path_and_status_stay(self):
        cases = {
            'INFO:     10.0.1.5:43210 - "POST /api/chat/v1/conversations HTTP/1.1" 200 OK':
                'INFO:     x.x.x.x - "POST /api/chat/v1/conversations HTTP/1.1" 200 OK',
            'INFO:     203.0.113.77:5 - "GET /api/recommend/v1/home?size=10 HTTP/1.1" 500 Internal Server Error':
                'INFO:     x.x.x.x - "GET /api/recommend/v1/home?size=10 HTTP/1.1" 500 Internal Server Error',
            'INFO:     2001:db8::1:43210 - "GET /api/chat/v1/x HTTP/1.1" 404 Not Found':
                'INFO:     x.x.x.x - "GET /api/chat/v1/x HTTP/1.1" 404 Not Found',
            # nginx(frontend): 맨 앞 접속 주소와 맨 뒤 X-Forwarded-For. 경로·상태 코드·User-Agent는 남는다.
            '10.0.1.5 - - [04/Dec/2026:05:00:00 +0000] "GET /api/content/v1/works?size=10 HTTP/1.1" 200 512 '
            '"https://ureka.example/home" "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)" "203.0.113.7"':
                'x.x.x.x - - [04/Dec/2026:05:00:00 +0000] "GET /api/content/v1/works?size=10 HTTP/1.1" 200 512 '
                '"https://ureka.example/home" "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)" "x.x.x.x"',
            '10.0.1.5 - - [04/Dec/2026:05:00:00 +0000] "POST /api/auth/v1/login HTTP/1.1" 401 87 "-" "curl/8.7.1" '
            '"203.0.113.7, 198.51.100.20, 10.0.0.3"':
                'x.x.x.x - - [04/Dec/2026:05:00:00 +0000] "POST /api/auth/v1/login HTTP/1.1" 401 87 "-" "curl/8.7.1" '
                '"x.x.x.x"',
            '10.0.1.5 - - [04/Dec/2026:05:00:00 +0000] "GET / HTTP/1.1" 200 1024 "-" "Mozilla/5.0" '
            '"2001:db8::7, 203.0.113.7"':
                'x.x.x.x - - [04/Dec/2026:05:00:00 +0000] "GET / HTTP/1.1" 200 1024 "-" "Mozilla/5.0" "x.x.x.x"',
            '10.0.1.5 - - [04/Dec/2026:05:00:00 +0000] "GET /healthz HTTP/1.1" 500 0 "-" "kube-probe/1.33" "-"':
                'x.x.x.x - - [04/Dec/2026:05:00:00 +0000] "GET /healthz HTTP/1.1" 500 0 "-" "kube-probe/1.33" "-"',
            '10.0.1.5 - admin [04/Dec/2026:05:00:00 +0000] "GET /a HTTP/1.1" 304 0 "-" "Mozilla/5.0"':
                'x.x.x.x - admin [04/Dec/2026:05:00:00 +0000] "GET /a HTTP/1.1" 304 0 "-" "Mozilla/5.0"',
            # 접근 로그 모양이 아니면 그대로
            '2026/12/04 05:00:00 [notice] 1#1: start worker processes': None,
            '/docker-entrypoint.sh: Configuration complete; ready for start up': None,
            '{"level":"INFO","service":"ureka-content","message":"호출 203.0.113.7 - - [x] \\"GET / HTTP/1.1\\""}': None,
            'INFO:     Application startup complete.': None,
            'ERROR:    upstream 10.0.1.5:8080 - "connection refused"': None,
            '{"level":"INFO","service":"ureka-auth","message":"요청 처리","status":401}': None,
        }
        for line, expected in cases.items():
            self.assertEqual(lua_runner()(line), expected, line)

    def test_json_fields_merged_without_labels(self):
        self.assertEqual(setting("Merge_Log"), "On")
        self.assertEqual(setting("Keep_Log"), "Off")
        self.assertEqual(setting("Labels"), "Off")
        self.assertEqual(setting("Annotations"), "Off")

    def test_stream_template_variables_are_separated_by_dot_or_comma(self):
        # "_"로 이으면 Fluent Bit이 "Could not parse log_stream_template"로 시작하지 못한다.
        template = re.search(r"^\s*log_stream_template (\S+)$", TEXT, re.M).group(1)
        variable = r"\$kubernetes\['[a-z_]+'\]"
        self.assertRegex(template, rf"^{variable}(?:[.,]{variable})*$")

    def test_container_cannot_write_or_escalate(self):
        for line in ("readOnlyRootFilesystem: true", "allowPrivilegeEscalation: false", "drop: [ALL]",
                     "- name: varlogcontainers\n            mountPath: /var/log/containers\n            readOnly: true\n",
                     "- name: varlogpods\n            mountPath: /var/log/pods\n            readOnly: true\n"):
            self.assertIn(line, TEXT)

    def test_only_container_log_folders_of_the_node_are_open(self):
        paths = re.findall(r"^ +path: (\S+)$", TEXT, re.M)
        self.assertEqual(paths, ["/var/log/containers", "/var/log/pods", "/var/fluent-bit/state"])
        self.assertNotIn("mountPath: /var/log\n", TEXT)


if __name__ == "__main__":
    unittest.main()
