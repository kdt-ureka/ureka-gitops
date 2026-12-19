# EKS dev 전체 중단 알림 — 12/15 장애 시험 후속

12/15 시험의 F1(content 1 Pod 약 42초 중단), F2(Redis 종료, 로그인 오류·세션 소실), F4(recommend 0 replicas 약 3분)의 알림 누락을 개선한다. F5의 기존 장애 알림은 유지한다. 아래 절차는 **운영자 승인 후 실행할 재시험 계획**이며 수행 결과가 아니다.

## 감지 범위와 한계

- EKS dev에서만 `devAvailabilityAlerts.enabled=true`이다. EC2와 prod에 신규 알림을 활성화하지 않는다. KSM은 기존처럼 클러스터 전체 Pod/Node/Deployment를 수집하므로 prod 기존 규칙은 유지된다.
- 기대 서비스 9개: ureka-auth, ureka-content, ureka-chat, ureka-chat-worker, ureka-recommend, ureka-frontend, ureka-ops, ureka-agent, redis. auth/content는 Rollout, 나머지는 Deployment; Redis는 data Kustomize로 배포한다. 메일 시험 도구 Mailpit와 외부 RDS는 이 규칙 대상이 아니다.
- ReplicaSet의 controlling owner 이름(워크로드 이름 + 단일 해시 접미사), dev namespace, Pod UID를 이용하여 Ready Pod를 집계한다. Job, prod Pod 및 삭제 시각이 설정된 Pod는 제외한다. 새 서비스 추가/이름 변경/계획적 비활성화 시 기대 서비스 목록과 테스트도 갱신한다. worker는 현재 readinessProbe가 없어 컨테이너 준비 상태만 뜻하며 큐 처리 성공이나 장애를 직접 확인하지 못한다.
- 기대 서비스의 집계 시계열이 없으면 Ready 0으로 본다. spec replicas가 0인 상태나 Pod 자체가 없는 상태도 감지한다. 실제 엔드포인트 연결, HTTP 응답, Redis 데이터 보존 여부까지 판정하지 않는다.
- KSM의 기존 리소스·RBAC에 변경이 없다. 해당 KSM job만 10초 수집, 신규 그룹만 10초 평가, 10초 지속 시 firing. 수집 마지막 시각이 20초 미만이고 최근 1분에 정상 샘플 5개 이상, 실패 샘플이 없는 경우에만 새로 판정한다. 10초 수집에서 한 번의 샘플 지연을 허용한다. 처음에는 정상 샘플 5개가 모여야 하며(이론상 최소 40초), 실패 샘플은 1분 창에서 빠져야 한다. 그전에는 신규 판정 불가이며 기존 ScrapeTargetDown을 유지한다. KSM이 200을 반환하면서 Kubernetes watch가 지연되는 경우까지 판별하지 못한다.
- 기존 전역 수집/평가 30초, 기존 알림 임계치, Alertmanager 일반/critical 라우팅은 유지한다. 신규 알림은 서비스별 그룹, group_wait 0초, group_interval 30초, repeat_interval 1시간. 1분 keep_firing_for는 짧은 장애의 발송 누락을 줄이기 위한 설정이며 복구 알림을 약 1분 이상 지연시키고 그 안의 재장애는 같은 알림으로 합쳐질 수 있다. 장기 장애는 기존 Deployment/Rollout 중단 알림도 올 수 있다(중복 가능, 기존 규칙을 약화하지 않는다).
- KSM에 즉시 상태가 반영되고 수집·평가가 지연되지 않는다면 수집 약 10초 + 평가 약 10초 + for 10초로 약 30초 이내 firing이 이론상 가능하다. 운영상 샘플 지연·평가 정렬 등을 고려해 40초 이상 걸릴 수 있다고 가정한다. 오프라인 F1/F2의 firing 시각 차이는 입력 Ready 0 시각 차이(70초/60초)이며 동일 평가 시점의 원시 집계와 recording rule 결과는 일치했다. 실제 Discord 도착 시간은 API watch, scrape, 전송 지연에 따라 달라진다. 42초 장애를 항상 감지/전달한다는 보장은 없다.
- 기존 LlmCallFailureRateHigh는 discarded를 분모와 최소 호출 수 모두에서 제외한다. chat의 공유 DB 카운터 max 및 recommend의 Pod별 sum과 나머지 기준은 그대로다.

## 기동·종료 / 정상 배포

1. 기존 토큰/관측 기동 절차(`scripts/eks/README.md`)를 먼저 지킨다. dev 기대 서비스와 Redis가 모두 준비된 이후에 관측 앱을 수동 Sync하는 것이 기본이다. 기존 관측 스택 변경은 체크섬 때문에 Pod가 재기동할 수 있어 일시 관측 공백이 생긴다.
2. Alertmanager가 이미 켜져 있고 계획된 dev 중단이 필요한 경우, Alertmanager UI에서 `alertname=DevServiceUnavailable`, `namespace=dev` (특정 서비스만이면 `service=redis` 등) 정확 일치 조건과 종료 시각을 가진 **시간 제한 silence**를 먼저 만든다. 다른 알림을 일괄 음소거하지 않는다.
3. 종료 시에는 기존 절차대로 관측 앱을 먼저 내린다. 그 전에 계획 중단이 있다면 위 silence를 설정한다. 기동 때 Alertmanager는 emptyDir이므로 이전 silence가 남지 않는다. 서비스 준비 전 관측을 먼저 띄울 수밖에 없다면 Alertmanager 준비 즉시 silence를 설정하되 이미 발생한 알림은 기동 중 계획 중단으로 기록한다. 모든 dev 서비스 Ready·수집 정상 확인 뒤 즉시 silence를 해제한다. 정상 롤링/HPA 작업은 원칙적으로 silence 없이 시험한다.
4. Redis의 Recreate 배포는 실제 Ready 0을 수반할 수 있으므로 계획된 경우 시간 제한 silence로 구별한다. 신규 규칙으로 기존 Redis 세션 소실을 해결하지는 않는다.

