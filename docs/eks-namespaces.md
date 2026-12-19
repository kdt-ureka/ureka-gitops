# EKS dev·prod 네임스페이스 (#62)

EKS에 `dev`(시험용, 작게: 카나리·NetworkPolicy 시험)와 `prod`(공개: 사용성 테스트·시연) 네임스페이스를 둔다.
이미지는 EC2 dev 확인 → EKS dev(같은 digest) → EKS prod(같은 digest) 순서로 각각 gitops PR로 올린다.
prod DB는 같은 RDS 안의 별도 논리 DB·계정이다(#63). 이 문서는 네임스페이스 정책만 다룬다.

이 변경은 매니페스트와 시험이다. 클러스터 적용은 #43(EKS root 앱·AppProject)에서 Argo CD로 한다.
EKS access entry(IAM ↔ 그룹 연결)는 Terraform 변경이라 아래 설계만 두고 코드는 만들지 않았다.

## 파일

| 경로 | 내용 |
|---|---|
| `environments/eks/dev/namespace/` | Namespace(Pod Security restricted)·ResourceQuota·LimitRange |
| `environments/eks/prod/namespace/` | 같은 3종 + `../rbac`(kustomize로 한 앱에 묶음) |
| `environments/eks/prod/rbac/` | 사람 권한: 조회 전용 Role·RoleBinding 1개씩 |
| `scripts/test-eks-namespaces.sh` | 정적 시험(CI Helm 워크플로) |
| `scripts/test-eks-namespaces-kind.sh` | 임시 kind 클러스터 실제 거부 시험(로컬 전용) |

## Pod Security

EC2 dev와 같은 라벨: `enforce=restricted`(`enforce-version=latest`), `warn=restricted`, `audit=restricted`.
비root·권한 상승 금지·capability 제거·seccomp를 지키지 않는 Pod, `privileged`·`hostNetwork`·`hostPath` Pod는 만들 수 없다.
EKS 노드는 IMDS hop limit 1이지만 hostNetwork Pod는 IMDS(노드 IAM 역할)에 닿을 수 있다. 이 라벨이 그 경로를 막는다.
Namespace에는 `Prune=false`를 붙여, Application에서 파일이 빠져도 네임스페이스와 안의 앱이 지워지지 않게 했다.
`argocd` 네임스페이스는 upstream 설치 manifest 때문에 baseline 강제(restricted는 경고·감사)로 따로 둔다(#87).

`enforce-version=latest`는 EC2와 맞춘 값이다. latest는 API 서버 버전을 따라가므로, 업그레이드 뒤 Pod가 다시 만들어질 때 거부될 수 있다.
kind(1.36.1)는 시험용 Pod로만 확인했고, EKS 1.37 호환은 아직 확인하지 않았다.
#43 적용 전에 EKS 1.37에서 실제 서비스·Job 템플릿이 admission을 통과하는지 확인한다.
재현성이 필요하면 그때 검증한 버전으로 `enforce-version`을 고정하고, 다음 버전은 warn/audit로 먼저 점검한다.

## 자원 상한 계산

### DEV Chat 확장 (2026-12-19, #57)

40 VU에서 p95 중앙값 533ms·52.44 RPS, 80 VU에서 p95 2828ms·오류율 3%,
Chat CPU 490m/500m·HPA 최대 2개라는 시험 관측을 받아 DEV만 변경한다.
CPU request 50m → 300m, HPA 목표 300% → 50%, 최대 2 → 4개다.
CPU limit은 500m 그대로이며, HPA의 절대 CPU 목표도 150m로 같다.
CPU 사용률·요청 분산·limit 병목이 개선되는지는 적용 승인 후 같은 부하로 재측정해야 한다.

검사기는 각 환경 Helm 렌더링과 Redis·Mailpit 데이터 계층을 합산한다.
상시 최대는 HPA maxReplicas(없으면 replicas), 배포 최대는 여기에 각 앱의 surge와
chat PreSync 마이그레이션 Job을 더한다. Recreate 데이터 계층에는 surge가 없다.
Chat 4개는 기본 25% 올림으로 배포 때 5개가 되어 CPU 요청 1500m를 차지한다.

| 환경·상태 | CPU 요청 | 메모리 요청 | CPU limit 합 | 메모리 limit 합 | Pod |
|---|---:|---:|---:|---:|---:|
| DEV HPA 최대 상시 | 2065m | 3904Mi | 10000m | 7552Mi | 17 |
| DEV 전체 동시 배포 + Job | 3140m | 6176Mi | 15700m | 11776Mi | 26 |
| PROD HPA 최대 상시 | 1025m | 3776Mi | 9300m | 6912Mi | 16 |
| PROD 전체 동시 배포 + Job | 1600m | 6048Mi | 15000m | 11072Mi | 25 |

PROD 값은 이번 기준 커밋의 렌더링 결과이며 PROD 매니페스트는 바꾸지 않는다.
모든 앱이 한 PR에서 바뀌거나 auth 카나리 pause 중 다른 앱이 갱신될 수 있어 동시 배포를 센다.
종료가 지연되는 Pod의 추가 점유는 이 모델에 포함하지 않는다. 종료 중인 Pod는 Quota에서 즉시
빠지지 않을 수 있다. CPU 요청 여유는 360m로 Chat Pod 1개(300m)분뿐이다. 실제 배포 중 Quota 사용량과
Pending·종료 지연을 확인해야 하며, 이 계산이 무중단 배포를 보장하지 않는다.

### Quota와 LimitRange

| 항목 | DEV 변경 후 | PROD 유지 |
|---|---:|---:|
| requests.cpu | 3500m | 1600m |
| requests.memory | 7Gi | 6Gi |
| limits.cpu | 17 | 15 |
| limits.memory | 13Gi | 11Gi |
| pods | 28 | 26 |
| services.loadbalancers / nodeports | 0 / 0 | 0 / 0 |
| PVC / 저장 용량 | 2개 / 20Gi | 0 |

DEV 배포 최대치는 다섯 자원 상한 모두의 86~93%다. Quota limit 합은 CPU의 물리 용량
보장이 아니며, 스케줄링 용량 비교에는 requests를 쓴다.
LimitRange는 그대로다(컨테이너 기본 request 50m·64Mi, limit 500m·256Mi, 최대 1 CPU·1Gi).
공개 입구는 ALB Ingress(target-type ip)만 허용한다.
수동 ingest·임시 시험 Job은 동시 배포 계산에서 제외하며 배포 중에는 실행하지 않는다.
예약 적재를 추가하거나 시험 Job을 같이 실행하려면 자원 예산을 별도로 계산해야 한다.

### 일반 노드 최대 4대의 용량 예산 (추정)

일반 t3.large 노드당 allocatable 추정 1930m·7100Mi, 최대 4대는 7720m·28400Mi다.
부하 생성용 spot 노드는 업무 Pod 용량으로 계산하지 않는다.
기존 2대 시스템 예약 추정 600m·1536Mi를 4대에 비례해 1200m·3072Mi로 늘렸다.
이는 kube-system·Argo CD·Rollouts·관측 요청의 실측치가 아니다.

- 두 환경 Quota 요청 + 시스템 예약: CPU 3500 + 1600 + 1200 = **6300m / 7720m**,
  메모리 7168 + 6144 + 3072 = **16384Mi / 28400Mi**.
- 같은 예산을 일반 노드 3대(5790m)에 넣으면 CPU가 모자란다. 최대 4대는 용량 계획이며
  평소 3대에서 모든 Quota를 동시에 채울 수 있다는 뜻은 아니다.
- 기준 main의 Terraform은 `autoscaler_enabled=true`일 때 일반 노드 최대 4대, 기본값 false면
  최대 3대다. 적용 전에 Autoscaler 활성화 여부와 준비된 노드 용량을 확인해야 한다. 이번 변경은 Terraform을 바꾸지 않는다.
- 승인 후 실제 Allocatable과 시스템 requests를 확인하고 예약 추정을 보정한다.
  노드별 배치·가용 영역·Pod 수 제한·종료 지연도 따로 확인한다. 정적 합산 통과는 스케줄링 보장이 아니다.

시험 전에는 일반 노드 3대 고정과 CA 증설 모드 중 사용할 조건을 정하고 기록한다.
CA는 현재 증설만 하므로 자동 축소되지 않아 늘어난 노드의 비용이 유지된다.
시험 중 Pending·Quota 이벤트, HPA desired/current, RDS 연결 수(확인된 한도 181)와
Chat 오류를 함께 기록한다. Pod당 DB 풀 크기는 별도 확인하고, Pod 증가에 따른 연결 증가를 관찰한다.

검사기는 4대 통과·3대 CPU 초과, CPU/메모리 용량 초과 거부와 각 Quota 자원별 surge 누락 거부를
회귀 시험한다. Chat request·limit·HPA 목표와 최대 복제 수도 렌더링 결과로 확인한다.

## prod 사람 권한 (RBAC)

원칙: **사람은 prod를 직접 바꾸지 않는다. 변경은 Git PR → Argo CD만 한다.**

| 그룹(access entry의 `kubernetes_groups`) | 대상 | 허용 | 없음 |
|---|---|---|---|
| `ureka-prod-viewers` | 팀원·플랫폼 담당 | prod 자원 조회(get/list/watch), `kubectl top pods`. 대상: Pod·Service·ConfigMap·Event·Deployment·Rollout·Job·Ingress·NetworkPolicy·Quota 등 | 모든 쓰기(Rollout patch 포함), Secret, ServiceAccount, 로그, exec·attach·port-forward·proxy·ephemeral container, dev 네임스페이스 |

- **auth 카나리 승격·중단은 Kubernetes 권한으로 주지 않는다**(교차 검토 필수 1).
  - Rollout patch는 이름을 `ureka-auth`로 좁혀도 필드를 좁힐 수 없다. 그래서 이미지·Pod 템플릿·Secret 참조를 바꿔 prod에서 다른 코드를 실행하거나 비밀에 간접 접근할 수 있다.
  - selfHeal과 audit는 이미 실행된 변경을 되돌리지 못한다. prod를 수동 동기화로 두면 selfHeal을 전제할 수도 없다.
  - #43에서 사용자별 Argo CD 계정(SSO 등)과 Argo CD RBAC으로 해당 앱의 Rollout 동작(`action/argoproj.io/Rollout/promote-full`·`resume`·`abort`·`retry`)만 연다.
  - 완료 기준: 실제 컨트롤러에서 승격·중단이 동작하고, 같은 사용자의 이미지·템플릿 변경은 적용 전에 거부된다.
  - 그 전까지 prod 승격·중단은 관리자(비상용)가 한다.
- 로그는 이 그룹에서 뺐다. chat 등 로그에 사용자 대화 같은 개인 정보가 있을 수 있다. 플랫폼 담당의 prod 로그 조회는 #43에서 Argo CD 권한과 함께 범위를 정한다.
- ServiceAccount 조회를 뺐다. IRSA 역할 ARN 주석이 보이고, 운영 조회에 필요하지 않다.
- Pod spec·ConfigMap은 평문 값을 그대로 보여 준다. 자격 정보는 반드시 Secret 참조로 넣는다(ESO, #63). #63의 SecretStore·ExternalSecret과 만들어진 Secret은 이 Role로 읽을 수 없다.
- Kubernetes RBAC은 허용을 더하기만 한다.
  - 클러스터 관리자 access entry(파트장, `AmazonEKSClusterAdminPolicy`)는 이 Role과 관계없이 모든 권한을 가진다. 비상용으로만 쓴다.
  - 사람의 prod 직접 쓰기를 기술적으로 막으려면 ValidatingAdmissionPolicy(Argo CD·컨트롤러 계정 외 쓰기 거부)를 검토한다.
  - 후속으로 둔다. 잘못 만들면 컨트롤러가 멈출 수 있어 별도 시험이 필요하다.

### EKS access entry 설계 (Terraform, 후속 변경)

- `aws_eks_access_entry`: 대상 IAM 역할 하나당 하나씩, `type = "STANDARD"`.
  - 팀원·플랫폼 담당 SSO 권한 세트 역할 → `kubernetes_groups = ["ureka-prod-viewers"]`
  - 팀원 역할과 플랫폼 역할은 분리한다(#43에서 Argo CD 권한을 다르게 줄 수 있게).
  - 기존 관리자 access entry와 같은 역할이 아닌지 먼저 확인한다.
- `aws_eks_access_policy_association`(AWS 관리 정책)은 연결하지 않는다. 권한은 위 Role만 준다.
- 역할 ARN은 비공개 tfvars 변수(예: `prod_viewer_role_arns`, 기본값 빈 목록)로 받는다. 계정 ID·ARN은 Git에 쓰지 않는다.
  - SSO 역할 ARN은 경로를 포함한 IAM role ARN이어야 한다(docs/eks.md의 관리자 역할과 같음).
- 팀원은 `aws eks update-kubeconfig`로 접속한다. API 엔드포인트가 관리자 /32로 제한돼 있어 팀원 IP 허용도 함께 정해야 한다.
  kubeconfig 생성에는 IAM 쪽 `eks:DescribeCluster`가 필요하다.
  지금은 팀원 읽기 권한을 부여하지 않았다(docs/eks.md).
- 연결 뒤 실제 역할로 허용(조회)과 거부(Secret·로그·patch)를 각각 확인한다.

## #43에 넘길 것

- Argo CD Application: `environments/eks/dev/namespace`, `environments/eks/prod/namespace`(kustomize, rbac 포함)를 서비스 앱보다 먼저 동기화한다(sync wave).
- auth 카나리 승격·중단: 사용자별 Argo CD 권한으로 Rollout 동작만 연다(위 RBAC 절의 완료 기준).
- 동시 배포 범위: 동시 갱신을 그대로 둘지, dev 직렬화·surge 0으로 dev Quota를 줄일지 정한다.
- ingest를 자동·예약 실행하면 배포와 직렬화한다.
- EKS 1.37에서 실제 서비스·Job 템플릿의 Pod Security admission을 확인한다. `enforce-version` 고정 여부도 정한다.
- 노드 allocatable·시스템 Pod 요청을 실측해 검사기 상수와 Quota를 대조한다.
- AppProject 허용 목록
  - 클러스터 범위: `Namespace`
  - 네임스페이스 범위: `ResourceQuota`·`LimitRange`·`Role`·`RoleBinding`과 서비스 자원
  - `ClusterRole`·`ClusterRoleBinding`은 허용하지 않는다.
- prod 서비스 values(`environments/eks/prod/ureka-*.yaml`)를 만들면 정적 시험이 EC2 dev values 대신 자동으로 그 값을 본다.

## NetworkPolicy 메모 (#49 범위)

이 변경에는 NetworkPolicy가 없다. EKS VPC CNI에서 `enableNetworkPolicy=true`만으로는 기본 거부가 아니다.
#49에서 dev·prod 각각 기본 거부 + EC2 허용 표를 옮기고 재시험한다.
prod는 dev와 서로 통신하지 않게 네임스페이스 단위 허용만 둔다(`kubernetes.io/metadata.name` 라벨은 자동으로 붙으므로 추가 라벨은 필요 없다).

## 시험

### 정적 시험 (CI, 클러스터 없음)

```sh
bash scripts/test-eks-namespaces.sh
```

서비스 7개를 각 환경 values로 렌더링한 뒤 다음을 확인한다.

- Pod Security 라벨이 EC2 dev와 같은지
- 카나리 최대치가 Quota 안에 들어가는지
- 모든 컨테이너가 LimitRange 최대 이하인지
- LB·NodePort가 0인지
- 두 환경 합이 노드 용량 추정 안에 들어가는지
- prod RBAC이 최소 권한인지

검사기 자체 시험는 값 하나씩 망가뜨린 입력이 실패하는지 본다.

- 라벨 누락·baseline
- Quota 부족: 옛 계산(카나리+Job만)으로는 들어가지만 동시 갱신은 못 담는 값 포함
- LB 허용
- 컨테이너 과대
- viewer에 Secret·로그·ServiceAccount·ephemeral container·쓰기 권한, 이름을 좁힌 Rollout patch
- 운영자 그룹 다시 추가
- ClusterRoleBinding
- `system:` 그룹
- surge 계산 단위 시험

### 임시 kind 실제 거부 시험 (로컬, 2026-11-22 검토 반영 뒤 49/49 통과)

```sh
kind create cluster --name ureka-ns62-test --kubeconfig "$TMPDIR/ns62.kubeconfig"
KUBECONFIG="$TMPDIR/ns62.kubeconfig" bash scripts/test-eks-namespaces-kind.sh
kind delete cluster --name ureka-ns62-test --kubeconfig "$TMPDIR/ns62.kubeconfig"
```

스크립트는 context가 `kind-ureka-ns62-test`가 아니면 멈춘다. kind 서버 v1.36.1에서 다음을 확인했다.

- Pod Security: privileged·hostPath+hostNetwork·securityContext 없는 Pod는 거부되고, restricted를 지키는 Pod는 허용된다.
- LimitRange: 기본값이 들어가고, 2Gi 컨테이너는 거부된다.
- Quota
  - LoadBalancer·NodePort Service는 거부되고 ClusterIP는 허용된다.
  - PVC는 prod에서 거부되고 dev에서 허용된다.
  - prod 메모리 요청은 누적 5Gi까지 허용되고 6Gi에서 거부된다.
- RBAC: `kubectl auth can-i` 표 23개. 운영자 그룹 이름은 권한이 하나도 없다.
- 직접 변경 거부: 시험용 최소 Rollout CRD로 확인했다. 실제 Argo Rollouts 설치는 아니다.
  - viewer·운영자 그룹 모두 `ureka-auth`의 이미지 변경·승격(spec patch)·중단(status patch)이 거부된다.

EKS(1.37)에서는 #43 적용 뒤 같은 확인과 Argo CD 권한의 승격·중단 시험을 한다.
