# EKS 노드 자동 증설 시험 (CN 운영자용)

최초 검증은 **자동 증설만** 한다. 공유 dev/prod 클러스터의 핵심 파드 보호(PDB·복제·분산 배치)를 별도 검토하고 승인받기 전에는 자동 축소를 켜지 않는다.
이 문서는 실제 시험 절차이지 검증 완료 기록이 아니다. 명령은 운영자만 교차 검토·병합·승인 뒤 실행한다.
계정 ID·IP·비공개 로그는 공유하지 않는다.

## 0. 비용·용량 및 운영 모드 확인

- 평소 고정 운영: `autoscaler_enabled = false` (기본), `desired_nodes = 3`이면 기존 일반 노드 3대 운용(min 2/max 3)을 그대로 사용한다. CA Application은 등록하지 않는다.
- 증설 시험: `autoscaler_enabled = true`, `desired_nodes = 2` 또는 3. 일반 그룹 min 2/max 4, 스팟 부하 그룹 max 1은 별도이며 CA 대상이 아니다.
- 2대에서 4대로 늘면 t3.large On-Demand 최대 2대와 암호화된 20GiB 루트 EBS 최대 2개가 추가된다. NAT 개수는 그대로지만 처리량·외부 트래픽 비용은 증가할 수 있다.
- 시작 전 각 private subnet/AZ의 사용 가능 IP와 VPC CNI Pod IP/ENI 여유, On-Demand Standard vCPU 쿼터(일반 최대 8 vCPU 및 같은 리전의 다른 인스턴스), 스팟 쿼터와 부하 노드 동시 사용분, EC2/EBS/NAT 예상 비용을 운영자가 실제 값으로 확인한다. 여유가 불충분하거나 확인할 수 없으면 시험하지 않는다.
- CN이 허용 비용 잔액 및 시험 종료 시각을 먼저 정하고 기록한다. 시연 준비 마감(18시)까지 증설 실패, 비용 한도 도달 예상, 서비스 오류 증가·건강 상태 악화, IP/쿼터 부족 중 하나라도 생기면 중단한다. 자동 축소가 없으므로 최종 정리 완료까지 비용이 계속 발생한다.
- 증설된 EC2가 클러스터에 등록되지 않으면 CA가 실패 인스턴스 종료를 시도할 수 있으나 Terminate 권한을 제거했으므로 AccessDenied가 발생하고 인스턴스가 남을 수 있다. 이 경우 추가 증설 시험을 중단하고 CA를 중지한 뒤 승인된 정리 창에서 일반 ASG·EC2·EBS 잔존을 확인해 기존 EKS 종료/정리 절차로 수동 정리하고 비용 종료까지 확인한다. 임의로 Terminate 권한을 추가하지 않는다.
- 노드가 늘어도 dev/prod ResourceQuota·LimitRange가 늘지 않는다. Quota 거부는 노드 부족 Pending과 구분한다. dev/prod 설정은 이번 시험에서 변경하지 않는다.

## 1. 기동 및 등록

기존 [EKS 기동 절차](eks.md)와 [운영 도구](../scripts/eks/README.md)로 기동한다. 종료 때 제거한 data SG 참조는 새 노드 SG로 재설정한다.
CA 모드의 IAM 역할과 상한 4는 infra 단계에서 생성된다. **모든 EKS Terraform plan/apply 및 기동 단계를 완료한 후** CA를 등록한다.
등록 스크립트는 승인 계정 환경 변수를 읽는다(비공개로 준비).

```sh
python3 scripts/eks/register_autoscaler_app.py check --profile ureka-admin
```

일반 EKS 노드 그룹 `ureka-eks-general`이 ACTIVE인지, 그 그룹의 실제 ASG가 정확히 하나인지, ASG의 다음 태그가 정확히 일치하는지 확인한다.

| ASG 태그 키 | 값 |
| --- | --- |
| k8s.io/cluster-autoscaler/enabled | true |
| k8s.io/cluster-autoscaler/ureka-eks | owned |
| eks:nodegroup-name | ureka-eks-general |

스팟 그룹에도 공통 태그가 붙을 수 있다. 일반 그룹 식별 태그가 달라 탐색·권한 대상에서 제외된다.
점검은 ASG 이름을 EKS describe-nodegroup 결과와 대조하며 min 2/max 4 및 현재 크기 범위를 확인한다. 이미 4대이면 경고하되 복구·재등록 가능하다.
점검 실패 시 실제 EKS 노드 그룹과 연결된 **ASG 자체**를 운영자가 확인한다. EKS 노드 그룹의 tags가 ASG로 전파된다고 가정하지 않는다.
일반 ASG의 식별·소속이 확실한 경우에만 CN 별도 승인 후 누락된 CA 탐색 태그를 실제 ASG에서 복구하고 check를 다시 실행한다.
EKS 관리 식별 태그(eks:nodegroup-name)가 없거나 잘못된 경우 임의로 덮어쓰거나 스팟에 일반 태그를 부여하지 말고 중단·재검토한다.

```sh
python3 scripts/eks/register_autoscaler_app.py apply --profile ureka-admin --confirm-cluster ureka-eks
```

Argo CD에서 Application `cluster-autoscaler`를 직접 Sync한다. 차트 9.61.0의 Deployment 이름은 Application 이름과 다르다.

```sh
kubectl --context ureka-eks -n kube-system get deploy cluster-autoscaler-aws-cluster-autoscaler
kubectl --context ureka-eks -n kube-system logs deploy/cluster-autoscaler-aws-cluster-autoscaler --tail=30
```

