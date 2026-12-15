#!/usr/bin/env python3
"""EKS 앱 지표 수집 토큰 Secret 6개를 클러스터 안에 만든다 (gitops#37, 방법 B). AWS는 읽기만 한다(대상 주소 확인).

  dev/ureka-auth-metrics            키 METRICS_SCRAPE_TOKEN   auth Pod가 읽는다
  dev/ureka-content-metrics         키 METRICS_SCRAPE_TOKEN   content Pod가 읽는다
  dev/ureka-chat-metrics            키 CHAT_METRICS_TOKEN     chat api Pod가 읽는다 (업무용 INTERNAL_SERVICE_TOKEN과 별개 값)
  dev/ureka-recommend-metrics       키 RECOMMEND_METRICS_TOKEN  recommend Pod가 읽는다 (업무용 토큰과 별개 값)
  dev/ureka-agent-metrics           키 AGENT_METRICS_TOKEN      agent Pod가 읽는다 (업무용 토큰과 별개 값)
  monitoring/ureka-metrics-tokens   키 auth, content, chat, recommend, agent   Prometheus가 읽는다 (위 다섯 값과 같다)

  check              읽기만 한다. Secret이 있는지, 양쪽 값이 같은지 보여 준다.
  create             여섯 다 없을 때만 만든다. 하나라도 있으면 아무것도 바꾸지 않고 멈춘다.
  create --recreate  여섯을 지우고 새 값으로 다시 만든다. 앱 Pod를 다시 띄워야 새 값을 읽는다.
  delete             여섯을 지운다 (되돌리기).
  지우는 두 경우(create --recreate, delete)는 지울 이름을 보여 주고, 터미널에서 클러스터 이름 ureka-eks를
  정확히 입력해야 진행한다. 빈 입력·다른 글자·터미널이 아니면 멈춘다.

시작할 때 kubeconfig의 서버 주소를 AWS가 알려 주는 ureka-eks 주소와 통째로 비교한다. 다르거나 못 읽으면 멈춘다.
토큰 값은 실행할 때 만들어 kubectl 표준 입력으로만 넘긴다. 화면·인자·환경 변수·파일에 남기지 않는다.
사용법과 이름의 근거: scripts/eks/README.md "앱 지표 수집 토큰".
"""
import argparse
import base64
import json
import os
import secrets
import subprocess
import sys

CONTEXT = "ureka-eks"
REGION = "ap-northeast-2"
SERVICES = ("auth", "content", "chat", "recommend", "agent")
APP_NS = "dev"
# 앱이 읽는 Secret 키. chat·recommend·agent는 자기 지표 전용 이름이고 업무용 토큰과 섞지 않는다.
APP_KEYS = {"auth": "METRICS_SCRAPE_TOKEN", "content": "METRICS_SCRAPE_TOKEN", "chat": "CHAT_METRICS_TOKEN",
            "recommend": "RECOMMEND_METRICS_TOKEN", "agent": "AGENT_METRICS_TOKEN"}
COLLECTOR = ("monitoring", "ureka-metrics-tokens")
TARGETS = [(APP_NS, f"ureka-{s}-metrics") for s in SERVICES] + [COLLECTOR]


def stop(message):
    sys.exit(f"[멈춤] {message}")


def kubectl(*args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, text=True, capture_output=True)


def cluster(*args, stdin=None):
    """대상 클러스터를 이름으로 고정해서 부른다."""
    return kubectl("--context", CONTEXT, *args, stdin=stdin)


def approved_endpoint():
    """AWS가 알려 주는 ureka-eks의 진짜 접속 주소. 읽기 전용 조회다. 못 읽으면 빈 문자열."""
    command = ["aws", "eks", "describe-cluster", "--name", CONTEXT, "--region", REGION,
               "--query", "cluster.endpoint", "--output", "text"]
    if os.environ.get("UREKA_OPS_PROFILE"):
        command += ["--profile", os.environ["UREKA_OPS_PROFILE"]]
    try:
        result = subprocess.run(command, text=True, capture_output=True, env=dict(os.environ, AWS_PAGER=""))
    except OSError:
        return ""
    endpoint = result.stdout.strip()
    return endpoint if result.returncode == 0 and endpoint.startswith("https://") else ""


def check_target():
    current = kubectl("config", "current-context").stdout.strip()
    if current != CONTEXT:
        stop(f"현재 context가 {CONTEXT}가 아닙니다 (지금: {current or '없음'}). 아무것도 바꾸지 않았습니다.")
    server = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}").stdout.strip()
    endpoint = approved_endpoint()
    if not endpoint:
        stop(f"AWS에서 {CONTEXT}의 접속 주소를 읽지 못했습니다(로그인·권한·클러스터 없음). 아무것도 바꾸지 않았습니다.")
    if server != endpoint:  # 이름·주소 끝이 아니라 주소 전체를 비교한다
        stop(f"{CONTEXT} context의 서버 주소가 AWS의 {CONTEXT} 접속 주소와 다릅니다. 아무것도 바꾸지 않았습니다.")
    for namespace in (APP_NS, COLLECTOR[0]):
        if cluster("get", "namespace", namespace, "-o", "name").returncode:
            stop(f"네임스페이스 {namespace}를 찾지 못했습니다(없거나 조회 실패). 아무것도 바꾸지 않았습니다.")


