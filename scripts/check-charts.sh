#!/usr/bin/env bash
# environments/*/ureka-*.yaml 각각으로 charts/ureka-backend를 lint·렌더링한다(kind 등 한 겹 values).
# 두 겹 values(environments/base + environments/{ec2,eks}/<환경>)는 겹쳐서 렌더링하고, 레지스트리 주입 없이는 실패하는지도 본다.
# root 앱 차트(argocd/{ec2,eks}/apps)가 만드는 Application이 가리키는 values 파일이 모두 있는지 본다.
# EKS(#43)는 tests/eksapps/check_eks_apps.py로 AppProject 범위·동기화·prod/dev 분리·Quota를 더 본다.
# worker values는 본 서비스 values와 image·env가 같은지 비교한다(yq).
# environments/*/data(kustomize: DB·Redis)도 렌더링한다. 이미지가 digest(sha256)로 고정됐는지 모두 확인한다.
# CI(Helm 워크플로)와 로컬에서 같이 쓴다.
set -euo pipefail
cd "$(dirname "$0")/.."

helm version --short
status=0
for values in environments/*/ureka-*.yaml; do
  # base는 혼자 쓰지 않는다(아래 두 겹 검사에서 환경 values와 겹쳐 본다).
  case "$values" in environments/base/*) continue ;; esac
  echo "== ${values}"
  helm lint charts/ureka-backend -f "$values" --strict >/dev/null || { echo "::error file=${values}::helm lint 실패"; status=1; continue; }
  rendered="$(helm template check charts/ureka-backend -f "$values")" || { echo "::error file=${values}::렌더링 실패"; status=1; continue; }
  # 마이그레이션 Job이 있으면 image 줄이 여러 개다. 모두 확인한다.
  while read -r image; do
    if ! [[ "$image" =~ @sha256:[0-9a-f]{64}$ ]]; then
      echo "::error file=${values}::이미지가 digest로 고정되지 않았다: ${image}"
      status=1
    fi
    echo "image: ${image}"
  done < <(printf '%s\n' "$rendered" | sed -n 's/^ *image: *//p' | sort -u)
