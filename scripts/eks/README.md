# EKS 공통 운영 도구 (#42)

특정 PC·worktree 이름에 의존하지 않는다. 저장소를 내려받고 아래 준비를 한 운영 담당자가
직접 실행한다. Python 3.10 이상(표준 라이브러리만), Git, AWS CLI v2, 저장소가 요구하는
Terraform 버전이 필요하다. `--help`와 안전 시험은 AWS에 연결하지 않는다.

## 준비

1. AWS SSO로 로그인한다. 지정 계정의 EKS 생성·삭제, IAM, EC2/VPC, 로그 관리 및
   Terraform S3 상태 읽기·쓰기/잠금 권한이 필요하다. 읽기 전용 권한으로 apply할 수 없다.
2. `infra/environments/eks/{backend.hcl,terraform.tfvars}`를 각 예제에서 준비한다.
   실제 버킷·계정·역할 ARN·현재 공인 IPv4 /32는 운영 담당자가 비공개 파일에 입력한다.
   상태 key는 `eks/terraform.tfstate`로 다른 스택과 분리한다. 계정 허용 목록은 승인 계정 하나로 한다.
3. 서울의 EKS 버전·애드온·AMI를 조회하고 고정한다. 조회 방법은 `docs/eks.md`를 따른다.
4. network의 `route=[]` 소유권 변경을 검토한다. network plan에 교체가 없어야 한다.
   변경이 필요하면 PR 병합 후 담당자가 network부터 적용한다. 이 도구는 EKS 스택만 관리한다.
5. 저장소 루트에서 아래 명령을 실행한다. 다른 PC에서는 같은 원격 상태 저장소를 사용하되,
   본인 SSO 역할·허용 IP를 별도 승인받아 준비한다. 동시에 운영하지 않는다.

아래 환경 변수는 본인의 승인된 값으로 로컬에서 준비한다. 계정 ID·ARN·IP·버킷 이름과
`.local/`의 로그·검토 기록은 공개 게시하거나 커밋하지 않는다.

```sh
export UREKA_OPS_PROFILE=ureka-admin
# 승인 계정 ID를 화면에 표시하지 않고 입력한다(bash/zsh).
read -r -s UREKA_EXPECTED_ACCOUNT_ID
export UREKA_EXPECTED_ACCOUNT_ID
```

`TF_VAR_*`, `TF_CLI_ARGS*`, `TF_DATA_DIR`, `TF_PLUGIN_CACHE_DIR`는 해제한다.
다른 초기화 폴더·provider 캐시를 우회 사용하지 않도록 값이 있으면 실행을 거부한다.
default workspace·서울 리전만 지원한다.
정적 AWS 자격 환경 변수는 하위 명령에서 제거하고 명시한 프로필을 사용한다.

## 생성·변경 계획 (AWS 리소스 변경 없음)

```sh
python3 scripts/eks/operate.py plan \
  --profile "$UREKA_OPS_PROFILE" \
  --expected-account-id "$UREKA_EXPECTED_ACCOUNT_ID"
```

계정 조회 → backend 초기화 → validate → 저장 plan → 검사 순서다. 초기화는 S3 상태와
연결하며 backend 이전·workspace 생성은 하지 않는다. 생성 계획에 삭제·교체가 있으면 중단한다.
CA 증설 시험 중에는 EKS Terraform 작업을 동결한다. 기존 일반 그룹의 CA 모드(max 4) 크기 변경을
계획하는 경우 [CA 중지·배출·복구 절차](../../docs/eks-autoscaler.md)를 먼저 수행하고
plan과 apply 양쪽에 `--confirm-autoscaler-stopped`를 추가해야 한다(운영자 확인 선언, 자동 검증 아님).
일반 고정 3대 운영은 기존과 동일하다.
계획은 `.local/eks/review-…/`에 저장되고, 폴더 경로와 확인값이 출력된다.
`review.json`에는 계정·로그인 주체 ARN(SSO 세션 이름)이 포함되므로 공유하지 않는다.
그 폴더의 `plan.log`에서 자원별 변경·권한·비용을 직접 검토한다. 숫자 합계만 보고 승인하지 않는다.
오류는 `.local/eks/last-error.log`에 저장된다. 실패 로그도 비공개다.

## 검토한 계획 적용 (실제 AWS 변경)

PR 리뷰·병합 뒤 실행 코드가 최신 `origin/main`과 같은 상태에서 **새 plan을 만들고 검토**한다.
도구는 적용 직전에 main을 fetch하고 EKS 관련 코드가 같은지 확인한다.
작업 브랜치 이름이나 로컬 경로 자체는 제한하지 않으며, 커밋하지 않은 변경은 거부한다.

```sh
python3 scripts/eks/operate.py apply \
  --profile "$UREKA_OPS_PROFILE" \
  --expected-account-id "$UREKA_EXPECTED_ACCOUNT_ID" \
  --review-dir .local/eks/review-REPLACE \
  --confirm REPLACE_WITH_REVIEW_HASH
```

