#!/usr/bin/env python3
"""EKS 앱 지표 수집 토큰 Secret 3개를 클러스터 안에 만든다 (gitops#37, 방법 B). AWS는 건드리지 않는다.

  dev/ureka-auth-metrics            키 METRICS_SCRAPE_TOKEN   auth Pod가 읽는다
  dev/ureka-content-metrics         키 METRICS_SCRAPE_TOKEN   content Pod가 읽는다
  monitoring/ureka-metrics-tokens   키 auth, content          Prometheus가 읽는다 (위 두 값과 같다)

  check              읽기만 한다. Secret이 있는지, 양쪽 값이 같은지 보여 준다.
  create             셋 다 없을 때만 만든다. 하나라도 있으면 아무것도 바꾸지 않고 멈춘다.
  create --recreate  셋을 지우고 새 값으로 다시 만든다. 앱 Pod를 다시 띄워야 새 값을 읽는다.
  delete             셋을 지운다 (되돌리기).

토큰 값은 실행할 때 만들어 kubectl 표준 입력으로만 넘긴다. 화면·인자·환경 변수·파일에 남기지 않는다.
사용법과 이름의 근거: scripts/eks/README.md "앱 지표 수집 토큰".
"""
import argparse
import base64
import json
import secrets
import subprocess
import sys

CONTEXT = "ureka-eks"
SERVICES = ("auth", "content")
APP_NS, APP_KEY = "dev", "METRICS_SCRAPE_TOKEN"
COLLECTOR = ("monitoring", "ureka-metrics-tokens")
TARGETS = [(APP_NS, f"ureka-{s}-metrics") for s in SERVICES] + [COLLECTOR]


def stop(message):
    sys.exit(f"[멈춤] {message}")


def kubectl(*args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, text=True, capture_output=True)


def cluster(*args, stdin=None):
    """대상 클러스터를 이름으로 고정해서 부른다."""
    return kubectl("--context", CONTEXT, *args, stdin=stdin)


def check_target():
    current = kubectl("config", "current-context").stdout.strip()
    if current != CONTEXT:
        stop(f"현재 context가 {CONTEXT}가 아닙니다 (지금: {current or '없음'}). 아무것도 바꾸지 않았습니다.")
    server = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}").stdout
    if not server.strip().endswith(".eks.amazonaws.com"):
        stop(f"{CONTEXT} context가 EKS 주소를 가리키지 않습니다. 아무것도 바꾸지 않았습니다.")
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
    """상태를 출력하고, 셋이 다 있고 값이 서로 같으면 True."""
    found = {target: read(*target) for target in TARGETS}
    for (namespace, name), data in found.items():
        print(f"  {namespace}/{name}: {'있음' if data is not None else '없음'}")
    ok = all(data is not None for data in found.values())
    for service in SERVICES:
        app = (found[(APP_NS, f"ureka-{service}-metrics")] or {}).get(APP_KEY)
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
        delete_all()
    tokens = {service: secrets.token_urlsafe(32) for service in SERVICES}  # 서비스마다 다른 값
    plan = [(APP_NS, f"ureka-{s}-metrics", {APP_KEY: tokens[s]}) for s in SERVICES] + [(*COLLECTOR, tokens)]
    for done, (namespace, name, values) in enumerate(plan):
        error = create_secret(namespace, name, values)
        if error:
            print(f"  [실패] {namespace}/{name}: {error}")
            print("  만든 것: " + (", ".join(f"{ns}/{n}" for ns, n, _ in plan[:done]) or "없음"))
            print("  못 만든 것: " + ", ".join(f"{ns}/{n}" for ns, n, _ in plan[done:]))
            stop("값이 메모리에만 있어 이어서 만들 수 없습니다. 원인을 고친 뒤 `create --recreate`로 셋을 다시 만드세요.")
        print(f"  [만듦] {namespace}/{name}")


def main():
    parser = argparse.ArgumentParser(description="EKS 앱 지표 수집 토큰 Secret 3개 (값은 출력하지 않음)")
    parser.add_argument("action", choices=("check", "create", "delete"))
    parser.add_argument("--recreate", action="store_true", help="create에서만: 있는 Secret을 지우고 새 값으로 만든다")
    args = parser.parse_args()
    if args.recreate and args.action != "create":
        stop("--recreate는 create에서만 씁니다.")
    check_target()
    if args.action == "delete":
        delete_all()
    elif args.action == "create":
        create(args.recreate)
    ready = show_state()
    if args.action == "create" and not ready:
        stop("만든 뒤 확인에서 값이 맞지 않습니다.")
    print("[끝] " + ("준비됨" if ready else "준비 안 됨") + " (비밀값은 출력하지 않았습니다)")


if __name__ == "__main__":
    main()
