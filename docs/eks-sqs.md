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
| ServiceAccount | chart 옵션 `serviceAccount.create`. 역할 ARN은 root 앱이 레지스트리 주소의 계정 ID로 조립해 넣음 | `charts/ureka-backend`, `argocd/eks/apps` |
| 모드 | dev values의 `envOverrides.CHAT_WORKER_MODE: sqs`(api·worker 같은 값), 큐 주소는 root 앱이 넣음. 환경 스위치 `chatSqs`(dev만 true) | `environments/eks/dev`, `argocd/eks/apps/values.yaml` |

`scripts/check-charts.sh`가 api·worker 모드 일치와 root 앱의 큐 주소·역할 주입(모드가 sqs일 때만)을 확인한다.
큐는 EKS 스택에 있어 EKS를 끌 때 같이 지워진다(남는 것은 시험 메시지뿐). 켜기·끄기 도구의 허용 목록(`scripts/eks/lifecycle.py`)에 새 주소를 추가했다.

## 반영 순서 (순서가 중요하다)

이 PR(values)은 모드(`sqs`)·큐 주소·IRSA 역할을 **한 번에** 켠다. 병합하는 순간 dev의 chat·chat-worker가 같은 모드(`sqs`)로 다시 뜬다. 그래서 이미지와 모드 전환을 아래 순서로 나눈다.

1. **chat 이미지 PR**(chat#66 이미지, 별도 세션): dev chat·chat-worker를 올린다. 모드 설정이 없어 DB 방식으로 동작한다. 마이그레이션 Job(PreSync)이 `0005_chat_outbox`, `0006_multi_conversations`를 적용한다.
2. **Terraform PR**(큐·IRSA·허용 목록): 병합 뒤 EKS 기동 때 infra 단계가 큐와 역할을 만든다.
3. **values PR**(이 문서와 같은 PR): 아래 **1단계 확인이 모두 끝난 뒤에만** 병합한다. 먼저 병합하면 기동 때부터 SQS 모드로 올라오고(큐가 없으면 chat이 시작 때 큐 확인에 실패해 뜨지 못한다), 신규 접수 차단·0건 확인 없이 전환된다.

## 12/09 두 단계 진행

### 1단계: 이미지를 DB 모드로 올리고 확인 (values PR 병합 전)

- [ ] **EC2 dev 영향 확인(0006 적용 전)**: EKS dev와 EC2 dev는 같은 DB를 쓴다. `0006_multi_conversations`는 `chat.conversations`에 `title` 열을 추가·필수로 만들고 (`actor_id`, `persona_id`) 유일 제약을 없앤다. 옛 코드의 EC2 dev chat이 이 변경으로 깨지지 않는지 chat 담당에게 확인한다. 시험 중에는 EC2 dev의 chat 유입과 worker를 멈출 수 있어야 한다(멈추는 방법·담당 확인).
- [ ] 마이그레이션 Job 성공, alembic 버전이 `0006_multi_conversations`(그 아래 `0005_chat_outbox` 적용 포함), `chat.chat_outbox`·`chat.sqs_metrics` 테이블 존재. [읽기]
- [ ] chat·chat-worker가 `CHAT_WORKER_MODE=db`(기본값)로 Ready, 이미지 digest가 chat#66 승격 값과 같고 두 workload가 같다. [읽기]
- [ ] DB 방식 기본 동작(채팅 1건 접수→결과)과 부하 시험 정상. [읽기]
- [ ] 큐·DLQ·IAM 역할이 만들어졌다(아래 A절). [읽기]

### 2단계: 신규 접수 차단과 0건 확인

- [ ] 신규 채팅 요청 차단(B절 1단계). EC2 dev 쪽 유입·worker도 같이 멈춘다. [변경]
- [ ] 처리 중 요청 0건, 미발행 outbox 0건(B절 2단계 SQL). 남으면 전환하지 않는다.

### 3단계: API·worker를 함께 SQS 모드로

- 이 PR 병합(자동 동기화). api·worker가 같은 모드·같은 큐로 다시 뜬다(B절 3~4단계). 한쪽만 바뀐 상태로 두지 않는다.

## 12/09 EKS 기동 후 확인 목록

표시: `[읽기]` 조회만, `[변경]` 클러스터·AWS를 바꾼다. AWS 명령은 `--profile ureka-admin --region ap-northeast-2`를 붙인다.

### A. 기동 직후(values PR 병합 전, DB 방식) — 1단계에 포함

- [ ] 큐·DLQ 생성: `aws sqs get-queue-url --queue-name ureka-eks-chat-dev` 와 `...-dlq` 가 나온다. [읽기]
- [ ] 큐 속성: `aws sqs get-queue-attributes --queue-url "$URL" --attribute-names All` 에서 `ReceiveMessageWaitTimeSeconds=20`, `VisibilityTimeout=30`, `MessageRetentionPeriod=3600`, `SqsManagedSseEnabled=true`, `RedrivePolicy`의 `maxReceiveCount=3`. DLQ는 보관 `345600`. [읽기]
- [ ] IAM 역할 2개(API·worker 모두 `GetQueueAttributes` 포함. chat은 시작 때 큐 확인에 쓴다): 신뢰 정책의 `sub`가 `system:serviceaccount:dev:ureka-chat` / `...:ureka-chat-worker`, `aud`가 `sts.amazonaws.com`. [읽기]
- [ ] 마이그레이션 적용: 위 1단계의 alembic 버전·테이블 확인과 같다. [읽기] (조회 경로는 기동 당일 사용하는 DB 접속 방법으로)
- [ ] chat·chat-worker가 `CHAT_WORKER_MODE=db`로 Ready이고 DB 방식 부하 시험이 정상이다. [읽기]
- [ ] 이미지가 두 workload에서 같은 digest다. [읽기]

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

- 정상 롤백: values PR을 되돌려(`CHAT_WORKER_MODE`를 `db`로) 병합하고, B의 1~3단계와 같은 순서·같은 0건 기준을 적용한다.
- 긴급 SQS → DB 롤백은 docs#117 4번 예외 절차를 따른다(운영자 승인 필요). DB → SQS 방향에는 적용하지 않는다.
- 0005는 테이블 추가라 DB 방식 이미지도 그대로 동작하지만, chat은 0003 이후 옛 이미지로 돌아갈 수 없다. 이미지는 이전 승인 이미지로만 되돌린다.
- **이미지까지 되돌릴 때**(0006·0005 이전 이미지)는 옛 이미지의 마이그레이션 Job이 새 버전을 몰라 실패하므로 `0006_multi_conversations` → `0005_chat_outbox` → `0004_rating_eligibility` 순서의 downgrade가 먼저 필요하다(0005는 두 표 삭제, 0006은 대화 제약·제목 열 되돌림이라 대화가 여러 개 생겼다면 데이터 확인이 필요하며 chat 담당과 정한다). 순서: 신규 접수 중지 → 진행 중 요청 종료 확인 → API·worker 중지 → dev DB 대상 재확인 → 새 이미지로 downgrade(명령에는 줄임말이 아니라 revision ID를 쓴다) → API·worker 이미지 동시 복원 → 정상 확인 뒤 접수 재개. SQS를 켠 뒤라면 대기 중인 outbox도 사라지므로 B의 0건 확인을 먼저 한다.

### E. 끝낼 때

- [ ] EKS 종료 도구가 새 큐·역할 삭제를 허용 목록 안에서 처리하고 잔존 검사(`Project=ureka, Stack=eks` 태그)에 큐가 남지 않는다.
- [ ] 결과(전달·중복 방지·DLQ 확인 내용)를 종료 전에 저장한다.