def read(namespace, name):
    """Secret의 data(base64 그대로)를 돌려준다. 없으면 None. 값은 출력하지 않는다."""
    result = cluster("-n", namespace, "get", "secret", name, "--ignore-not-found", "-o", "json")
    if result.returncode:
        stop(f"{namespace}/{name} 조회 실패(권한·연결). 없음으로 보지 않습니다.")
    return json.loads(result.stdout).get("data", {}) if result.stdout.strip() else None


def show_state():
    """상태를 출력하고, 모두 다 있고 값이 서로 같으면 True."""
    found = {target: read(*target) for target in TARGETS}
    for (namespace, name), data in found.items():
        print(f"  {namespace}/{name}: {'있음' if data is not None else '없음'}")
    ok = all(data is not None for data in found.values())
    for service in SERVICES:
        app = (found[(APP_NS, f"ureka-{service}-metrics")] or {}).get(APP_KEYS[service])
        collector = (found[COLLECTOR] or {}).get(service)
        same = bool(app) and app == collector
        print(f"  {service} 값: {'양쪽 같음' if same else '확인 안 됨(없거나 서로 다름)'}")
        ok = ok and same
    return ok


def create_secret(namespace, name, values):
    """만들면 None, 실패하면 오류 문구를 돌려준다."""
    manifest = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": {"name": name, "namespace": namespace,
                             "labels": {"app.kubernetes.io/managed-by": "prepare-metrics-tokens"}},
                "stringData": values}
    # apply가 아니라 create다. apply는 값을 last-applied 주석에 한 번 더 남긴다.
    result = cluster("create", "-f", "-", stdin=json.dumps(manifest))
    if result.returncode == 0:
        return None
    hidden = [v for value in values.values() for v in (value, base64.b64encode(value.encode()).decode())]
    error = result.stderr.strip() or "kubectl 실패"
    return "(오류 문구에 값이 섞여 있어 숨김)" if any(v in error for v in hidden) else error


def confirm_delete(names):
    """지울 것을 보여 주고, 클러스터 이름을 정확히 쳐야만 돌아온다. 우회 옵션은 없다."""
    print("  지울 Secret:")
    for name in names:
        print(f"    {name}")
    if not sys.stdin.isatty():
        stop("지우기는 터미널에서 직접 확인해야 합니다(입력을 받을 수 없음). 아무것도 지우지 않았습니다.")
    try:
        typed = input(f"  지우려면 클러스터 이름 {CONTEXT} 를 입력하세요: ")
    except EOFError:
        typed = ""
    if typed != CONTEXT:
        stop("입력이 클러스터 이름과 다릅니다. 아무것도 지우지 않았습니다.")


def delete_all():
    for namespace, name in TARGETS:
        if cluster("-n", namespace, "delete", "secret", name, "--ignore-not-found").returncode:
            stop(f"{namespace}/{name} 삭제 실패. `check`로 남은 것을 확인하세요.")
        print(f"  [지움] {namespace}/{name}")


def create(recreate):
    existing = [f"{ns}/{name}" for ns, name in TARGETS if read(ns, name) is not None]
    if existing and not recreate:
        stop("이미 있습니다: " + ", ".join(existing) + ". 덮어쓰지 않았습니다. "
             "새 값으로 다시 만들려면 `create --recreate`를 쓰세요(앱 Pod 재시작 필요).")
    if existing:
        confirm_delete(existing)
        delete_all()
    tokens = {service: secrets.token_urlsafe(32) for service in SERVICES}  # 서비스마다 다른 값
    plan = [(APP_NS, f"ureka-{s}-metrics", {APP_KEYS[s]: tokens[s]}) for s in SERVICES] + [(*COLLECTOR, tokens)]
    for done, (namespace, name, values) in enumerate(plan):
        error = create_secret(namespace, name, values)
        if error:
            print(f"  [실패] {namespace}/{name}: {error}")
            print("  만든 것: " + (", ".join(f"{ns}/{n}" for ns, n, _ in plan[:done]) or "없음"))
            print("  못 만든 것: " + ", ".join(f"{ns}/{n}" for ns, n, _ in plan[done:]))
            stop("값이 메모리에만 있어 이어서 만들 수 없습니다. 원인을 고친 뒤 `create --recreate`로 여섯을 다시 만드세요.")
        print(f"  [만듦] {namespace}/{name}")


def main():
    parser = argparse.ArgumentParser(description="EKS 앱 지표 수집 토큰 Secret 6개 (값은 출력하지 않음)")
    parser.add_argument("action", choices=("check", "create", "delete"))
    parser.add_argument("--recreate", action="store_true", help="create에서만: 있는 Secret을 지우고 새 값으로 만든다")
    args = parser.parse_args()
    if args.recreate and args.action != "create":
        stop("--recreate는 create에서만 씁니다.")
    check_target()
    if args.action == "delete":
        confirm_delete([f"{ns}/{name}" for ns, name in TARGETS])
        delete_all()
    elif args.action == "create":
        create(args.recreate)
    ready = show_state()
    if args.action == "create" and not ready:
        stop("만든 뒤 확인에서 값이 맞지 않습니다.")
    print("[끝] " + ("준비됨" if ready else "준비 안 됨") + " (비밀값은 출력하지 않았습니다)")


if __name__ == "__main__":
    main()
