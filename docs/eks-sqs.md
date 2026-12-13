# EKS dev chat SQS 전달 (gitops#53)

EKS **dev**의 chat 요청 전달을 DB 폴링에서 SQS로 바꿔 시험하기 위한 구성과 절차다. prod는 DB 방식을 유지한다.
계약은 ureka-docs `architecture/02-chat-AI-오케스트레이션.md` 7절(docs#117), 코드는 ureka-chat의 SQS worker·outbox(chat#55)를 따른다.
계정 ID는 이 문서와 Git 어디에도 쓰지 않는다(아래 명령은 환경 변수·프로필로 받는다).

## 무엇이 만들어지나

| 구분 | 내용 | 위치 |
|---|---|---|
| 큐 | Standard `ureka-eks-chat-dev`: 수신 대기 20초, visibility 30초, 3회 수신 후 DLQ, 보관 1시간, SSE-SQS, HTTPS만 허용 | `infra/environments/eks/sqs.tf` |
| DLQ | `ureka-eks-chat-dev-dlq`: 보관 4일, SSE-SQS, 본 큐만 보낼 수 있음 | 같음 |
| IRSA | API `ureka-eks-chat-sqs-api`(`SendMessage`·`GetQueueAttributes`), worker `ureka-eks-chat-sqs-worker`(`ReceiveMessage`·`DeleteMessage`·`ChangeMessageVisibility`·`GetQueueAttributes`). 본 큐 ARN만, `dev` 네임스페이스의 `ureka-chat`·`ureka-chat-worker` 서비스계정만 믿음 | 같음 |
| ServiceAccount | chart 옵션 `serviceAccount.create`. 역할 ARN은 root 앱이 레지스트리 주소의 계정 ID로 조립해 넣음. Argo CD 프로젝트 `ureka-eks-dev`만 ServiceAccount를 허용(`chatSqs`가 켜진 환경, prod는 허용하지 않음) | `charts/ureka-backend`, `argocd/eks/apps` |
| 모드 | dev values의 `envOverrides.CHAT_WORKER_MODE: sqs`(api·worker 같은 값), 큐 주소는 root 앱이 넣음. 환경 스위치 `chatSqs`(dev만 true) | `environments/eks/dev`, `argocd/eks/apps/values.yaml` |

`scripts/check-charts.sh`가 api·worker 모드 일치, root 앱의 큐 주소·역할 주입(모드가 sqs일 때만), SQS 모드가 dev 밖에 없는지를 확인한다. 또 root 앱이 넣는 파라미터까지 반영해 렌더링한 자원(ServiceAccount 포함)이 Argo CD 프로젝트의 허용 목록 안에 있는지 대조한다(실제 클러스터 Sync는 확인하지 못했다).
큐는 EKS 스택에 있어 EKS를 끌 때 같이 지워진다(남는 것은 시험 메시지뿐). 켜기·끄기 도구의 허용 목록(`scripts/eks/lifecycle.py`)에 새 주소를 추가했다.

## 12/13 갱신: 지금 적용할 순서

아래 「반영 순서」와 「12/09 단계별 진행」은 chat 0006 전환을 함께 하던 때의 기록이다. 0005·0006은 dev에 이미 적용됐다. 지금은 다음 순서로 한다.

1. EKS 기동 뒤 새 chat 이미지를 **DB 모드로** 확인한다(PreSync Job `0007_agent_browser` 완료, chat·chat-worker Ready, 채팅 1건).
2. B절 1~2단계: 신규 접수 차단 → `PROCESSING` 0건, 미발행 outbox 0건.
3. 큐·DLQ·IAM 역할 확인(A절) 후 이 PR 병합 → B절 3~4단계.
4. 되돌릴 때는 D절의 정상 롤백(모드만 `db`)을 쓴다. D절의 이미지 되돌리기 순서는 0006 기준이며, 0007 이후의 이미지 되돌리기는 gitops#164 본문을 따른다.

## 반영 순서 (순서가 중요하다)

이 PR(values)은 모드(`sqs`)·큐 주소·IRSA 역할을 **한 번에** 켠다. 병합하는 순간 dev의 chat·chat-worker가 같은 모드(`sqs`)로 다시 뜬다. Argo CD는 켜질 때 gitops `main`을 바로 배포하므로, 병합 시점이 곧 배포 시점이다.

| 순서 | PR | 병합 시점 | 이유 |
|---|---|---|---|
| 1 | Terraform PR(큐·IRSA·허용 목록) | 기동 전 | 기동 때 infra 단계가 큐와 역할을 만든다(apply는 따로) |
| 2 | pause PR(`chore/eks-dev-chat-pause-replicas`, dev chat·chat-worker values에 `replicaCount: 0`) | 기동 전 | 기동해도 구 chat Pod가 처음부터 뜨지 않는다 |
| 3 | chat 이미지 PR(chat#66, 별도 세션) | 기동 뒤, 스냅샷·읽기 전용 점검·접수 차단·처리 중 0 확인·구 Pod 0개 확인 뒤 | 먼저 병합하면 점검·스냅샷 전에 0006이 실행된다. 이 PR이 `replicaCount: 0`을 지워 원래 수로 되돌린다 |
| 4 | 프런트 PR | 이미지 PR 직후 | 새 API와 맞는 클라이언트(상세는 이미지 PR 초안) |
| 5 | values PR(이 문서와 같은 PR) | 아래 1~2단계 확인이 모두 끝난 뒤 | 먼저 병합하면 기동 때부터 SQS 모드로 올라오고(큐가 없거나 이미지가 옛 버전이면 chat이 뜨지 못한다), 접수 차단·0건 확인 없이 전환된다 |

이미지 PR이 `replicaCount: 0`을 지우는 것을 놓치면 새 이미지로 올라가도 Pod가 0개로 남는다. 병합 전후에 `kubectl get pods`로 개수를 확인한다.

## 12/09 단계별 진행

점검 절차와 SQL은 점검 자료 폴더 `drafts/phase3/chat-0006-사전점검-1208/README.md`를 따른다. 그 문서는 작성자가 실제로 실행해 보지 못한 절차라고 밝히고 있으며, 아래도 기동 당일 확인 전까지는 모두 **미확인**이다.

### 1단계: 기동 → 스냅샷 → 점검 → 접수 차단 → 구 Pod 정리 → 이미지 병합 → DB 모드 확인 (values PR 병합 전)

현재 `main`의 옛 chat API·worker가 기동 직후 떠 있으면, 이미지 PR을 병합할 때 새 마이그레이션(0006)이 적용된 DB에서 옛 코드가 돌고 Argo CD 자동 Sync가 옛 Pod를 다시 만들 수도 있다. 그래서 pause PR(`replicaCount: 0`)을 **기동 전에** 병합해 구 Pod가 처음부터 뜨지 않게 하고, 이미지 병합 전에 접수를 막고 0개임을 확인한다.

1. [ ] EKS·RDS 기동. 옛 이미지가 지금 DB 상태에서 정상 기동하는지는 미확인이다(점검에는 지장 없음). [변경]
2. [ ] **EC2 dev 영향 확인(0006 적용 전)**: EKS dev와 EC2 dev는 같은 DB를 쓴다. `0006_multi_conversations`는 `chat.conversations`에 `title` 열을 추가·필수로 만들고 (`actor_id`, `persona_id`) 유일 제약을 없앤다. EC2 dev에 chat이 떠 있지 않은지 확인하고, 있으면 0006 전에 멈춘다. 옛 코드의 EC2 dev chat이 이 변경으로 깨지는지는 chat 담당 확인 전까지 미확인이다. [읽기]
3. [ ] **RDS 수동 스냅샷**(이름 예: `ureka-pre-chat0006-20261209`), 상태 `available`. RDS가 꺼진 상태에서 되는지는 미확인(안 되면 기동 후). [변경]
   - 스냅샷 **이후** 들어온 요청·대화는 스냅샷에 없다. 스냅샷 뒤에 접수를 허용하면, 롤백으로 스냅샷에서 되돌릴 때 그 데이터가 복구 지점에 없다. 그래서 4번 이후에는 신규 접수를 막는다.
4. [ ] **읽기 전용 사전 점검**(점검 자료의 SQL과 판정표): revision이 `0004_rating_eligibility` 또는 `0005_chat_outbox`, 제약·트리거 존재, 대화 수, 연결이 EKS 파드뿐. 하나라도 어긋나면 이미지 병합을 중단한다. [읽기]
5. [ ] **EC2·EKS dev 신규 접수 차단**(B절 1단계의 스위치 등). [변경]
6. [ ] **기존 요청 종료 확인**: 처리 중(`PROCESSING`) 요청 0건(B절 2단계 SQL의 첫 줄). 남으면 기다린다. [읽기]
7. [ ] **구 chat API·worker가 0개이고 재생성되지 않는지 확인**: 기동 전에 pause PR(`replicaCount: 0`)을 병합해 두었으므로 구 Pod는 처음부터 뜨지 않는다. `kubectl get pods`로 dev chat·chat-worker가 0개이고 다시 생기지 않는 것을 확인한다. **확인하지 못하면 이미지 PR을 병합하지 않는다.** (기동 당일 확인 전까지 미확인) [읽기]
8. [ ] **chat 이미지 PR 병합**(이 PR이 `replicaCount: 0`을 지워 원래 수로 되돌린다): PreSync Job이 `0005_chat_outbox`·`0006_multi_conversations`를 적용한다. alembic 버전이 `0006_multi_conversations`이고 `chat.chat_outbox`·`chat.sqs_metrics`가 있다. [읽기]
9. [ ] **새 API·worker와 클라이언트 확인**: `replicaCount`가 원래 수로 돌아와 Pod가 올라왔는지 확인하고(0개로 남으면 원복 누락), 두 workload가 `CHAT_WORKER_MODE=db`(기본값)로 Ready, 이미지 digest가 chat#66 승격 값이고 같다. 프런트·API 클라이언트가 새 API(0006 이후 대화 생성·요청/응답 형식)와 맞는지 확인한다. [읽기]
10. [ ] **제한된 DB 모드 시험**: 접수를 막은 상태에서 허용된 시험 요청만으로 기본 동작(채팅 1건 접수→결과, 기존 대화 제목, 새 대화, SSE)을 확인한다. 부하 시험은 접수 재개 범위를 정한 뒤에 한다. [읽기]
11. [ ] 큐·DLQ·IAM 역할이 만들어졌다(A절). [읽기]

### 2단계: SQS 전환 전 0건 확인

- [ ] 신규 접수는 1단계 5번에서 이미 막혀 있다(시험 중 풀었다면 다시 막는다. EC2 dev 유입·worker 포함). [변경]
- [ ] 처리 중 요청 0건, 미발행 outbox 0건(B절 2단계 SQL). 남으면 전환하지 않는다.

### 3단계: API·worker를 함께 SQS 모드로

- 이 PR 병합(자동 동기화). api·worker가 같은 모드·같은 큐로 다시 뜬다(B절 3~4단계). 한쪽만 바뀐 상태로 두지 않는다.

## 12/09 EKS 기동 후 확인 목록

표시: `[읽기]` 조회만, `[변경]` 클러스터·AWS를 바꾼다. AWS 명령은 `--profile ureka-admin --region ap-northeast-2`를 붙인다.

### A. 큐·역할 확인(1단계 8번, values PR 병합 전)

- [ ] 큐·DLQ 생성: `aws sqs get-queue-url --queue-name ureka-eks-chat-dev` 와 `...-dlq` 가 나온다. [읽기]
- [ ] 큐 속성: `aws sqs get-queue-attributes --queue-url "$URL" --attribute-names All` 에서 `ReceiveMessageWaitTimeSeconds=20`, `VisibilityTimeout=30`, `MessageRetentionPeriod=3600`, `SqsManagedSseEnabled=true`, `RedrivePolicy`의 `maxReceiveCount=3`. DLQ는 보관 `345600`. [읽기]
- [ ] IAM 역할 2개(API·worker 모두 `GetQueueAttributes` 포함. chat은 시작 때 큐 확인에 쓴다): 신뢰 정책의 `sub`가 `system:serviceaccount:dev:ureka-chat` / `...:ureka-chat-worker`, `aud`가 `sts.amazonaws.com`. [읽기]

### B. 전환(values PR 병합, docs#117 4단계) — 2~3단계 상세

1. **신규 접수 차단**: 사용자 없는 시간에 `paid_call_control.paused`를 켠다(장르 추천·페르소나 생성도 영향 받음). [변경]
2. **0건 확인**(두 값 모두 0이어야 한다. 남으면 전환 중단, 원래 모드에서 마감을 기다림). [읽기]
   ```sql
   SELECT count(*) FROM chat.chat_requests WHERE status = 'PROCESSING';
   SELECT count(*) FROM chat.chat_outbox WHERE expired_at IS NULL;
   ```
3. **같은 모드로 재시작**: values PR을 병합하면 dev는 자동 동기화로 chat(api)·chat-worker가 `sqs`로 다시 뜬다. 신규 접수가 차단된 상태이므로 두 workload 사이 짧은 시차는 허용된다. 확인:
   - [ ] 두 Deployment의 `CHAT_WORKER_MODE`가 모두 `sqs`, `CHAT_SQS_QUEUE_URL`이 같은 큐다. [읽기]
   - [ ] 두 Pod의 시작 로그에 큐 접근 실패가 없다(시작 때 `GetQueueAttributes`로 확인). [읽기]
   - [ ] IRSA 동작: Pod에 `AWS_ROLE_ARN`·`AWS_WEB_IDENTITY_TOKEN_FILE` 환경 변수와 `aws-iam-token` 볼륨이 있다. api는 큐 보내기만, worker는 받기·삭제만 된다(반대 권한은 거절). [읽기]
   - 중단 상태에서 메시지 전달 경로를 확인한 뒤 스위치를 해제한다. [변경]
4. **스모크**(스위치 해제 후): 실제 채팅 1건이 접수 → outbox → 큐 → worker → 결과(SSE)까지 가고, 큐가 비고 outbox가 0이다. [읽기]

### C. SQS 전환 검증(11/27 결정: 성능 비교는 생략)

- [ ] 전달: 요청이 한 번 처리되고 결과·사용량 차감이 한 번이다.
- [ ] 중복 방지: 같은 메시지가 두 번 오거나 API가 발행 직후 종료돼도 AI 호출과 차감이 한 번이다.
- [ ] worker 재시작·처리 기한 초과: 점유 후 종료된 요청은 기존 오류로 마감되고, 기한 지난 요청은 AI 호출 없이 마감된다.
- [ ] 재시도·DLQ: 3번 받아도 처리하지 못한 메시지가 DLQ로 가고, 요청은 기한 뒤 `FAILED / AI_TIMEOUT`으로 마감된다(DLQ 보관 4일). 시험 방법은 AI팀과 정한다.
- [ ] 사용자 결과·실패가 화면까지 전달된다.
- [ ] 지표: 큐 깊이·가장 오래된 메시지 나이·DLQ 수, chat의 발행 실패·재전달·미발행 outbox 건수. 알림 연결은 후속이다.

### D. 되돌리기

- 정상 롤백: **되돌리는 PR을 병합하기 전에** 접수 차단과 0건 확인을 끝낸다. 그다음 values PR을 되돌려(`CHAT_WORKER_MODE`를 `db`로) 병합하고, B의 1~3단계와 같은 순서·같은 0건 기준을 적용한다.
- 긴급 SQS → DB 롤백은 docs#117 4번 예외 절차를 따른다(운영자 승인 필요). DB → SQS 방향에는 적용하지 않는다.
- 0005는 테이블 추가라 DB 방식 이미지도 그대로 동작하지만, chat은 0003 이후 옛 이미지로 돌아갈 수 없다. 이미지는 이전 승인 이미지로만 되돌린다.
- **이미지까지 되돌릴 때**(0006·0005 이전 이미지)는 옛 이미지의 마이그레이션 Job이 새 버전을 몰라 실패하므로 `0006_multi_conversations` → `0005_chat_outbox` → `0004_rating_eligibility` 순서의 downgrade가 먼저 필요하다(0005는 두 표 삭제). 순서: 신규 접수 중지 → 진행 중 요청 종료 확인 → API·worker 중지 → dev DB 대상 재확인 → 새 이미지로 downgrade(명령에는 줄임말이 아니라 revision ID를 쓴다) → API·worker 이미지 동시 복원 → 정상 확인 뒤 접수 재개. SQS를 켠 뒤라면 대기 중인 outbox도 사라지므로 B의 0건 확인을 먼저 한다.
- **0006 downgrade 실패 가능성**: 0006은 (`actor_id`, `persona_id`) 유일 제약을 없애므로, 같은 회원·페르소나에 대화가 여러 개 생긴 뒤에는 downgrade가 유일 제약을 복원하는 단계에서 실패한다. 이때는 새 스키마와 호환되는 이미지를 유지하거나 복구하는 쪽, 또는 검증된 백업 복원 중 무엇을 할지 운영자가 정한다. 별도 승인과 백업 없이 대화를 삭제하거나 병합하지 않는다.
- **RDS 스냅샷은 제자리 복원에 쓰지 않는다.** 스냅샷은 인스턴스 전체(dev·prod DB 모두)라서 그 인스턴스로 복원하면 prod DB도 스냅샷 시점으로 돌아간다. 새 인스턴스로 복원해 필요한 데이터만 옮기는 방식을 운영자가 판단한다. 스냅샷 이후의 데이터는 복구 지점에 없다.

### E. 끝낼 때

- [ ] EKS 종료 도구가 새 큐·역할 삭제를 허용 목록 안에서 처리하고 잔존 검사(`Project=ureka, Stack=eks` 태그)에 큐가 남지 않는다.
- [ ] 결과(전달·중복 방지·DLQ 확인 내용)를 종료 전에 저장한다.