코드·비공개 설정·plan 해시·계정·로그인 주체·1시간 유효 시간을 검사한다.
`--confirm`은 plan 때 출력된 검토 확인값이다. 이 명령이 실제 apply 승인이다.
확인값은 실수를 막는 장치이며 인증 수단이 아니다. 실제 권한은 AWS SSO·IAM으로 통제한다.
plan 파일은 Terraform 자체의 상태 잠금·오래된 상태 검사도 거친다.
실행 결과는 같은 폴더의 `apply.log`에 실시간 기록하고, 화면에는 30초마다 진행 중임을 표시한다.
실패 원본은 같은 폴더의 `apply-error.log`에도 보존한다. 성공·실패와 관계없이 같은 plan 재사용을 막는다.
`result.json`에는 시작·종료 Unix 시각과 소요 초·Terraform 성공 여부를 기록한다(#67).
EKS 생성·삭제는 10~20분 이상 걸릴 수 있다. 완료 전에 임의로 중단하거나 같은 명령을
다시 실행하지 않는다. 상세 출력은 비공개 `apply.log`에서 로컬로 확인한다.
실패하면 상태·오류 로그를 확인한 후 새 plan을 만든다. 자동 재시도하지 않는다.

EKS 생성 뒤 data의 EKS 노드 SG 참조 추가·plan·apply는 기존 절차대로 별도 수행한다.
data plan에 RDS·SG 교체가 없는지 확인한다. 이 도구는 data를 자동으로 바꾸지 않는다.

## 상태 조회 (AWS 리소스 변경 없음)

```sh
python3 scripts/eks/operate.py status \
  --profile "$UREKA_OPS_PROFILE" \
  --expected-account-id "$UREKA_EXPECTED_ACCOUNT_ID"
```

AWS의 클러스터·관리형 노드 그룹 상태를 조회한다. 실제 Node/Pod Ready·애드온 동작은
`kubectl`로 별도 확인한다. 이 도구는 kubeconfig를 자동 변경하지 않는다.

## 삭제 계획과 적용 (삭제 적용은 실제 AWS 변경)

운영 문서대로 앱 자동 재생성을 멈추고 LB·PVC를 정리한다. data의 노드 SG 참조를
제거·적용한 뒤 진행한다. 보관할 데이터는 미리 백업한다.

```sh
python3 scripts/eks/operate.py destroy-plan \
  --profile "$UREKA_OPS_PROFILE" \
  --expected-account-id "$UREKA_EXPECTED_ACCOUNT_ID" \
  --confirm-cleanup ureka-eks
```

`--confirm-cleanup`은 실제 클러스터 이름으로, 앱·LB·PVC 정리를 직접 확인했다는 뜻이다.
도구는 노드 SG를 인바운드에서 참조하는 외부 SG가 남으면 거부한다(노드 자체·클러스터 SG 제외).
**LB·PVC·데이터 정리 자체를 자동으로 수행하거나 완료를 보증하지는 않는다.**
다만 이 클러스터 컨트롤러가 만든 ALB(`elbv2.k8s.aws/cluster` 태그)가 남아 있으면 destroy plan 전에 멈춘다([공개 입구](../../docs/eks-public.md)).
생성된 삭제 plan을 검토한 뒤 같은 `apply` 명령에 새 경로·확인값과
`--confirm-cleanup ureka-eks`를 추가한다. 적용 직전 같은 SG 참조를 다시 확인한다.

삭제 후 NAT·EIP·ENI·LB와 프로젝트 EBS 잔존을 직접 조회한다. 필요한 retained 볼륨을
무조건 지우지 않는다. Terraform이 소유하지 않는 자원까지 없어졌다고 가정하지 않는다.
network/data/shared 전체를 destroy하지 않는다. 이 도구는 EC2 켜기·끄기도 수행하지 않는다.

### 부분 적용 복구

outputs가 없거나 적용이 실패했으면 자동 삭제·재시도를 하지 않는다. `status`와 AWS 콘솔에서
클러스터·노드 그룹·NAT·EIP·SG 등 남은 자원을 확인하고, `terraform state list`로 이 스택이
관리하는 자원을 대조한다. 콘솔에 있지만 state에 없는 자원은 교차 검토 후 import·정리 방법을
정한다. 출력이 없다는 이유로 수동 삭제하지 않는다. 담당자와 상태를 확인한 뒤 새 plan을
검토하며, outputs가 없어 도구의 삭제 검사를 통과할 수 없으면 별도 검토한 수동 복구 절차를 따른다.

## EKS 비밀 연결 등록 (#63)

`register_secrets_app.py check|apply --env dev|prod`는 승인 계정 ID를 `argocd/eks/secrets-<env>-app.yaml`의 빈칸에
메모리에서 넣어 kubectl 표준 입력으로만 등록한다. 절차와 선행 조건은 [EKS 비밀값](../../docs/eks-secrets.md).

prod는 등록 전에 두 도구를 순서대로 쓴다(둘 다 `check`는 변경 없음, 실제 실행은 `--confirm-env prod`).
- `seed_prod_secrets.py check|create`: `ureka/eks/prod/app`을 새 값으로 한 번 만든다. 있으면 멈춘다.
- `bootstrap_prod_db.py check|apply`: 같은 RDS에 `<db>_prod` DB·계정을 만든다(임시 Secret·Job은 끝나면 지우고 확인).

## 앱 지표 수집 토큰 (#37)

`prepare_metrics_tokens.py`는 dev의 auth·content 지표(9091 포트)와 chat 지표(8080 `/internal/v1/metrics`), recommend 지표(8000 `/internal/v1/metrics`), agent 지표(8080 `/internal/v1/metrics`)를 Prometheus가 읽을 때 쓰는 토큰 Secret 6개를
클러스터 안에 만든다. AWS는 읽기만 한다(대상 주소 확인). 값은 실행할 때 만들고 화면·인자·파일에 남기지 않는다.
EKS를 다시 만들면 Secret도 사라지므로 켤 때마다 한 번 실행한다.

| Secret | 키 | 읽는 쪽 | 이름의 근거 |
|---|---|---|---|
| `dev/ureka-auth-metrics` | `METRICS_SCRAPE_TOKEN` | auth Pod | `charts/ureka-backend/templates/deployment.yaml`(`<name>-metrics`) |
| `dev/ureka-content-metrics` | `METRICS_SCRAPE_TOKEN` | content Pod | 같은 파일 |
| `dev/ureka-chat-metrics` | `CHAT_METRICS_TOKEN` | chat api Pod | `environments/base/ureka-chat.yaml`의 env(선택 참조). 업무용 `INTERNAL_SERVICE_TOKEN`과 다른 값·다른 Secret |
| `dev/ureka-recommend-metrics` | `RECOMMEND_METRICS_TOKEN` | recommend Pod | `environments/base/ureka-recommend.yaml`의 env(선택 참조, ureka-recommend#116). 업무용 토큰과 다른 값. 수집은 `recommendEnabled`를 켤 때부터 |
| `dev/ureka-agent-metrics` | `AGENT_METRICS_TOKEN` | agent Pod | `environments/base/ureka-agent.yaml`의 env(선택 참조). 업무용 토큰과 다른 값. 수집은 `agentEnabled`를 켤 때부터 |
| `monitoring/ureka-metrics-tokens` | `auth`, `content`, `chat`, `recommend`, `agent` | Prometheus | `environments/eks/observability/values.yaml`(`appMetrics.tokenSecret`), `charts/ureka-observability/templates/workloads.yaml`(키), `files/prometheus.yml`(auth·content는 `X-Internal-Token`, chat은 `Authorization: Bearer`) |

같은 서비스의 값은 양쪽이 같고, 다섯 서비스의 값은 서로 다르다. chat은 Prometheus가 `Authorization: Bearer`로 보낸다(ureka-chat#70 이미지부터 읽는다).

AWS SSO 로그인이 필요하다. 모든 동작은 시작할 때 kubeconfig의 서버 주소를 AWS가 알려 주는 `ureka-eks` 접속 주소
(`aws eks describe-cluster`, 서울, 읽기 전용)와 통째로 비교한다. 다르거나 조회가 실패하면 아무것도 바꾸지 않고 멈춘다.
프로필은 `UREKA_OPS_PROFILE`이 있으면 그것을, 없으면 AWS CLI 기본 설정을 쓴다. 승인 계정 ID까지 대조하지는 않는다.

```sh
# 1. 실행 전 확인 (읽기만). context·서버 주소가 ureka-eks가 아니거나 dev·monitoring 네임스페이스가 없으면 멈춘다.
python3 scripts/eks/prepare_metrics_tokens.py check
# 2. 실행. 여섯 중 하나라도 이미 있으면 아무것도 바꾸지 않고 멈춘다.
python3 scripts/eks/prepare_metrics_tokens.py create
# 3. 실행 후 확인. "준비됨"과 "auth 값: 양쪽 같음", "content 값: 양쪽 같음"이 나와야 한다.
python3 scripts/eks/prepare_metrics_tokens.py check
# 되돌리기 (여섯을 지운다). 지울 이름을 보여 주고 클러스터 이름 ureka-eks 입력을 기다린다.
python3 scripts/eks/prepare_metrics_tokens.py delete
```

- `delete`와, 지울 것이 있는 `create --recreate`는 터미널에서 `ureka-eks`를 정확히 입력해야 진행한다.
  빈 입력·다른 글자·터미널이 아닌 실행(파이프·자동화)은 아무것도 지우지 않고 멈춘다. 건너뛰는 옵션은 없다.

- `monitoring` 네임스페이스는 관측 앱을 처음 Sync할 때 생긴다. 그 전에는 2번이 멈춘다. 네임스페이스를 먼저 만들어 두거나(승인된 절차), 별도 승인을 받아 `appMetrics.enabled=false`로 앱 수집 전체를 끈 채 관측을 먼저 올린 뒤 Secret을 만든다. 일부 서비스(chat 등)의 수집만 끄는 것은 우회가 아니다: auth·content·recommend·agent 키 마운트가 남아 있어 Prometheus가 여전히 시작되지 않는다.
- **순서(기동 때 처음부터 6개로):** `create`(6개) → `check`("준비됨"과 서비스별 "양쪽 같음" 모두) → 그다음 관측 Sync. EKS는 chat 수집이 켜져 있어 collector의 chat 키가 필수다. recommend 수집(`recommendEnabled`)도 켜져 있어 recommend 키도 필수 마운트다. agent 수집(`agentEnabled`)을 켠 뒤에는 agent 키도 필수다.
- **새벽 기동(EKS를 새로 만든 뒤) 순서:** lifecycle UP에는 토큰 단계가 없다. 관측 앱은 수동 Sync라 자동으로 올라오지 않으며, 6개를 만들지 않고 관측을 Sync하면 Prometheus가 시작되지 않는다. ① 승인된 절차로 monitoring 네임스페이스 준비 → ② `check` → `create`(6개) → `check`(양쪽 값 일치) → ③ 토큰을 시작할 때 읽는 앱(auth·content·chat·recommend·agent)이 Secret 뒤에 뜨도록 한다. services 단계 전에 ①②를 끝내 두면 재시작이 필요 없고, 이미 뜬 앱 중 선택 참조인 chat·recommend·agent는 빈 값으로 떠 있으니 다시 띄운다(auth·content의 토큰은 필수 참조라 Secret이 없으면 Pod가 뜨지 못한다) → ④ 관측 Sync → 각 `up`이 1인지 확인한다.
- **구 도구로 3~5개만 만든 클러스터를 6개로 맞출 때:** `create`는 하나라도 있으면 멈춘다. `--recreate`는 기존 Secret까지 모두 지우고 **다섯 서비스의 토큰을 전부 새 값으로 만든다**(agent만 새로 만드는 것이 아니다). 그래서 agent뿐 아니라 auth·content·chat·recommend도 모두 다시 띄워야 하고, 그 전에는 새 collector와 옛 앱 토큰이 어긋나 수집이 401로 끊긴다. 회전하는 동안 기존 수집과 규칙 평가에 영향이 있다. `check`로 상태를 보고, 승인을 받아 `create --recreate`(auth·content Pod 재시작이 따른다. dev auth·content 카나리가 시작되면 스스로 판단하고, 요청이 적어 멈추면 사람이 승격한다) → `check` → auth·content·chat·recommend·agent Pod 재시작 → 관측 Sync 순서로 한다. **chat 수집을 켜는 PR(`chatEnabled: true`)을 Sync하기 전에 collector에 chat 키가 있고 양쪽 값이 같은지 먼저 확인한다.** 없으면 새 Prometheus Pod가 필수 볼륨(chat 키)을 마운트하지 못해 auth·content 수집과 규칙 평가까지 준비되지 않는다.
- **recommend 수집을 켜는 순서:** 토큰은 Pod가 뜰 때만 읽는다. `check`로 6개·양쪽 값 일치를 확인 → Secret보다 먼저 뜬 recommend Pod는 다시 띄운다(선택 참조라 빈 값으로 떠 있다) → 지표 주소가 있는 recommend 이미지가 반영됐는지 확인 → 관측 `appMetrics.recommendEnabled`와 `argocd/eks/apps`의 `networkPolicy.metrics.recommendEnabled`를 함께 켠다 → 관측 Sync → Prometheus에서 `up{job="ureka-recommend"}`가 1인지 확인. collector에 recommend 키가 없는데 켜면 새 Prometheus Pod가 마운트에 실패해 다른 수집·알림까지 멈춘다.
- **agent 수집(`agentEnabled`)** 도 같은 순서다. agent는 dev에만 있다. Secret보다 먼저 뜬 agent Pod는 다시 띄우고, 관측 Sync 뒤 `up{job="ureka-agent"}`가 1인지 확인한다. agent 지표는 Pod 메모리 값이라 Pod가 다시 뜨면 0부터 센다.
- **dev 전체 중단 알림(12/15 후속):** [감지 범위·계획 중단 silence·F1/F2/F4 재시험 절차](../../docs/eks-dev-availability-alerts.md). 정상 dev 워크로드를 확인한 뒤 관측 Sync하고, 계획 종료 때 관측 앱부터 내린다.
- 두 스위치는 각각 같은 8000 허용 정책을 만든다(합집합). 한쪽만 켜도 길이 열리므로, 끌 때는 둘 다 `false`인지 확인한다.
- chat Pod가 임시로 0개인 동안(#146)에는 chat 재시작 단계에서 replicas를 임의로 올리지 않는다. 승인된 이미지 승격 순서를 따른다.
- 재생성은 원자적이지 않다. 새 Pod가 잠깐 Secret 부재로 막힐 수 있다. 실패하면 만든 것과 못 만든 것을 `check`로 확인하고, 완료를 강제하지 않는다.
- 중간에 실패하면 만든 것과 못 만든 것을 보여 준다. 값은 메모리에만 있어서 이어서 만들 수 없다.
  원인을 고친 뒤 `create --recreate`로 여섯을 지우고 새 값으로 다시 만든다.
- 앱 지표를 켠 뒤에 `--recreate`나 `delete`를 쓰면, 떠 있는 Pod는 옛 값을 쥐고 있어 수집이 401로 끊긴다.
  `--recreate` 뒤에는 dev auth·content·chat·recommend·agent Pod를 다시 띄운다. `delete` 뒤에는 새 Pod가 Secret이 없어 뜨지 못하므로
  앱 지표 스위치를 먼저 끈다.
- Grafana 관리자 Secret(`ureka-grafana-admin`)은 이 도구가 만들지 않는다.

## 안전 시험

```sh
python3 -m unittest discover -s tests/eks -v
```

AWS 호출 없이 잘못된 계정·변경된 plan·미병합 코드·부분 실패 재실행·SG 참조 등 거부 경로를 검사한다.
실제 AWS 생성·삭제 검증은 별도다. 로컬 시험 통과를 실환경 검증으로 쓰지 않는다.

저장 plan 적용은 추가 Terraform 확인 질문 없이 실행되므로, `--confirm`에 검토 확인값을
입력하는 것을 명시 승인으로 사용한다. [Terraform apply 공식 문서](https://developer.hashicorp.com/terraform/cli/commands/apply).

## 켜기·끄기 자동화 도구 (#102)

`lifecycle.py`는 기존 운영 도구의 순서·전제·확인 지점을 묶는다. 외부 변경을 한꺼번에
자동 승인하지 않는다. 기본 실행은 실제 상태를 읽어 완료 단계를 건너뛰고 첫 미완료 단계에서
멈춘다. 실행 후 같은 명령을 다시 쓰면 상태를 재확인하고 이어 간다.

```sh
# 외부 호출도 파일 생성도 없는 순서 미리 보기
python3 scripts/eks/lifecycle.py up --plan-only
python3 scripts/eks/lifecycle.py down --plan-only

# 앞의 준비 절차대로 프로필·승인 계정 입력 후 사용
# 현재 공인 IPv4는 직접 확인해 숨겨 입력(목록·입력값은 도구가 출력하지 않음)
read -r -s UREKA_CURRENT_IPV4
export UREKA_CURRENT_IPV4
python3 scripts/eks/lifecycle.py up
python3 scripts/eks/lifecycle.py down
```

프로필은 `UREKA_OPS_PROFILE` 또는 `--profile`, 계정은 `UREKA_EXPECTED_ACCOUNT_ID`만 쓴다.
`up`·`down`(`--plan-only` 제외)은 `UREKA_EXPECTED_ACCOUNT_ID`·`UREKA_CURRENT_IPV4`·프로필 중 없는 것이
있으면 어떤 외부 호출도 하기 전에 없는 이름을 알려 주고 멈춘다(값은 출력하지 않는다). 새 터미널에서는
다시 입력해야 한다.
각 worktree에서 backend 초기화와 비공개 설정을 준비해야 한다. 다른 worktree의 tfvars,
backend, `.local/`을 복사·수정하지 않는다. 초기 `access` 검사는 Terraform console로
현재 설정과 실제 EKS 관리 허용 목록의 일치 여부만 확인한다. 현재 IP를 외부 서비스에
자동 전송해 알아내지 않는다. kubeconfig 단계 이후에는 계정·ACTIVE 클러스터·API 주소가
실제 대상과 일치해야 하며 노드 Ready도 확인한다. down은 첫 전제 확인부터 Terraform 출력의
클러스터 이름·endpoint·노드 SG를 실제 계정·리전·context와 대조한다. destroy plan/apply는
backend 초기화 후에도 이 대조를 다시 수행하며, 다르면 정리 대상으로 인정하지 않는다.

다음 표는 기본 수동 경로의 확인 지점이다. 선택형 기동 자동화는 아래에서 설명한다.

| 확인 지점 | 진행 방법 |
|---|---|
| EKS 생성·공개 인프라·DNS | `--execute infra` / `public-infra` / `dns`로 기존 operate의 **새 plan** 작성. 출력된 경로의 plan.log를 비공개로 검토한 뒤 같은 단계에 `--review-dir 경로 --confirm 확인값` 추가. 기존 1시간·코드/설정/주체 검증·plan 재사용 금지를 유지 |
| data SG·dev 비밀 복사 | 안내한 기존 Terraform 절차를 직접 실행. 복사는 EC2 SSM에서 `scripts/ec2/copy_eks_dev_secrets.py copy`를 사용. DB/SG 교체 없는 plan 확인·apply는 사람이 담당. 복사 스위치는 false로 되돌리고 적용 |
| Argo CD·root·비밀 앱·prod DB·복사·LBC | 첫 미완료 단계에 `--execute 단계`와 기존 `--confirm-cluster` 또는 `--confirm-env`를 명시하면 **해당 단계 하나만** 실행. 기존 도구의 검사·승인 인자를 그대로 전달 |
| Rollouts·ESO·초기 admin 비밀 | 기존 앱 등록·사람 Sync. 초기 비밀을 키체인에 저장 후 초기 Secret 삭제. 도구는 컨트롤러/CRD 준비와 Secret 부재 확인 |
| prod 서비스·공개 Ingress·prod 정책 | 사람이 Argo CD에서 Sync. prod auth 카나리도 확인·승격(dev auth·content는 자동 판단, 멈췄을 때만 사람이 승격). 도구가 Sync·Health와 pause 상태를 확인한 뒤 진행 |
| ALB CIDR | `--execute alb-policy --confirm-cluster ureka-eks`. ALB SG/WAF 검증 후 서브넷을 안전한 JSON 입력으로 조회. 기존 값이 같으면 주입 생략, 다르거나 중복이면 중단. JSON Patch test로 동시 중복 추가 차단 |
| 공개 open 전환 | 지원하지 않음. testers 유지. 공개 게이트·파트장 승인 후 별도 절차 |
| 연결 수 | PM과 정한 `UREKA_DB_CONNECTION_LIMIT` 필요. 최근 5분 DatabaseConnections Maximum이 없거나 상한 초과면 완료하지 않음 |
| 삭제 | Ingress 앱·리소스 없음 → 클러스터 태그 ALB 0 → root/업무 앱·Pod/LB/PVC 정리 → data 외부 SG 참조 없음 → `--execute destroy --confirm-cleanup ureka-eks`로 새 삭제 plan. 검토 후 경로·해시·동일 cleanup 확인을 붙여 apply |
| 잔존 | EKS 출력/클러스터 없음, Terraform EKS 태그 자원·알려진 WAF 부재 검사. 태그 없는 NAT/EIP/ENI/EBS·컨트롤러 자원·인증서·DNS는 운영 문서로 직접 조사한 뒤 `--confirm-residue ureka-eks`. 태그 조회만으로 전체 정리를 보증하지 않음 |

### 종료 준비 자동 실행

실제 사용이 끝났고 필요한 백업을 확인한 뒤에만 실행한다. 첫 삭제부터 외부 접속이 끊긴다.

```sh
python3 scripts/eks/lifecycle.py down --profile ureka-admin \
  --prepare-down --confirm-cluster ureka-eks
```

대상 확인 → 공개 Ingress 앱과 하위 리소스 정리 → ALB 삭제 대기 → root 앱을 자식 앱 보존
방식으로 삭제 → 지정된 업무 앱 정리 → 기존 RDS SG의 EKS 노드 TCP 5432 규칙 하나를 빼는
data plan 저장까지 진행한다. 네임스페이스 앱을 지울 때 네임스페이스 자체는 보존한다.
PVC, LoadBalancer Service 또는 목록 밖 Argo CD 앱이 있으면 사람이 처리할 때까지 멈춘다.
중간에 실패하거나 대기 시간이 지나면 같은 작업 ID와 명령으로 현재 상태를 다시 확인해 재개한다.

Argo CD가 앱 상태를 계속 갱신하므로 앱 finalizer 추가·삭제 요청은 `resourceVersion` 조건에서 질 수 있다.
실패하면 앱을 다시 읽어 소스·대상·finalizer를 재검사하고 최대 5번까지 다시 요청한다. 처음 읽은 `uid`와
다르면(같은 이름의 새 앱) 삭제하지 않고, 업무 앱은 finalizer가 확인돼야 삭제한다.

`검토할 data plan:`이 나오면 같은 폴더의 `plan.log`를 비공개로 검토한다. 변경이 승인되면
data의 `terraform.tfvars`에 `eks_node_security_group_ids = []`를 저장하고, 기존 data 절차대로
표시된 `saved.tfplan`을 **data 스택에 직접 적용**한다. `--prepare-down`은 data 변경을 적용하거나
EKS destroy를 실행하지 않는다. data 적용 이후는 기존 `down --execute destroy` 절차를 따른다.

data plan 검사는 RDS가 스스로 바꾸는 값의 drift만 허용한다. `aws_db_instance.this`의
`latest_restorable_time`(자동 백업 시각), 그리고 `available`↔`backing-up` 사이의 `status`다.
그 밖의 자원·속성 drift가 있으면 자원 주소와 속성 이름(값 제외)을 알려 주고 거부한다.

Terraform plan은 생성·적용 양쪽에서 실제 변경 목록과 아래 범위를 검사한다.
허용한 EKS managed 주소 목록은 `lifecycle.py`에 고정하며, 알 수 없는 자원·모듈의 변경은 거절한다.
기존 operate의 최신 main·plan 해시·주체·1시간·재사용 방지·cleanup 검사는 그대로 수행한다.

| plan 단계 | 허용 설정·변경 |
|---|---|
| infra | testers, public/DNS 모두 false. EKS·노드·애드온·ESO 역할과 EKS 전용 NAT/라우트 등 기본 인프라 주소만 생성/변경 |
| public-infra | testers, public=true·DNS=false. 인증서·검증 CNAME·시험자 SG·WAF·LBC IAM 주소만 생성/변경 |
| dns | testers, public/DNS=true. `aws_route53_record.public` 별칭 레코드만 생성/변경. plan/apply 직전 target healthy 재검사 |
| destroy | 알려진 EKS 기본·공개·DNS 주소만 삭제. 기존 open 규칙도 삭제할 수 있으나 생성/변경은 허용하지 않음 |

각 lifecycle plan의 `review.json`에 단계를 기록하고 이를 포함해 확인 해시를 다시 계산한다.
다른 단계나 기존 standalone operate에서 만든 plan은 받아들이지 않으므로 해당 lifecycle 단계에서
새 plan을 만들어 검토한다. 생성 단계의 open 전환은 허용하지 않는다. 초기 infra 생성 전에 이전
공개/DNS 설정을 false·testers로 정리한다. public-infra는 DNS=false로 적용하고, 이후 정책·targets
검증을 마친 **현재 클러스터 binding의 과거 성공/건너뜀 시도**가 있을 때만 DNS=true 상태로
재개할 수 있다. 직전 검사가 waiting/failed여도 과거 완료 이력은 지우지 않으며, 실제 공개
인프라·정책·targets를 매번 다시 확인한다. 복구되지 않았으면 DNS 실행으로 진행하지 않는다.
클러스터 binding이 다른 이력이나 binding을 기록하지 않은 기존 시도는 자격으로 쓰지 않는다.
그런 기록만 있는 경우 DNS=false로 앞 단계를 정상 재검증한 뒤 DNS=true로 진행한다.
상태 파일을 편집하여 완료를 강제하지 않는다.

예를 들어 첫 미완료 단계가 prod DB라면:

```sh
python3 scripts/eks/lifecycle.py up --execute prod-db --confirm-env prod
```

기존 도구가 preflight로 요구하는 prod 네임스페이스가 먼저 필요하므로 root 등록과
restricted 네임스페이스 확인을 prod DB보다 앞에 둔다. dev는 비밀 준비 중 일시적으로
미준비일 수 있다. 기본 수동 경로에서는 DB·ExternalSecret 준비 뒤 사람이 prod 서비스를
Sync한다. LBC 등록 뒤 또는 ALB 파라미터 주입 뒤 필요한 Sync가 남아 있으면 해당
단계에서 멈춘다. 이미 등록된 내용은 보존한다.

상태는 `.local/eks/up-<서울 날짜>/state.json` 또는 `down-<날짜>/state.json`에
시작/종료 시각·단계 결과·시도별 초를 기록한다(폴더 0700, 파일 0600).
같은 날짜의 재실행은 같은 기록을 사용한다. 다음 날 이어 갈 때는 최초 `--run-id YYYYMMDD`를
지정한다. 의도적으로 새 실행을 시작하려면 `--run-id YYYYMMDD-HHMMSS`를 쓴다.
같은 로컬 저장소의 Git common dir 아래 `ureka-lifecycle-locks/`(0700)에
계정·서울 리전·클러스터를 해시한 대상 잠금 파일(0600)을 두어, 다른 worktree·방향의
동시 실행도 차단한다. 기존 worktree 내부 상태 잠금도 유지한다. 종료 시 OS가 잠금을
해제하므로 남은 파일만 보고 잠금을 강제로 지우지 않는다. 다른 PC나 lifecycle을 거치지
않고 직접 실행하는 기존 도구/수동 작업까지 보호하지는 못한다.
대상 계정·context와 클러스터 생성 시점은 해시로만 묶고 원문은 저장하지 않는다.
실패는 `failed`, 사람 대기는 `waiting`, 재확인 완료는 `skipped`로 남는다.
표는 작업 합계(사람 대기 제외)와 전체 경과(사람 대기 포함)를 구분한다.

DB 부트스트랩·복사는 기존 도구가 실제 Job 성공과 임시 자원 정리까지 확인한 경우에만
성공 증빙 해시를 저장한다. 단순 `check` 성공을 DB 완료로 취급하지 않는다.
재개 시 대상 클러스터·data 출력·prod 비밀 변경 시점이 달라지면 증빙을 인정하지 않는다.
이 도구 밖에서 이미 채운 prod 데이터를 메타데이터만으로 완료 처리하지 않는다.
기존 데이터가 있는 재생성에서는 다음처럼 기존 복사 도구의 `verify` 모드로 실제 대조한다.

```sh
python3 scripts/eks/lifecycle.py up --execute content --verify-existing --confirm-env prod
```

이 모드는 동일 공유 Lease·임시 자원 정리 경로를 사용한다. Flyway/기준 표·FK·활성 임베딩
규칙, 집계, 복사 대상 전체 행 내용과 소유 시퀀스를 비교하며 prod 영구 데이터에 COPY/DDL을
수행하지 않는다. 임시 표를 준비한 뒤 prod 조회는 하나의 READ ONLY 스냅샷으로 실행한다.
성공하면 현재 대상에 대한 증빙을 만들고 이후 재개에서 건너뛴다. 빈 대상이나 차이가 있으면
멈추며 자동 복사로 전환하지 않는다. 실제 데이터에서는 대조 비용과 지연을 별도 측정한다.
DB 부트스트랩은 새 클러스터에서 기존 도구의 멱등 apply로 계정/DB 상태를 다시 확인할 수 있다.
기존 데이터 재복사나 상태 파일 편집으로 강제 통과하지 않는다.

새 실행기는 하위 명령의 원본 stdout/stderr를 화면·상태·별도 로그로 복사하지 않는다.
기존 도구가 원래 만드는 Terraform review/plan/apply 로그는 계속 비공개 운영 자료이며
민감값을 포함할 수 있다. `.local/` 전체를 공유·커밋하지 않는다. 새 상태에는 입력값,
IP, 계정 ID, 비밀, 원본 오류를 넣지 않는다. 실패 시 공개 채팅에 원본 오류를 붙이지 않는다.

단위 시험과 로컬 실제 CLI의 `--help` 검사만으로 AWS API 호환성이나 기동/삭제 성공을
증명할 수 없다. WAF 설명 문자나 AWS CLI 입력 파일처럼 mock이 놓치는 문제가 남을 수 있다.
실제 읽기 전용 AWS smoke는 운영자가 호출을 승인한 뒤에만 아래처럼 별도 실행한다.
이번 구현 단계에서는 AWS·클러스터 호출 금지에 따라 실행하지 않는다.

```sh
UREKA_RUN_AWS_READONLY_SMOKE=1 python3 -m unittest discover -s tests/eks -p test_lifecycle.py -v
```

실환경 최초 재생성 때 plan/apply·DB·ALB/WAF·DNS·잔존과 시간을 직접 검증한다.
검증 전이므로 이 문서에는 실제 켜기·끄기 소요 숫자를 적지 않는다.

### 선택형 EKS 기동 자동화

`up --automate-up`을 선택하면 kubeconfig 갱신, Argo CD 앱 등록·동기화,
기동 준비 상태 확인을 같은 실행 ID로 이어서 처리한다. 실행 전에 병합된
`origin/main`과 같은 깨끗한 체크아웃을 준비한다. 첫 자동 단계에서 그 Git
커밋을 상태에 저장하고, Git에서 가져오는 앱은 Argo CD가 같은 커밋을 실제로
비교했는지 확인한다. main이 실행 중 바뀌어 이어가기 어렵다면 기존 수동 절차로
전환하고 배포할 변경을 다시 검토한다.

```sh
# 로컬 순서 미리 보기
python3 scripts/eks/lifecycle.py up --plan-only --automate-up

# 프로필, 승인 계정, 관리 API IP는 앞의 운영 준비 절차에 따라 입력
# 날짜가 바뀌어도 아래의 같은 실행 ID를 사용
python3 scripts/eks/lifecycle.py up --automate-up --confirm-cluster ureka-eks --run-id YYYYMMDD
```

- 계정·리전·EKS·Terraform 출력 및 생성할 kubeconfig를 대조한 뒤,
  AWS CLI가 kubeconfig와 current-context를 갱신한다. 같은 이름의 별칭이 다른
  클러스터를 가리키면 기존 항목을 보존하고 멈춘다.
- 앱 작업은 이미 승인된 EKS 접근 권한으로 Kubernetes Application API를 호출한다.
  macOS에서는 초기 admin 비밀번호를 변경 없이 키체인에 저장한 뒤 초기 Secret을
  삭제한다. 키체인 저장 실패나 macOS 외 환경에서는 초기 Secret을 보존하고 수동
  절차로 전환한다. 키체인 항목과 복사 절차는 [초기 관리자 비밀번호](../../docs/eks-argocd.md#초기-관리자-비밀번호)를 참고한다.
- Rollouts·ESO, root, dev 비밀, prod 비밀, 서비스, LBC, Ingress, ALB 정책, 타깃
  순으로 진행한다. 기존의 root·비밀·LBC 등록 도구가 수행하는 대상 확인을 재사용한다.
  이미 등록된 앱의 설정과 이미 요청한 Sync를 재개 시점에 다시 생성하지 않는다.
  자동 경로의 `lbc` 단계는 별도의 `--confirm-prod-sync` 없이 도구가 LBC를 Sync하고
  준비 상태를 확인한다.
- prod 비밀 앱, 업무 앱과 데이터·기본 네트워크 정책, 공개 Ingress, ALB CIDR을
  반영한 prod 네트워크 정책은 각각 별도 승인이다. 단계의 앱과 Git 변경을
  검토한 뒤 자동화 명령에 표시된 `--confirm-prod-sync 단계:커밋`을 추가한다.
  `services` 단계의 승인값 하나가 prod `networkpolicy`·`data`·업무 앱 6개의 Sync를 함께 허용한다.
  승인값은 다음 단계에 적용되지 않는다. 재개 시 아직 요청하지 않은 Sync가
  남아 있으면 해당 단계의 승인값을 다시 넘긴다.
- dev auth·content 카나리는 새 파드의 5xx 비율로 스스로 승격·중단한다(약 6분). 새 파드 요청이
  2분에 100번 미만이면 판단하지 못하고 멈춘다. 도구가 멈춘 서비스를 알려 주면 상태를 확인하고
  Argo CD의 Promote-Full로 승격한 뒤 같은 실행 ID로 재개한다. Resume은 승격이 아니라 판단을
  처음부터 다시 한다. Promote-Full로 넘긴 것은 자동 판단 통과로 치지 않는다.
- prod auth 카나리는 50%에서 멈춘다. 상태를 확인하고 운영자가 승인한 뒤 기존 Rollouts CLI로
  승격한다. dev 카나리가 모두 완료된 뒤에 prod 서비스 Sync로 진행한다.
- 카나리가 중단(abort)된 경우는 따로 알려 주지 않고 대기 제한까지 기다린다. Argo CD에서 확인한다.
- 기존 Terraform plan 검토·적용 승인, data SG 변경, Argo CD 설치,
  필요한 prod 비밀 입력과 DB 부트스트랩·content 확인/복사는 운영자가 담당한다.
  `--execute`가 필요한 경우 자동화 옵션과 prod 승인값을 빼고 같은 실행 ID로
  기존 명령을 사용한다. 공개 범위는 testers이며 open 전환과 종료는 별도 운영 절차다.
- dev의 두 Secrets Manager 묶음이 이미 있고 EC2의 임시 복사 IAM 정책이 제거됐으며
  data 복사 스위치가 꺼져 있으면 EC2를 켤 필요가 없다. 비밀이 없거나 임시 권한
  정리가 끝나지 않으면 해당 단계에서 멈춘다.
- 자동 단계의 기본 폴링 제한은 `services` 전체 1800초, 다른 단계는 각각 600초다.
  `--wait-timeout`을 지정하면 모든 자동 단계에 지정한 값(1~3600초)을 적용한다.
  폴링 중인 하위 명령에도 별도 제한이 있다. Sync 실패·권한 오류가 있으면 하위 원본을 출력하지
  않은 상태에서 해당 단계에서 멈춘다. SSO 만료 안내가 나오면 다시 로그인하고
  같은 실행 ID로 진행한다. 수동 복구할 때는 자동화와 prod 승인 옵션을 빼고
  같은 실행 ID를 사용한다.
- 요약은 실행 ID의 전체 경과, 폴링을 제외한 단계 작업, 폴링 사이 대기,
  단계 밖 경과와 사람 확인 지점에서 멈춘 횟수를 표시한다. 단계 밖 경과에는
  재개 전 간격과 단계 사이 처리가 포함된다. 실제로 수행한 수동 작업의 개수나
  작업 시간은 이 숫자에서 추산하지 않는다.
