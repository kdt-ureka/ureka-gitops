# k6 부하 시나리오

k6는 **가상 사용자 여러 명이 동시에 서비스를 쓰는 상황을 흉내 내는 도구**다. 스크립트에 "누가, 무엇을, 얼마나"를 적어 실행하면 끝날 때 숫자를 준다.

- **RPS**: 1초에 처리한 요청 수
- **p95**: 요청 100건 중 95번째로 느린 응답 시간. "대부분의 사용자가 이 시간 안에 응답을 받는다"는 뜻
- **에러율**: 실패한 요청의 비율

이 숫자가 Phase 4 부하 보고서(ureka-docs#78)에 들어간다. 이슈: gitops#54(이 스크립트) → #55(1차 측정) → #57(2차).

## 시나리오

| 이름 | 하는 일 | API | LLM 비용 |
|---|---|---|---|
| `browse` | 작품 조회: TOP 10 → 상세 → 비슷한 작품 → 검색 | API-CONTENT-010·002·011·003 | 없음 |
| `login` | 로그인 반복 | API-AUTH-007 | 없음 |
| `recommend` | 추천 상담: 로그인 → 페르소나·장르 고르기 → 장르 기반 추천 | API-CHAT-004, API-CONTENT-001, API-CHAT-008 | **있음** |
| `chat` | 채팅: 로그인 → 메시지 전송, 답이 끝날 때까지 기다림(SSE) | API-CHAT-011·014 | **있음** |
| `limit` | 하루 한도를 넘긴 요청이 429로 막히는지 확인 | API-CHAT-016 + 008 또는 014 | 조건부 |

경로와 요청 모양은 `ureka-docs/api/ureka_API명세서_v1.0.md`를 따른다.

## 실행

```bash
cd loadtest/k6

# 1) 끝까지 도는지만 확인 (가상 사용자 1명, 몇 번). LLM은 부르지 않는다.
k6 run -e BASE_URL=http://localhost:3000 -e ACCOUNTS_FILE=accounts.json main.js

# 2) 실제 측정: 작품 조회 10명 + 로그인 5명, 30초 올리고 2분 유지
k6 run -e BASE_URL=https://<dev 주소> -e ACCOUNTS_FILE=accounts.json \
  -e PROFILE=load -e SCENARIOS=browse,login -e SUMMARY_FILE=results/1차-browse-login.json main.js

# 3) 채팅: 가상 사용자 1명이 3번만 (LLM 3번)
k6 run -e BASE_URL=https://<dev 주소> -e ACCOUNTS_FILE=accounts.json -e SCENARIOS=chat main.js
```

`SUMMARY_FILE`을 쓰려면 `results/` 폴더를 먼저 만든다(`mkdir -p results`). 이 폴더와 `accounts.json`은 Git에 올라가지 않는다.

### 옵션 (모두 `-e 이름=값`)

| 이름 | 기본값 | 뜻 |
|---|---|---|
| `BASE_URL` | `http://localhost:3000` | 대상 주소. `/api/*`를 각 서비스로 넘기는 주소 하나(프론트 nginx, ALB). 서비스에 직접 붙을 때만 `AUTH_URL`·`CONTENT_URL`·`CHAT_URL` |
| `SCENARIOS` | `browse,login` | 돌릴 시나리오. LLM을 부르는 것은 이름을 직접 적어야 돈다 |
| `PROFILE` | `smoke` | `smoke`=1명이 3번, `load`=천천히 올려 유지. `browse`·`login`에만 적용 |
| `BROWSE_VUS` / `LOGIN_VUS` | 10 / 5 | `load`일 때 가상 사용자 수 |
| `RAMP_UP` / `HOLD` / `RAMP_DOWN` | 30s / 2m / 15s | `load`일 때 올리는·유지하는·내리는 시간 |
| `ACCOUNTS_FILE` | 없음 | 시험 계정 JSON. 또는 `TEST_LOGIN_ID`+`TEST_PASSWORD`로 1개 |
| `CHAT_VUS` / `CHAT_CALLS` | 1 / 3 | 채팅 가상 사용자 수(2 이하)와 **전체 호출 횟수** |
| `RECOMMEND_VUS` / `RECOMMEND_CALLS` | 1 / 3 | 추천 가상 사용자 수와 **전체 호출 횟수** |
| `LLM_MAX_CALLS` | 20 | 한 번 실행에서 허용하는 LLM 호출 수. 계획한 합이 넘으면 **시작하지 않는다** |
| `CREATE_PERSONA` | 꺼짐 | `1`이면 페르소나가 없는 계정에 만들어 준다. 계정당 LLM 1번, 상한에 포함 |
| `LIMIT_TARGET` | `recommend` | 한도 확인 대상. `recommend`(10회) 또는 `chat`(30회) |
| `LIMIT_MAX_PAID_CALLS` | 0 | 한도 확인이 한도를 채우려고 써도 되는 유료 호출 수 |
| `SUMMARY_FILE` | 없음 | 전체 결과를 남길 JSON 파일 |

## 결정 1: 시험 계정은 미리 만들어서 넘긴다

가입은 인증 메일과 봇 확인(Turnstile)을 거쳐야 해서 k6가 계정을 만들 수 없다. 그래서 **미리 만든 계정을 파일로 받는다.**

- `accounts.example.json`을 `accounts.json`으로 복사해 채운다. 비밀번호가 들어가므로 Git에 올리지 않는다(`.gitignore`에 있음).
- `"use": "limit"` 계정은 `limit` 시나리오만 쓴다. 정상 부하 계정과 섞이지 않는다.
- 가상 사용자는 계정을 번갈아 쓴다. `chat`은 같은 계정으로 동시에 보내면 409가 나서 **가상 사용자마다 계정 1개**가 필요하다.
- 한도는 회원당 하루 채팅 30회, 장르 추천 10회(KST 자정에 초기화). 계정 1개로 하루에 그만큼만 돌 수 있다.
- 여기서 페르소나는 **회원이 온보딩에서 만든 커스텀 페르소나 하나**를 말한다. 시스템 페르소나(렉캉이)는 1차 범위에서 빠졌고(11/13 회의, frontend#54) 대본도 쓰지 않는다. 화면 문구는 '유레카 AI'로 바뀌는 중이다(frontend PR #120, 12/08 기준 병합 전).
- **추천·채팅은 계정에 페르소나가 있어야 한다.** 없으면 채팅은 404, 추천은 400이 난다. 스크립트가 먼저 확인하고, 없으면 어느 계정인지 알려 주고 그 계정은 부르지 않는다.
- EKS dev: SQL을 쓰지 않는다. 화면에서 가입하고 추천 설정(페르소나 만들기)까지 끝낸 계정을 `accounts.json`에 적는다. 또는 `CREATE_PERSONA=1`로 k6가 만들게 한다(계정당 LLM 1번).

### 로컬에서 준비하기 (로컬 전용)

`ureka-local` 도커를 띄운 뒤, 이 순서로 한다. 각 파일 맨 위에 명령이 있다.

1. `local-test-accounts.example.sql` → 계정 6개(`k6user01`~`05`, `k6limit01`)
2. `local-test-personas.example.sql` → 그 계정들의 페르소나. 로컬은 AI가 꺼져 있어 API로는 만들 수 없다(503 `AI_UNAVAILABLE`)
3. `accounts.example.json`을 `accounts.json`으로 복사하고 1번에서 준 비밀번호를 적는다

12/08 기준 `ureka-local`의 compose에는 chat의 `RECOMMEND_COMPLETION_RESERVE_SECONDS`가 없다. 이 값이 없으면 chat `/readyz`가 503이고 추천이 503 `COMMON_SERVICE_UNAVAILABLE`로 실패한다. `ureka-local`이 고쳐지기 전까지는 덮어쓰기 파일로 값을 준다:

```bash
cat > /tmp/k6-override.yml <<'EOF'
services:
  ureka-chat:
    environment: { RECOMMEND_COMPLETION_RESERVE_SECONDS: "2" }
  chat-worker:
    environment: { RECOMMEND_COMPLETION_RESERVE_SECONDS: "2" }
EOF
docker compose -f compose.yml -f /tmp/k6-override.yml up -d ureka-chat chat-worker
```

## 결정 2: LLM 비용은 "횟수"로 막는다

추천 1번·채팅 1번은 LLM 호출 1번이다. 정확히는 chat이 recommend 서비스를 부르고, recommend가 LLM(Gemini)을 부른다(chat `rag_result.py` → `/internal/v1/recommendations`). 대본은 이것을 "유료 요청 1번"으로 세고, recommend 안에서 LLM을 몇 번 부르는지는 세지 않는다. 추천·채팅 숫자가 나쁘면 chat과 함께 recommend도 본다. 보통 부하 시험처럼 "2분 동안 계속"으로 돌리면 몇 번 불릴지 알 수 없다. 그래서:

0. 호출 1번의 종류는 셋이다: 추천, 채팅, 페르소나 만들기.
1. **기본 실행은 LLM을 부르지 않는다.** `SCENARIOS`에 `recommend`·`chat`·`limit`을 직접 적어야 돈다.
2. **시간이 아니라 횟수로 돈다.** `CHAT_CALLS=3`이면 가상 사용자가 몇 명이든 합쳐서 딱 3번이다(k6 `shared-iterations`).
3. **실행 전체 상한이 있다.** 계획한 호출 수의 합이 `LLM_MAX_CALLS`(기본 20)를 넘으면 요청을 하나도 보내지 않고 멈춘다. 더 필요하면 비용을 확인하고 숫자를 직접 올린다.
4. 채팅 가상 사용자는 2명까지다.
5. 서버 쪽 회원 하루 한도(30회·10회)가 그 뒤의 안전장치다.

끝나면 "서버가 접수한 LLM 호출: N건"이 나온다. 이 숫자로 비용을 확인한다.

## 한도에 막힌 것과 고장을 따로 센다

- **429(한도 초과)는 에러율에 넣지 않는다.** 서버가 의도대로 막은 것이라 `limited_responses`로 따로 센다.
- 에러율은 k6 기준 그대로 **보낸 요청 전체로 나눈다**(정상 + 고장 + 한도에 막힘). 429는 나누는 수에는 남고, 고장 쪽에서만 빠진다. 예: 20건 중 정상 16, 429 3, 고장 1이면 1 ÷ 20 = 5%.
- 그래서 **한도에 막힌 응답이 많으면 에러율이 실제보다 낮게 보인다.** 예: 100건 중 90건이 429이고 고장이 1건이면 1%로 나오지만, 실제로 처리한 10건 기준으로는 10%다. 결과를 읽을 때 `limited_responses`가 0이 아니면 에러율을 그대로 믿지 말고 계정 한도부터 본다.
- 그 밖의 4xx·5xx는 에러율에 들어간다. 긴급 중단(503 `CHAT_PAID_CALLS_PAUSED`)도 여기 들어가니, 채팅 에러율이 높으면 콘솔의 오류 코드를 먼저 본다.
- 채팅은 접수(200) 뒤에 실패할 수 있다. 이 경우는 `chat_stream_errors`로 센다.

`limit` 시나리오는 남은 한도를 읽고(API-CHAT-016), 남은 만큼 보낸 뒤 그다음 요청이 `429 CHAT_DAILY_LIMIT_EXCEEDED`인지 본다. 한도를 채우는 호출도 유료라서 `LIMIT_MAX_PAID_CALLS`(기본 0)보다 많이 남았으면 아무것도 부르지 않고 실패로 끝낸다. AI가 꺼진 로컬에서 이렇게 돌린다:

```bash
k6 run -e ACCOUNTS_FILE=accounts.json -e SCENARIOS=limit -e LIMIT_MAX_PAID_CALLS=10 main.js
```

## 결과 읽기

끝나면 시나리오별 표(요청 수, RPS, p95, 에러율, 판정)가 나온다.

- 판정 기준은 `main.js` 맨 위 `P95_LIMIT_MS`, `ERROR_RATE_LIMIT`에 있다. **1차 측정 전에 잡은 값**이라 12/09 측정 뒤 고친다.
- 추천·채팅의 기준 15초는 전체 처리 기한이다. p95 5초는 "측정 목표"라서 표의 p95 값으로 따로 비교한다.
- 채팅의 응답 시간은 **답변이 다 올 때까지** 걸린 시간이다(k6는 SSE를 끝까지 받은 뒤 한 번에 본다).
- RPS는 "요청 수 ÷ 전체 실행 시간"이다. DB 방식과 SQS 방식을 비교할 때는 같은 옵션으로 각각 돌린다.

## 부하 중에 서버 쪽에서 볼 곳 (EKS dev, 12/08 gitops main `4af197e` 기준)

k6 숫자는 "사용자가 느낀 것"만 알려 준다. 병목 위치(#55, docs#78의 완료 기준)는 서버 쪽을 같이 봐야 쓸 수 있다. k6를 돌리는 동안 Grafana를 같은 시간 범위로 열어 둔다.

| 볼 것 | 어디서 | 지금 되나 |
|---|---|---|
| 모든 Pod의 CPU·메모리·재시작 (auth, content, chat, chat-worker, recommend 포함) | Grafana "Ureka 서비스 상태" | 된다 (cadvisor·kube-state-metrics) |
| auth·content 평균 응답 시간, 5xx 비율 | Grafana "Ureka 지연·비용" | 된다 (dev만 수집) |
| chat 응답 시작 시간, 밀린 작업 수, AI 호출 수·실패율·토큰 | Grafana "Ureka 지연·비용", "Ureka LLM 사용량" | **안 된다.** EKS는 `appMetrics.chatEnabled: false`다(`environments/eks/observability/values.yaml`) |
| recommend 앱 지표 | 없음 | 수집 설정이 없다. Pod CPU·메모리만 보인다 |
| 서비스 로그(에러 내용) | CloudWatch Logs `/ureka/eks/app` (Fluent Bit, gitops#46) | 설정은 있다. 실제로 쌓이는지는 확인하지 않았다 |
| 요청 추적(trace) | 없음 | Tempo 같은 것이 없다 |

주의할 점:

- Grafana의 응답 시간은 **평균**이다. p95는 k6 표에서 본다. chat의 시간은 "응답 시작까지"이고 SSE가 끝날 때까지가 아니다(`docs/ec2-observability.md`).
- chat 지표가 꺼져 있어서, 채팅 길(DB 방식과 SQS 방식 비교)의 병목은 지금 설정으로는 Pod CPU·메모리와 로그로만 볼 수 있다. 비교 전에 chat 지표를 켤지 준혁님과 정한다.
- **12/09 기동 직후 EKS dev의 chat·chat-worker는 Pod 0개다**(gitops#146, DB 점검 동안 임시). chat 이미지 승격 PR이 병합되어 원래대로 돌아오기 전에는 `chat`·`recommend`·`limit` 장면을 돌릴 수 없다. `browse`·`login`은 그 전에도 돌릴 수 있다.
- #55 머리말에 "S9에 EKS를 켤지, EC2에서 할지 준혁님 확인 필요"가 남아 있다. 어디서 돌리는지에 따라 `BASE_URL`과 위 표가 달라진다.

## 실제 화면과 다른 점 (12/08, frontend main `c4a1e61` 기준)

대본은 화면이 부르는 API를 전부 따라 하지 않는다. 숫자를 읽을 때 이 차이를 같이 본다.

| 화면 | 실제 화면이 부르는 것 | 대본 | 뜻 |
|---|---|---|---|
| 홈 | TOP 10 1번에 더해, 모음의 작품 10개마다 검색 1번 + 상세 1번(`features/home/api.ts`), 공지 조회 | TOP 10 1번 | 실제 홈 한 번이 대본의 `browse` 한 번보다 훨씬 무겁다. 검색 API가 특히 많이 불린다 |
| 비회원 | 처음에 비회원 토큰을 받는다(`guest-tokens`, 봇 확인 포함) | 토큰 없이 조회 | 비회원 토큰 발급은 재지 않는다. 봇 확인 때문에 k6로는 못 한다 |
| 로그인 뒤 | 내 정보(`users/me`), 약관 변경 확인, 토큰 갱신 | 로그인 1번 | auth의 로그인 뒤 조회는 재지 않는다 |
| 채팅 화면 | 대화 목록 전체, 메시지 조회, 한도 조회, 그 뒤 전송 | 대화 목록 1건 조회, 전송 | 채팅 화면에 들어올 때의 조회 부하는 재지 않는다 |
| 검색 화면 | 인기 검색어, 최근 검색어 읽기·저장 | 검색 1번 | 최근 검색어 저장(쓰기)은 재지 않는다 |
| 그 밖 | 보러 가기 기록, 관심 없음 | 없음 | 재지 않는다 |

이 차이 때문에 "가상 사용자 N명"은 "실제 사용자 N명"이 아니다. 12/09 DB vs SQS 비교는 채팅 전송 길만 보면 되므로 지금 대본으로 충분하다. 홈·검색의 실제 한계를 보려면 홈 장면에 검색+상세 반복을 넣어야 한다(아직 안 함).

## 확인한 것과 못 한 것 (12/08, 로컬 도커, k6 v2.4.0)

확인함:

| 실행 | 결과 |
|---|---|
| `browse,login` smoke | 요청 15건, 에러 0%, 끝까지 돎 |
| `browse,login` load (5명+2명, 30초) | 요청 139건, 에러 0% |
| `chat,recommend` 2번씩 | 채팅은 `done` 이벤트까지, 추천은 201. 접수된 호출 4건으로 셈 |
| `limit` 허락 0번 | 유료 호출 없이 멈춤 |
| `limit` 10번 허락 | 10번 접수 뒤 11번째가 429. 에러율 0%, 한도에 막힌 응답 1건 |
| `CHAT_CALLS=50` | 상한 20을 넘어 시작하지 않음 |
| 계정·페르소나 SQL | 둘 다 실행됨. 넣은 계정으로 로그인·한도 조회·추천·채팅이 됨 |

못 함:

- **실제 AI로는 돌려 보지 않았다.** 로컬은 AI가 꺼져 있어 가짜 응답이다. 그래서 응답 시간 숫자는 의미가 없고, 실제 AI의 실패(시간 초과 등)가 어떻게 세어지는지는 12/09 EKS dev에서 처음 본다.
- `CREATE_PERSONA=1`의 성공 경로(로컬은 AI가 꺼져 있어 503).
- 페르소나가 없을 때의 실패는 확인했다(채팅 404, 추천 400).
- EKS dev 주소로는 돌려 보지 않았다.