done
# 같은 이미지로 띄우는 worker(ureka-<서비스>-worker.yaml)는 본 서비스 values와 image·env가 같아야 한다.
for worker in environments/*/ureka-*-worker.yaml environments/ec2/*/ureka-*-worker.yaml environments/eks/*/ureka-*-worker.yaml; do
  [ -f "$worker" ] || continue
  base="${worker%-worker.yaml}.yaml"
  echo "== ${worker} ↔ ${base} (image·env 비교)"
  for key in .image .env .envOverrides; do
    if [ "$(yq -o=json "$key" "$worker")" != "$(yq -o=json "$key" "$base")" ]; then
      echo "::error file=${worker}::${key}가 ${base}와 다르다"
      status=1
    fi
  done
done
for dir in environments/*/data environments/ec2/*/data environments/eks/*/data; do
  [ -f "${dir}/kustomization.yaml" ] || continue
  echo "== ${dir} (kustomize)"
  rendered="$(kubectl kustomize "$dir")" || { echo "::error file=${dir}::kustomize 렌더링 실패"; status=1; continue; }
  while read -r image; do
    if ! [[ "$image" =~ @sha256:[0-9a-f]{64}$ ]]; then
      echo "::error file=${dir}::이미지가 digest로 고정되지 않았다: ${image}"
      status=1
    fi
    echo "image: ${image}"
  done < <(printf '%s\n' "$rendered" | sed -n 's/^ *image: *//p' | sort -u)
  # ExternalName(EC2: Service postgres → RDS)은 실제 RDS 엔드포인트여야 한다(자리표시·다른 주소면 실패).
  while read -r ext; do
    [ -n "$ext" ] || continue
    if ! [[ "$ext" =~ ^[a-z0-9-]+\.[a-z0-9]+\.[a-z0-9-]+\.rds\.amazonaws\.com$ ]]; then
      echo "::error file=${dir}::ExternalName이 RDS 엔드포인트가 아니다(apply 뒤 terraform output -raw endpoint로 채운다): ${ext}"
      status=1
    fi
    echo "externalName: ${ext}"
  done < <(printf '%s\n' "$rendered" | yq ea 'select(.kind == "Service" and .spec.type == "ExternalName") | .spec.externalName' - | grep -v '^---$' || true)
  # EC2·EKS data에는 PostgreSQL을 클러스터 안에 띄우는 StatefulSet·PostSync 계정 Job이 없어야 한다(마스터 비밀번호 상시 보관 방지).
  case "$dir" in environments/ec2/*|environments/eks/*)
    if printf '%s\n' "$rendered" | yq ea 'select(.kind == "StatefulSet" or .kind == "Job") | .metadata.name' - | grep -qv '^---$'; then
      echo "::error file=${dir}::EC2·EKS data에 StatefulSet·Job이 있다(RDS 계정 Job은 bootstrap 스크립트만 만든다)"
      status=1
    fi ;;
  esac
done
# 두 겹 values: base → environments/{ec2,eks}/<환경>. 시험용 레지스트리(예시 계정 ID)를 넣어 렌더링한다.
test_registry=123456789012.dkr.ecr.ap-northeast-2.amazonaws.com
for envdir in environments/ec2/*/ environments/eks/*/; do
  envdir="${envdir%/}"
  ls "$envdir"/ureka-*.yaml >/dev/null 2>&1 || continue
  # 환경마다 base의 서비스가 모두 있고, base에 없는 서비스는 없어야 한다.
  for b in environments/base/ureka-*.yaml; do
    # agent는 EKS dev·prod에만 배포한다(argocd/eks/apps/values.yaml services[].envs와 같아야 한다).
    if [ "$(basename "$b")" = ureka-agent.yaml ] && [ "$envdir" != environments/eks/dev ] && [ "$envdir" != environments/eks/prod ]; then continue; fi
    [ -f "${envdir}/$(basename "$b")" ] || { echo "::error file=${b}::${envdir}에 같은 이름 values가 없다"; status=1; }
  done
  for values in "$envdir"/ureka-*.yaml; do
    base="environments/base/$(basename "$values")"
    echo "== ${base} + ${values}"
    [ -f "$base" ] || { echo "::error file=${values}::${base}가 없다"; status=1; continue; }
    layered=(-f "$base" -f "$values")
    if helm template check charts/ureka-backend "${layered[@]}" >/dev/null 2>&1; then
      echo "::error file=${values}::레지스트리 주입 없이 렌더링됐다(image.requireRegistry=true여야 한다)"; status=1
    fi
    helm lint charts/ureka-backend "${layered[@]}" --set "image.registry=${test_registry}" --strict >/dev/null ||
      { echo "::error file=${values}::helm lint 실패"; status=1; continue; }
    rendered="$(helm template check charts/ureka-backend "${layered[@]}" --set "image.registry=${test_registry}")" ||
      { echo "::error file=${values}::렌더링 실패"; status=1; continue; }
    while read -r image; do
      if ! [[ "$image" =~ ^${test_registry//./\\.}/ureka/[a-z-]+(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$ ]]; then
        echo "::error file=${values}::이미지가 주입한 레지스트리 + digest가 아니다: ${image}"
        status=1
      fi
      echo "image: ${image}"
    done < <(printf '%s\n' "$rendered" | sed -n 's/^ *image: *//p' | sort -u)
  done
done