Healthy/Ready, 권한 오류(AccessDenied) 없음, 일반 ASG만 탐색, 축소 비활성화 인자를 확인한다. 4대에서 재등록했다면 추가 증설 시험은 하지 않는다.

## 2. 증설 시연

```sh
kubectl --context ureka-eks apply -f environments/eks/dev/load/k6-setup.yaml
kubectl --context ureka-eks apply -f environments/eks/dev/load/autoscaler-demo.yaml
kubectl --context ureka-eks get nodes -w
kubectl --context ureka-eks -n loadtest get pods -w
```

1 CPU 요청의 pause Pod를 1개씩 늘리며 노드 부족에 의한 Pending을 확인한다(서비스 상태와 비용 중단 기준을 계속 확인).
`kubectl --context ureka-eks -n loadtest scale deploy/scale-demo --replicas=1`부터 시작한다.
CA 로그의 Scale-up, 일반 ASG DesiredCapacity 증가, 새 노드 Ready, Pending Pod Running을 기록한다.
상한 4에서 더 늘지 않으며 Pod가 계속 Pending일 수 있다. 스팟 그룹 변화가 없는지 확인한다.

```sh
kubectl --context ureka-eks -n kube-system logs deploy/cluster-autoscaler-aws-cluster-autoscaler --tail=30
kubectl --context ureka-eks -n loadtest scale deploy/scale-demo --replicas=0
kubectl --context ureka-eks delete -f environments/eks/dev/load/autoscaler-demo.yaml
```

**Pod 삭제 뒤에도 노드 수 유지가 정상**이다. 축소 시각이나 2→3→2 성공을 기록하지 않는다.
Pending 발생→증설 요청→Ready→Running의 시각, 노드 수 변화, 서비스 5xx·Pod 재시작, 오류·중단 사유, 종료까지 비용을 기록한다. 실제 소요 시간은 측정 후 기록한다.

## 3. Terraform/CA 소유권과 종료·고정 3대 복귀

Terraform은 기존 고정 노드 운영을 위해 desired_size를 계속 관리한다. CA가 동작하는 동안 EKS Terraform plan/apply(직접 명령 포함)를 **동결**한다.
공개 입구 `testers`↔`open` 등 노드 외 EKS Terraform 변경에도 이 동결이 적용된다. 긴급 공개 차단 시 Terraform 변경으로 우회하지 말고 [공개 입구 끄기 절차](eks-public.md#끄기-순서-하나로-고정)에 따라 운영자가 `ureka-prod-public-ingress` Application을 리소스와 함께 삭제한다. ALB 컨트롤러는 유지하고 ALB 제거 및 외부 접속 차단을 실제 확인한다(삭제 완료 전까지 차단을 단정하지 않는다).
공통 운영 도구는 기존 일반 그룹이 CA 모드(max 4)이거나 그 모드로 변경될 때 scaling_config 변경을 감지하면 기본적으로 plan을 승인 가능한 상태로 만들지 않는다.
예외로 크기를 바꿀 때는 다음 순서가 필수다.

1. CA Application을 Foreground 삭제하고 실제 Deployment·Pod가 사라졌음을 확인한다. 시험 Pod 삭제/축소, 재등록 및 다른 운영자의 변경을 금지한다.
2. 업무 부하를 줄이고, 대상 노드의 cordon/drain·PDB·파드 재배치와 Ready/서비스 정상 여부를 운영자가 확인한다. 예상치 못한 노드가 제거될 수 있으므로 공유 서비스 무중단이 보장되지 않으면 in-place 축소하지 말고 승인된 종료 창을 사용한다.
3. 의도한 크기·비용을 새 plan에서 검토한다. 공통 `operate.py` 또는 `lifecycle.py`의 plan과 apply **양쪽**에 `--confirm-autoscaler-stopped` 를 명시한다. 이전 plan은 폐기한다. 이 플래그는 운영자의 확인 선언이며 실제 CA 중지·drain을 자동 검증하지 않는다. 직접 Terraform으로 가드를 우회하지 않는다.
4. 적용 뒤 일반 노드 Ready·서비스 건강을 확인하고 CA 모드를 계속 쓸 때만 다시 check/register/Sync한다. CA 미동작이 의심되더라도 자동 축소로 전환하지 않는다.

CA 없이 기존 3대 고정 fallback을 쓸 수 있다. 이미 CA 모드로 기동했다면 CA와 시연 Pod를 정리하고 승인된 종료 창에서 [EKS 종료 절차](eks.md)로 내린 뒤 `autoscaler_enabled=false, desired_nodes=3`으로 새로 올리는 것이 기본 복귀 경로다.
기존 클러스터의 IAM 역할 삭제가 포함된 일반 plan은 공통 도구의 삭제 금지에 걸리므로 우회하지 않는다. in-place 모드 전환은 별도 검토·승인 대상이다.

전체 down 전에 CA Application을 Foreground 삭제하고 실제 컨트롤러가 종료된 것을 확인한다. 관측·로그 및 공개 입구 정리 등 기존 순서를 유지한다.
destroy 허용 목록에는 CA IAM 역할·정책이 포함되어 있으며 CA 미설치 상태에서는 해당 자원이 없다. 실제 종료 완료와 ASG/EC2/EBS/NAT 비용 잔존은 운영자가 별도 확인한다.