## 오프라인 확인

CI와 동일하게 Prometheus 3.16.0 promtool, Alertmanager 0.28.1 amtool, Helm, Python PyYAML을 준비해 저장소 루트에서 실행:
```bash
PROMTOOL=/path/to/promtool AMTOOL=/path/to/amtool bash scripts/check-observability.sh
```
기존 규칙 시험과 신규 `tests/observability/dev-availability-test.yml` 모두 실행한다. 신규는 10초 간격으로 30초/40초 관측 중단, KSM 샘플 1회 지연, 복구·hold, 일부 Pod 장애/HPA, Redis terminating, recommend 0, prod/Job/다른 이름 제외, KSM 수집 장애·회복, 동시 장애를 확인한다. 실측 42초를 10초 샘플로 근사한 시험이며 전달 시간 자체는 실제 시험 대상이다.

## 실제 재시험 — EKS dev 한정

### 사전 조건
- 별도 승인, dev 시험 시간 확보 및 팀 공지, 배포/자동 증설/다른 장애 시험과 겹치지 않도록 조정. prod와 EKS 종료 작업 중에는 금지.
- GitOps 설정·실제 dev 워크로드 이름, HPA 및 기존 replicas, root/자식 앱 자동 동기화 상태를 기록한다. 임의의 영구 변경을 하지 않는다.
- 관측 앱 Sync 후 Prometheus Targets에서 kube-state-metrics up=1, 10초 수집, 신규 그룹 10초 확인. KSM 수집 샘플 수가 기존 대비 약 3배이므로 Prometheus TSDB 크기·디스크 사용량·보존 기간(3일/2GB 제한) 및 Prometheus/KSM 자원을 관측한다. 아래 PromQL에서 각 서비스가 1 이상인지 확인한다:
  - `ureka:dev_ready_pods:count`
  - `kube_pod_owner{namespace="dev",owner_kind="ReplicaSet",owner_is_controller="true"}`
  - `up{job="kube-state-metrics"}`
  - `ALERTS{alertname="DevServiceUnavailable"}`
- Alertmanager 신규 route 및 silence 여부를 확인한다. 실험 중 silence를 끈다. Discord 송수신 시간을 동일 시간대로 기록한다. 먼저 2분 이상 안정 상태를 확인한다. 테스트 계정/요청의 값이나 원문, 자격증명, 계정 ID는 결과에 기록하지 않는다.

### 시험 순서
| 시험 | 주입 / 확인 | 판정 |
|---|---|---|
| F1 단일 Pod | dev content Ready 1개 확인, 기존 12/15 장애 주입 절차의 Pod 삭제를 재현. 1초 HTTP 조회와 Pod/KSM 상태, firing 및 Discord를 함께 측정 | Ready 0 관측 구간 중 firing 및 Discord 도착 기록, 복구 후 RESOLVED 확인. 42초보다 짧은 실제 중단이면 지속 시간과 감지 여부 그대로 기록 |
| F1 2개 | content Ready 2개에서 1개 삭제 | 나머지 Ready 유지 시 신규 알림 없음 |
| F2 Redis | dev Redis만 Pod 삭제. 전용 시험 계정으로 로그인 영향 확인 | Ready 0이 충분히 지속되면 firing/Discord, 복구 후 RESOLVED; 짧아 감지 못 했으면 지속 시간 기록. 세션 소실은 알림과 별개 |
| F4 recommend | root/자식 자동 동기화를 기존 절차대로 일시 제어하고 dev recommend만 replicas=0 상태를 약 3분 유지, 추천 요청은 실패 및 복구 확인 | Pod가 없어도 신규 firing/Discord 및 복구 후 RESOLVED |
| 정상 배포/HPA | 기존 Ready Pod가 있는 정상 Rollout/증설을 확인 | 신규 전체 중단 알림 없음 |
| F5 | 별도 승인된 기존 F5 안전 절차 또는 기존 경고 증거 재확인 | 기존 PodRestarted/ContainerStuckWaiting/ScrapeTargetDown/PodNotReady 동작 유지; Ready Pod가 남으면 신규 알림 없음 |

각 시험을 한 번에 하나만 한다. F4 종료 시 원래 replica 수 및 자동 동기화 상태, F1 HPA의 원래 값, 모든 앱 Synced/Healthy와 Ready를 되돌리고 확인한다. Redis 시험은 dev 사용자 세션 소실에 대한 사전 동의가 필요하다. 오류가 복구되지 않으면 다음 시험을 중단하고 기존 배포·복구 절차를 이용한다. 실제 장애 주입 명령은 승인된 `drafts/phase3/급증-장애-시험-절차-1215.md`를 따르며 이 문서가 배포 실행 승인을 대체하지 않는다.

### 기록 양식
| 시험 | 실제 중단 시작/종료 | Ready 0 첫 수집 | pending/firing | Discord firing 도착 | Ready 복구 | Discord resolved | 판정/한계 |
|---|---|---|---|---|---|---|---|
| F1/F2/F4 | | | | | | | |

수집 시점 기준 탐지 지연, 사용자가 겪은 중단 시작 기준 탐지/전달 지연을 구분한다. 실제 Discord 알림이 복구 이후에 왔어도 기록하며, offline 통과만으로 실제 알림 수신을 완료로 표시하지 않는다.