# root 앱 차트: 레지스트리 없이는 실패, 넣으면 Application이 가리키는 values·경로가 모두 있어야 한다.
for apps in argocd/ec2/apps argocd/eks/apps; do
  echo "== ${apps}"
  if helm template root "$apps" >/dev/null 2>&1; then
    echo "::error file=${apps}::ecrRegistry 없이 렌더링됐다"; status=1
  fi
  helm lint "$apps" --strict --set "ecrRegistry=${test_registry}" >/dev/null || { echo "::error file=${apps}::helm lint 실패"; status=1; continue; }
  rendered="$(helm template root "$apps" --set "ecrRegistry=${test_registry}")" || { echo "::error file=${apps}::렌더링 실패"; status=1; continue; }
  while read -r ref; do
    [ -e "$ref" ] || { echo "::error file=${apps}::없는 경로를 가리킨다: ${ref}"; status=1; }
  done < <(printf '%s\n' "$rendered" | yq ea '.spec.sources[]?.helm.valueFiles[], .spec.source.path // ""' - |
    grep -v -e '^---$' -e '^$' | sed 's#^\.\./\.\./##' | sort -u)
  echo "applications: $(printf '%s\n' "$rendered" | yq ea '[.metadata.name] | join(" ")' -)"
done
# chat 전달 방식(gitops#53, docs#117): api와 worker는 같은 모드여야 하고, sqs면 root 앱이 둘 다에 큐 주소·IRSA 역할을 넣어야 한다(반대로 db면 넣지 않는다).
chat_mode() { # 환경 values 폴더, 릴리스(chat|chat-worker)
  helm template "$2" charts/ureka-backend -f "environments/base/ureka-$2.yaml" -f "$1/ureka-$2.yaml" --set "image.registry=${test_registry}" |
    yq ea 'select(.kind == "Deployment") | .spec.template.spec.containers[0].env[] | select(.name == "CHAT_WORKER_MODE") | .value' -
}
chat_params() { # 환경 이름, 릴리스 → root 앱이 그 릴리스에 넣는 sqs 관련 파라미터 이름(정렬)
  helm template root argocd/eks/apps --set "ecrRegistry=${test_registry}" |
    yq ea "select(.metadata.name == \"ureka-chat-eks-${1}\") | .spec.sources[] | select(.helm.releaseName == \"${2}\") | .helm.parameters[].name" - |
    grep -E '^(envOverrides\.CHAT_SQS_QUEUE_URL|serviceAccount\.)' | sort | paste -sd, - || true
}
for envdir in environments/eks/*/; do
  envdir="${envdir%/}"; env="$(basename "$envdir")"
  if [ -f "${envdir}/ureka-chat.yaml" ] || [ -f "${envdir}/ureka-chat-worker.yaml" ]; then
    { [ -f "${envdir}/ureka-chat.yaml" ] && [ -f "${envdir}/ureka-chat-worker.yaml" ]; } ||
      { echo "::error file=${envdir}::chat 또는 chat-worker values 한쪽이 없다(모드 일치를 확인할 수 없다)"; status=1; continue; }
  else
    continue
  fi
  echo "== chat 전달 방식 (${env})"
  api_mode="$(chat_mode "$envdir" chat)"; worker_mode="$(chat_mode "$envdir" chat-worker)"
  if [ "$api_mode" != "$worker_mode" ] || ! [[ "$api_mode" =~ ^(db|sqs)$ ]]; then
    echo "::error file=${envdir}::chat api(${api_mode:-없음})와 worker(${worker_mode:-없음})의 CHAT_WORKER_MODE가 다르거나 db·sqs가 아니다"; status=1
  fi
  # SQS는 dev 전용이다(prod는 DB 방식 유지).
  if [ "$env" != dev ] && [ "$api_mode" = sqs ]; then
    echo "::error file=${envdir}::SQS 모드는 dev에서만 쓴다(${env}의 CHAT_WORKER_MODE가 sqs)"; status=1
  fi
  want=""; [ "$api_mode" = sqs ] && want="envOverrides.CHAT_SQS_QUEUE_URL,serviceAccount.create,serviceAccount.roleArn"
  # dev는 DB·SQS 비교를 위해 잠깐 db로 바꿀 때 root 앱의 큐 설정을 남긴다(db 모드에서는 큐를 열지 않는다. 계정을 지웠다 만들지 않는다).
  if [ "$env" = dev ] && [ "$api_mode" = db ] && [ "$(chat_params dev chat)" != "" ]; then
    want="envOverrides.CHAT_SQS_QUEUE_URL,serviceAccount.create,serviceAccount.roleArn"
  fi
  for release in chat chat-worker; do
    got="$(chat_params "$env" "$release")"
    [ "$got" = "$want" ] || { echo "::error file=${envdir}::${release}: 모드 ${api_mode}인데 root 앱 sqs 파라미터가 맞지 않다(기대 '${want}', 실제 '${got}'; argocd/eks/apps/values.yaml chatSqs 확인)"; status=1; }
  done
  echo "mode: ${api_mode}"
done

# root 앱 파일(Git)은 레지스트리 빈칸이어야 한다(등록 도구가 메모리에서만 채운다).
for root in argocd/ec2/root-app.yaml argocd/eks/root-app.yaml; do
  [ "$(yq '.spec.source.helm.parameters[] | select(.name == "ecrRegistry") | .value' "$root")" = "" ] ||
    { echo "::error file=${root}::ecrRegistry 값이 Git에 있다"; status=1; }
done

# EKS(#43): 렌더링 결과를 모아 정책 검사(AppProject·동기화·prod/dev 분리·Quota)와 검사기 자체 시험(망가뜨린 입력은 실패)을 돌린다.
echo "== EKS 앱 구성 검사"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
to_jsonl() { yq ea -o=json -I=0 'select(. != null)' -; }
helm template root argocd/eks/apps --set "ecrRegistry=${test_registry}" | to_jsonl > "$work/apps.jsonl"
root_render="$(helm template root argocd/eks/apps --set "ecrRegistry=${test_registry}")"
app_params() { # 네임스페이스, 릴리스 → root 앱이 그 릴리스에 넣는 helm 파라미터를 --set 인자로(프로젝트 허용 범위 대조가 실제 배포 자원을 보게 한다)
  printf '%s\n' "$root_render" |
    yq ea -r "select(.kind == \"Application\" and .spec.destination.namespace == \"${1}\") | .spec.sources[] | select(.helm.releaseName == \"${2}\") | .helm.parameters[] | .name + \"=\" + .value" -
}
render_services() { # 환경 values 폴더, 네임스페이스, [root 앱 파라미터 반영 여부]
  for base in environments/base/ureka-*.yaml; do
    file="$(basename "$base")"
    [ -f "$1/${file}" ] || continue
    set_args=(--set "image.registry=${test_registry}")
    if [ "${3:-}" = root-params ]; then
      set_args=()
      while IFS= read -r param; do [ -n "$param" ] && set_args+=(--set "$param"); done < <(release="${file%.yaml}"; app_params "$2" "${release#ureka-}")
    fi
    helm template "${file%.yaml}" charts/ureka-backend -n "$2" -f "$base" -f "$1/${file}" ${set_args[@]+"${set_args[@]}"}
  done | to_jsonl
}
render_services environments/ec2/dev dev > "$work/ec2-svc.jsonl"
for env in dev prod; do
  render_services "environments/eks/${env}" "$env" root-params > "$work/${env}-svc.jsonl"
  kubectl kustomize "environments/eks/${env}/data" | to_jsonl > "$work/${env}-data.jsonl"
  if [ -d "environments/eks/${env}/namespace" ]; then
    kubectl kustomize "environments/eks/${env}/namespace" | to_jsonl > "$work/${env}-namespace.jsonl"
  fi
done
python3 tests/eksapps/check_eks_apps.py "$work" || status=1
UREKA_EKS_APPS_WORKDIR="$work" python3 -m unittest discover -s tests/eksapps -p 'test_*.py' || status=1
exit "$status"
