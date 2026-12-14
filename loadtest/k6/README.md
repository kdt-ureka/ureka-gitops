# k6 부하 시나리오

k6는 **가상 사용자 여러 명이 동시에 서비스를 쓰는 상황을 흉내 내는 도구**다. 스크립트에 "누가, 무엇을, 얼마나"를 적어 실행하면 끝날 때 숫자를 준다.

- **RPS**: 1초에 처리한 요청 수
- **p95**: 요청 100건 중 95번째로 느린 응답 시간. "대부분의 사용자가 이 시간 안에 응답을 받는다"는 뜻
- **p99**: 100건 중 99번째로 느린 응답 시간. p95는 괜찮은데 p99만 나쁘면 "가끔 아주 느린 요청이 있다"는 뜻
- **에러율**: 실패한 요청의 비율

이 숫자가 Phase 4 부하 보고서(ureka-docs#78)에 들어간다. 이슈: gitops#54(이 스크립트) → #55(1차 측정) → #57(2차).

## 시나리오

| 이름 | 하는 일 | API | LLM 비용 |
|---|---|---|---|
| `browse` | 작품 조회: 홈 화면(입력 선택지, TOP 10, 제목 10개 검색, 맞은 작품 상세) → 작품 상세·비슷한 작품 → 검색 화면(인기 검색어, 검색) | API-CONTENT-001·010·003·002·011, 인기 검색어 | 없음 |
| `login` | 로그인 → 내 정보 조회 → 로그아웃 | API-AUTH-007, `users/me`, `logout` | 없음 |
| `chatview` | 채팅 화면 열기: 로그인 → 페르소나 → 대화 목록 → 메시지 목록 → 남은 한도. 메시지는 보내지 않는다 | API-CHAT-004·011·016, 메시지 목록 | 없음 |
| `recommend` | 추천 상담: 로그인 → 페르소나·장르 고르기 → 장르 기반 추천 | API-CHAT-004, API-CONTENT-001, API-CHAT-008 | **있음** |
| `chat` | 채팅: 로그인 → 메시지 전송, 답이 끝날 때까지 기다림(SSE) | API-CHAT-011·014 | **있음** |
| `limit` | 하루 한도를 넘긴 요청이 429로 막히는지 확인 | API-CHAT-016 + 008 또는 014 | 조건부 |

경로와 요청 모양은 `ureka-docs/api/ureka_API명세서_v1.0.md`를 따른다.

## 실행

```bash
cd loadtest/k6

# 1) 끝까지 도는지만 확인 (가상 사용자 1명, 몇 번). LLM은 부르지 않는다.
k6 run -e BASE_URL=http://localhost:3000 -e ACCOUNTS_FILE=accounts.json main.js

# 2) 평소 부하: 작품 조회 10명 + 로그인 5명 + 채팅 화면 5명, 30초 올리고 2분 유지
k6 run -e BASE_URL=<대상 주소> -e ACCOUNTS_FILE=accounts.json \
  -e PROFILE=load -e SCENARIOS=browse,login,chatview -e SUMMARY_FILE=results/load.json main.js

# 3) 한계 찾기(stress): 10 → 20 → 40 → 80명으로 계단처럼 올린다. 시나리오는 하나씩 돌린다.
k6 run -e BASE_URL=<대상 주소> -e ACCOUNTS_FILE=accounts.json -e PROFILE=stress -e STEPS=10,20,40,80 \
  -e SCENARIOS=browse -e RUN_LABEL=baseline -e SUMMARY_FILE=results/baseline-browse-stress.json main.js
#    갑자기 몰림(spike), 오래 돌리기(soak)는 PROFILE만 바꾼다.

# 4) 채팅: 가상 사용자 1명이 3번만 (LLM 3번)
k6 run -e BASE_URL=<대상 주소> -e ACCOUNTS_FILE=accounts.json -e SCENARIOS=chat main.js
```

EKS dev는 공개 주소가 없다(`docs/eks-public.md`). 맥에서 돌릴 때는 `kubectl port-forward`로 연 주소를 `BASE_URL`에 준다. port-forward는 통로가 좁아서 큰 부하를 걸면 서버가 아니라 통로가 먼저 막힌다. 그래서 port-forward로는 작은 부하만 건다.

급증(`spike`)·장시간(`soak`)·한계(`stress`) 시험은 아래 "EKS 안에서 돌리기"로 한다. port-forward는 중간에 끊길 수도 있어 30분짜리에 맞지 않는다.

`SUMMARY_FILE`을 쓰려면 `results/` 폴더를 먼저 만든다(`mkdir -p results`). 이 폴더와 `accounts.json`은 Git에 올라가지 않는다.

### EKS 안에서 돌리기

k6를 전용 네임스페이스 `loadtest`에서 Job으로 돌린다. 파일은 `environments/eks/dev/load/`에 있고, Argo CD에 넣지 않아 손으로 적용할 때만 생긴다. 명령은 저장소 맨 위 폴더에서 실행한다.

스팟 노드 올리고 내리기 (`infra/environments/eks`):

1. 비공개 EKS `terraform.tfvars`에 `loadtest_nodes = 1`을 넣는다.
2. [scripts/eks/README.md](../../scripts/eks/README.md)의 `operate.py plan` → `plan.log`에 `aws_eks_node_group.loadtest[0]` 생성 1건만 있는지 확인 → `apply`.
3. `kubectl --context ureka-eks get nodes -L ureka.io/pool`에 `loadtest` 노드가 Ready인지 본다.
4. 시험이 끝나면 `loadtest_nodes = 0`으로 바꿔 같은 방법으로 plan(변경 1건)·apply 한다. **줄을 지우면 삭제 plan이 되어 도구가 거부한다.** 그룹은 EKS를 끌 때 함께 지워진다.

내리는 순서: 결과 저장 → 실행 중인 k6 Job이 없는지 확인하고 삭제 → `loadtest_nodes = 0` 적용 → 노드가 사라졌는지 확인. 노드를 줄이면 실행 중인 시험은 보존되지 않는다. 이 노드의 로그는 CloudWatch로 수집하지 않으므로 k6 출력은 파일로 저장한다.

EKS를 다시 켤 때 `loadtest_nodes` 줄이 남아 있으면 그 값대로 만들어진다. 시험이 없으면 0으로 둔다.

시작 전에 확인할 것:

- k6용 스팟 노드가 떠 있다. 라벨·taint가 `k6-job.yaml`의 `nodeSelector`·`tolerations`와 같아야 한다.
- 시험 계정을 `loadtest/k6/accounts.json`에 적었다("EKS dev에서 준비하기").
- 시험하는 동안 이미지 변경 PR을 병합하지 않는다(카나리가 시작되면 결과가 섞인다).
- **prod를 쓰는 사람이 없는 시간이다.** dev와 prod는 같은 RDS 한 대를 쓴다(논리 DB만 다르다). dev에 건 부하로 prod도 느려지거나 DB 접속이 거부될 수 있다.
- AWS 콘솔에서 RDS의 CPU와 연결 수(`DatabaseConnections`) 그래프를 열어 둔다. 시험 전 값을 적고, 시험하는 동안 같이 본다.

1) 자리와 문을 만든다.

```bash
kubectl --context ureka-eks apply -f environments/eks/dev/load/k6-setup.yaml
```

2) 대본과 계정을 넣는다. 계정은 Git이 아니라 이 명령으로만 들어간다.

```bash
kubectl --context ureka-eks -n loadtest create configmap k6-scripts --from-file=loadtest/k6/main.js --from-file=loadtest/k6/lib/
```

```bash
kubectl --context ureka-eks -n loadtest create secret generic k6-accounts --from-file=accounts.json=loadtest/k6/accounts.json
```

3) 이번에 돌릴 크기를 정하고 시작한다. 처음은 `smoke`로 길이 맞는지만 본다.

```bash
kubectl --context ureka-eks -n loadtest create configmap k6-run --from-literal=PROFILE=smoke --from-literal=SCENARIOS=browse,login,chatview --from-literal=RUN_LABEL=smoke
```

```bash
kubectl --context ureka-eks apply -f environments/eks/dev/load/k6-job.yaml
```

4) k6가 뜰 때까지 기다린 뒤 로그를 본다. 노드가 준비되기 전에 로그를 보면 오류가 난다. 끝나면 결과 표가 나온다. `smoke`는 금방 끝나서, 이미 끝난 뒤에 기다리는 명령을 치면 계속 기다린다. 그때는 Ctrl+C로 나와 로그를 바로 본다.

```bash
kubectl --context ureka-eks -n loadtest wait --for=condition=Ready pod -l app.kubernetes.io/name=k6 --timeout=15m
```

```bash
kubectl --context ureka-eks -n loadtest logs -f job/k6
```

**도중에 멈추려면 Job을 지운다.** 로그 화면에서 Ctrl+C를 누르면 로그만 꺼지고 부하는 계속 들어간다.

```bash
kubectl --context ureka-eks -n loadtest delete job/k6
```

5) 결과를 저장한다(Job을 지우면 로그도 없어진다).

```bash
mkdir -p loadtest/k6/results && kubectl --context ureka-eks -n loadtest logs job/k6 > loadtest/k6/results/smoke.txt
```

6) 다음 크기로 넘어갈 때는 Job과 `k6-run`을 지우고, `PROFILE`과 `RUN_LABEL`을 `spike`나 `soak`로 바꿔 3)부터 다시 한다.

```bash
kubectl --context ureka-eks -n loadtest delete job/k6 configmap/k6-run
```

7) 다 끝나면 지운다. 네임스페이스 안의 계정 Secret과 dev의 허용 규칙도 같이 없어진다.

```bash
kubectl --context ureka-eks delete -f environments/eks/dev/load/k6-setup.yaml
```

알아 둘 것:

- 세 장면을 같이 돌리면 인원이 더해진다. `spike`는 모두 20명에서 100명으로, `soak`는 20명이다. 작품 조회만 10명에서 50명으로 보려면 `SCENARIOS=browse`로 돌린다.
- Job이 실패로 끝나도 k6가 고장 난 것이 아닐 수 있다. 합격 기준을 넘거나 에러율 20%에서 스스로 멈춰도 실패로 나온다. 결과 표를 본다.
- Pod가 Pending이면 스팟 노드가 없거나 라벨·taint가 다르다. `kubectl --context ureka-eks -n loadtest describe pod`로 본다.
- 프론트는 Pod 1개이고 자동으로 늘지 않는다. 프론트 CPU가 먼저 차면 그 뒤 서버의 한계는 알 수 없다.

### 옵션 (모두 `-e 이름=값`)

| 이름 | 기본값 | 뜻 |
|---|---|---|
| `BASE_URL` | `http://localhost:3000` | 대상 주소. `/api/*`를 각 서비스로 넘기는 주소 하나(프론트 nginx, ALB). 서비스에 직접 붙을 때만 `AUTH_URL`·`CONTENT_URL`·`CHAT_URL` |
| `SCENARIOS` | `browse,login` | 돌릴 시나리오. LLM을 부르는 것은 이름을 직접 적어야 돈다 |
| `PROFILE` | `smoke` | 부하 모양. `smoke`, `load`, `stress`, `spike`, `soak`. 아래 "부하 모양" 참고. `browse`·`login`·`chatview`에만 적용 |
| `BROWSE_VUS` / `LOGIN_VUS` / `CHATVIEW_VUS` | 10 / 5 / 5 | **기준 인원**(가상 사용자 수). `stress`·`spike`는 여기에 배수를 곱한다 |
| `RAMP_UP` / `HOLD` / `RAMP_DOWN` | 30s / 2m / 15s | 올리는·유지하는·내리는 시간 |
| `STEPS` | 없음 | `stress`에서 계단마다의 가상 사용자 수를 직접 준다(예: `10,20,40,80`). 켠 시나리오마다 같은 숫자가 걸리므로 시나리오를 하나씩 돌린다 |
| `STRESS_STEPS` / `STRESS_STEP` | 4 / 2m | `STEPS`가 없을 때의 계단 수(기준 인원의 1배, 2배…)와, 계단마다 유지하는 시간 |
| `RUN_LABEL` | 없음 | 실행 이름표(예: `db-mode`, `sqs-mode`, `baseline`). 결과 표와 결과 파일에 찍힌다 |
| `BROWSE_WITH_LOGIN` | 꺼짐 | `1`이면 작품 조회에 로그인 토큰을 붙인다. 인증 없이 401이 나는 환경에서만 쓴다(계정 필요) |
| `SPIKE_MULT` / `SPIKE_RAMP` / `SPIKE_HOLD` / `SPIKE_RECOVER` | 5 / 10s / 1m / 1m | `spike`에서 몇 배로, 얼마 만에 올려, 얼마나 유지하고, 되돌린 뒤 얼마나 지켜볼지 |
| `SOAK_HOLD` | 30m | `soak`에서 유지하는 시간 |
| `ABORT_ERROR_RATE` / `ABORT_DELAY` | 0.2 / 30s | **중단 기준.** 에러율이 이 값(0.2 = 20%)을 넘으면 k6가 스스로 멈춘다. 시작 뒤 `ABORT_DELAY`가 지나야 판정한다 |
| `TOKEN_MAX_AGE_SEC` | 600 | 로그인 토큰을 이 시간(초)마다 새로 받는다. auth의 토큰은 15분(900초) 뒤 만료된다. 그래도 401이 오면 한 번만 다시 로그인해서 다시 보낸다 |
| `SEARCH_WORDS` / `HOME_TITLES` / `HOME_FEATURED` | 낱말 20개 / 제목 10개 / 10 | 검색 화면의 낱말, 홈 화면이 찾는 제목, 그중 몇 개를 찾을지(0이면 건너뜀) |
| `ACCOUNTS_FILE` | 없음 | 시험 계정 JSON. 또는 `TEST_LOGIN_ID`+`TEST_PASSWORD`로 1개 |
| `CHAT_VUS` / `CHAT_CALLS` | 1 / 3 | 채팅 가상 사용자 수(2 이하)와 **전체 호출 횟수** |
| `RECOMMEND_VUS` / `RECOMMEND_CALLS` | 1 / 3 | 추천 가상 사용자 수와 **전체 호출 횟수** |
| `LLM_MAX_CALLS` | 20 | 한 번 실행에서 허용하는 LLM 호출 수. 계획한 합이 넘으면 **시작하지 않는다** |
| `CREATE_PERSONA` | 꺼짐 | `1`이면 페르소나가 없는 계정에 만들어 준다. 계정당 LLM 1번, 상한에 포함 |
| `LIMIT_TARGET` | `recommend` | 한도 확인 대상. `recommend`(10회) 또는 `chat`(30회) |
| `LIMIT_MAX_PAID_CALLS` | 0 | 한도 확인이 한도를 채우려고 써도 되는 유료 호출 수 |
| `SUMMARY_FILE` | 없음 | 전체 결과를 남길 JSON 파일 |

## 부하 모양

같은 시나리오를 "몇 명이, 얼마 동안" 하느냐만 바꾼 것이다. 아래 숫자는 `BROWSE_VUS=10` 기본값일 때다.

| `PROFILE` | 묻는 것 | 모양 (가상 사용자 수) | 걸리는 시간 |
|---|---|---|---|
| `smoke` | 대본이 끝까지 도는가 | 1명이 3번 | 1분 안 |
| `load` | 평소 예상 인원에서 괜찮은가 | 0 → 10 (30초) → 유지 (2분) → 0 | 약 3분 |
| `stress` | 어디서 무너지는가 | 10 → 20 → 30 → 40, 계단마다 2분 유지 | 약 10분 |
| `spike` | 갑자기 몰리면 버티고, 지나가면 회복하는가 | 10 (2분) → 50 (10초 만에, 1분 유지) → 10 (1분) | 약 5분 |
| `soak` | 오래 돌리면 새는 것이 있는가 | 10을 30분 유지 | 약 31분 |

- `stress`는 "몇 번째 계단에서 p95나 에러율이 꺾였는지"를 본다. 그 계단의 인원이 한계다. 계단 숫자는 `STEPS=10,20,40,80`처럼 직접 줄 수 있다.
- `spike`는 되돌린 뒤 1분 동안 숫자가 평소로 돌아오는지를 본다.
- `soak`는 k6 숫자보다 Grafana의 메모리 선이 계속 오르는지를 본다.
- LLM을 부르는 `recommend`·`chat`·`limit`은 `PROFILE`과 상관없이 항상 횟수로만 돈다.

## 중단 기준

부하 시험은 공유 환경을 망가뜨릴 수 있다. 그래서 멈추는 조건을 **돌리기 전에** 정한다.

| 조건 | 누가 멈추나 |
|---|---|
| 시나리오의 에러율이 `ABORT_ERROR_RATE`(기본 20%)를 넘음. 시작 30초 뒤부터 판정 | k6가 스스로 멈춘다. 결과 표는 그대로 나온다 |
| LLM 호출 수의 합이 `LLM_MAX_CALLS`를 넘음 | k6가 시작하지 않는다 |
| Grafana에서 Pod 재시작이 생기거나, 다른 사람이 dev를 쓰고 있다고 알려 옴 | 사람이 멈춘다. 맥에서 돌릴 때는 Ctrl+C, EKS 안에서 돌릴 때는 `kubectl --context ureka-eks -n loadtest delete job/k6` |
| prod가 느려지거나 오류가 남, 또는 RDS 연결 수가 한도에 가까워짐(dev와 prod가 같은 RDS를 쓴다) | 사람이 바로 멈춘다. 방법은 위와 같다 |
| 채팅 콘솔에 503 `CHAT_PAID_CALLS_PAUSED`(긴급 중단)가 보임 | 사람이 멈추고 담당자에게 알린다 |

합격 기준(에러율 1%)과 중단 기준(20%)은 다르다. 합격 기준을 넘으면 "기준 넘음"으로 표시만 하고 끝까지 돈다. 중단 기준을 넘으면 바로 멈춘다. `smoke`와 LLM 시나리오에는 자동 중단을 걸지 않는다(횟수가 이미 정해져 있다).

## 케이스 표

"무엇을, 몇 명으로, 얼마 동안 돌리고, 무엇을 보고, 언제 합격인가"를 돌리기 전에 적어 둔다. 인원과 시간은 기본값이다. **실제로 돌릴 숫자는 돌리기 전에 정해서 이 표를 고친다.**

| ID | 사용자 목표 | 시나리오 | 사전 조건 | 부하 모양 | 합격 기준 | 같이 볼 곳 |
|---|---|---|---|---|---|---|
| UF-01 | 홈에서 작품을 둘러보고 검색한다 | `browse` | 없음(인증 없음) | load 10명 2분, stress 10→40명, spike 10→50명, soak 10명 30분 | p95 1초, p99 2초, 에러율 1% 미만 | content Pod CPU·메모리, content 응답 시간·5xx |
| UF-02 | 로그인하고 내 정보를 본다 | `login` | 계정 1개 이상 | load 5명 2분, stress 5→20명, spike 5→25명 | p95 2초, p99 3초, 에러율 1% 미만 | auth Pod CPU, auth 응답 시간·5xx |
| UF-03 | 채팅 화면을 연다 | `chatview` | 계정 1개 이상(페르소나 있으면 좋음) | load 5명 2분, stress 5→20명, soak 5명 30분 | p95 1초, p99 2초, 에러율 1% 미만 | chat Pod CPU·메모리, CloudWatch 로그 |
| UF-04 | 장르를 골라 추천을 받는다 | `recommend` | 페르소나가 있는 계정 | 횟수 고정: 1명이 3번 | 기한 15초 안(p95), p99 20초, 에러율 5% 미만, 201 응답 | chat·chat-worker·recommend Pod, 로그 |
| UF-05 | 채팅으로 추천을 받는다 | `chat` | 페르소나가 있는 계정, 가상 사용자마다 1개 | 횟수 고정: 1명이 3번 | `done` 이벤트로 끝남, 기한 15초 안(p95), 에러율 5% 미만 | chat·chat-worker·recommend Pod, 로그 |
| UF-06 | 하루 한도를 넘으면 막힌다 | `limit` | `"use": "limit"` 계정 | 1명이 1번 | 한도 뒤 요청이 429 `CHAT_DAILY_LIMIT_EXCEEDED` | 없음 |

- 합격 기준 숫자는 **측정 전에 잡은 값**이다. 근거가 되는 서비스 목표(SLO)가 아직 없다. 첫 측정 전에 확정하고, 그 뒤 재측정까지 바꾸지 않는다(개선 전과 후를 같은 기준으로 비교하려고). 고칠 곳은 `main.js` 맨 위 `P95_LIMIT_MS`, `P99_LIMIT_MS`, `ERROR_RATE_LIMIT`이다.
- 회원 가입과 비회원 토큰 발급은 봇 확인 때문에 k6로 돌릴 수 없어 케이스가 없다.
- 결과 표 위에 실행 이름표(`RUN_LABEL`)와 시작·종료 시각(UTC와 한국 시각)이 나온다. `SUMMARY_FILE`을 주면 결과 파일의 `run`에도 남는다. Grafana에서 같은 구간을 찾고, DB 방식과 SQS 방식, 개선 전과 후를 나란히 놓을 때 쓴다. k6는 사용자 쪽에서 재고 Grafana는 서버 쪽에서 재므로 두 숫자는 비슷하지만 같지 않다.
- 같은 계정을 여러 가상 사용자가 써도 된다. auth는 로그인할 때마다 토큰 계열을 새로 만들고 기존 것을 끊지 않는다. 로그아웃도 그 로그인의 계열만 끊는다(auth `TokenService`). 그래서 `login`과 `chat`을 같은 계정으로 함께 돌려도 된다. 다만 `chat`은 같은 계정으로 동시에 보내면 409가 나서 가상 사용자마다 계정이 필요하다.

## 결정 1: 시험 계정은 미리 만들어서 넘긴다

가입은 인증 메일과 봇 확인(Turnstile)을 거쳐야 해서 k6가 계정을 만들 수 없다. 그래서 **미리 만든 계정을 파일로 받는다.**

- `accounts.example.json`을 `accounts.json`으로 복사해 채운다. 비밀번호가 들어가므로 Git에 올리지 않는다(`.gitignore`에 있음).
- `"use": "limit"` 계정은 `limit` 시나리오만 쓴다. 정상 부하 계정과 섞이지 않는다.
- 가상 사용자는 계정을 번갈아 쓴다. `chat`은 같은 계정으로 동시에 보내면 409가 나서 **가상 사용자마다 계정 1개**가 필요하다.
- 한도는 회원당 하루 채팅 30회, 장르 추천 10회(KST 자정에 초기화). 계정 1개로 하루에 그만큼만 돌 수 있다.
- 여기서 페르소나는 **회원이 온보딩에서 만든 커스텀 페르소나 하나**를 말한다. 시스템 페르소나(렉캉이)는 1차 범위에서 빠졌고(11/13 회의, frontend#54) 대본도 쓰지 않는다. 화면 문구는 '유레카 AI'로 바뀌는 중이다(frontend PR #120, 12/08 기준 병합 전).
- **추천·채팅은 계정에 페르소나가 있어야 한다.** 없으면 채팅은 404, 추천은 400이 난다. 스크립트가 먼저 확인하고, 없으면 어느 계정인지 알려 주고 그 계정은 부르지 않는다.
- EKS dev: SQL을 쓰지 않는다. 아래 순서로 화면에서 가입한다.

### EKS dev에서 준비하기

dev 메일은 밖으로 나가지 않고 Mailpit에 쌓인다. 그래서 실제 메일 주소가 없어도 된다.

1. 터미널 두 개에서 화면과 메일함을 연다.

   ```bash
   kubectl --context ureka-eks -n dev port-forward svc/ureka-frontend 8080:80
   ```

   ```bash
   kubectl --context ureka-eks -n dev port-forward deploy/mailpit 18025:8025
   ```

2. `http://localhost:8080`에서 가입한다. 이메일은 `k6user01@example.com`처럼 적는다. 주소는 꼭 `localhost`로 연다(봇 확인 사이트 키가 허용한 주소다. `127.0.0.1`은 허용 목록에 없다).
3. 인증 코드는 `http://localhost:18025`에서 읽는다. 같은 주소로는 60초 뒤에, 한 IP에서는 1분에 10번까지 보낼 수 있다.
4. 가입 뒤 취향 설정을 끝낸다. 이때 페르소나가 만들어진다(**LLM 1번**). `browse`·`login`·`chatview`만 돌릴 계정은 건너뛰어도 된다.
5. 아이디와 비밀번호를 `accounts.json`에 적는다.
6. `SCENARIOS=login,chatview`를 `smoke`로 돌려 계정이 맞는지 본다(LLM 없음).

필요한 계정 수:

| 돌릴 것 | 계정 |
|---|---|
| `browse` | 없어도 된다 |
| `login`·`chatview` (급증·장시간 포함) | 1개면 된다. 여러 가상 사용자가 같이 쓴다. 2개 이상이면 더 실제에 가깝다 |
| `recommend`·`chat` | 취향 설정을 끝낸 계정. `chat`은 가상 사용자마다 1개(최대 2명) |
| `limit` | 취향 설정을 끝낸 전용 계정 1개(`"use": "limit"`) |

EKS를 껐다 켜도 계정은 남는다(DB는 RDS다). EC2 dev와 같은 DB라 거기서 만든 계정도 쓸 수 있다. 시험이 끝나면 화면에서 탈퇴한다.

### 로컬에서 준비하기 (로컬 전용)

`ureka-local` 도커를 띄운 뒤, 이 순서로 한다. 각 파일 맨 위에 명령이 있다.

1. `local-test-accounts.example.sql` → 계정 6개(`k6user01`~`05`, `k6limit01`)
2. `local-test-personas.example.sql` → 그 계정들의 페르소나. 로컬은 AI가 꺼져 있어 API로는 만들 수 없다(503 `AI_UNAVAILABLE`)
3. `accounts.example.json`을 `accounts.json`으로 복사하고 1번에서 준 비밀번호를 적는다

chat에는 `RECOMMEND_COMPLETION_RESERVE_SECONDS` 값이 있어야 한다. 없으면 chat `/readyz`가 503이고 추천이 503 `COMMON_SERVICE_UNAVAILABLE`로 실패한다. `ureka-local`은 #36부터 이 값을 준다(기본 2). 그보다 오래된 `ureka-local`이면 먼저 최신으로 당긴다.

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

끝나면 시나리오별 표(요청 수, RPS, p95, p99, 에러율, 판정)가 나온다. 표 위에는 실행 이름표, 부하 모양, 시작·종료 시각이 나온다. 표 아래 "상태 코드별"에는 401·403·404·409·429·5xx와 연결 실패가 몇 건인지 나온다(0건인 것은 빼고).

- 401은 에러율에 들어간다. 토큰이 만료되어 다시 로그인한 것이면 "401을 받아 다시 로그인한 횟수"와 숫자가 같다.

- 판정 기준은 `main.js` 맨 위 `P95_LIMIT_MS`, `P99_LIMIT_MS`, `ERROR_RATE_LIMIT`에 있다. **1차 측정 전에 잡은 값**이다. 첫 측정 전에 확정하고, 그 뒤 재측정까지 바꾸지 않는다.
- 추천·채팅의 기준 15초는 전체 처리 기한이다. p95 5초는 "측정 목표"라서 표의 p95 값으로 따로 비교한다.
- 채팅의 응답 시간은 **답변이 다 올 때까지** 걸린 시간이다(k6는 SSE를 끝까지 받은 뒤 한 번에 본다).
- RPS는 "요청 수 ÷ 전체 실행 시간"이다. DB 방식과 SQS 방식을 비교할 때는 같은 옵션으로 각각 돌린다.

## 부하 중에 서버 쪽에서 볼 곳 (EKS dev, 12/14 gitops main `77bfc71` 기준)

k6 숫자는 "사용자가 느낀 것"만 알려 준다. 병목 위치(#55, docs#78의 완료 기준)는 서버 쪽을 같이 봐야 쓸 수 있다. k6를 돌리는 동안 Grafana를 같은 시간 범위로 열어 둔다.

| 볼 것 | 어디서 | 지금 되나 |
|---|---|---|
| 모든 Pod의 CPU·메모리·재시작 (auth, content, chat, chat-worker, recommend 포함) | Grafana "Ureka 서비스 상태" | 된다 (cadvisor·kube-state-metrics) |
| auth·content 평균 응답 시간, 5xx 비율 | Grafana "Ureka 지연·비용" | 된다 (dev만 수집) |
| chat 응답 시작 시간, 밀린 작업 수, AI 호출 수·실패율·토큰 | Grafana "Ureka 지연·비용", "Ureka LLM 사용량" | 설정은 켜져 있다(`appMetrics.chatEnabled: true`). 토큰 Secret이 있어야 한다(`scripts/eks/README.md`). 켠 뒤 `up{job="ureka-chat"}`가 1인지 본다 |
| recommend AI 호출·토큰 | Grafana "Ureka LLM 사용량" | 준비는 됐고 꺼져 있다(gitops#169·#170). 켜기 전에는 Pod CPU·메모리만 보인다 |
| 서비스 로그(에러 내용) | CloudWatch Logs `/ureka/eks/app` (Fluent Bit, gitops#46) | 설정은 있다. 실제로 쌓이는지는 확인하지 않았다 |
| 요청 추적(trace) | 없음 | Tempo 같은 것이 없다 |

주의할 점:

- Grafana의 응답 시간은 **평균**이다. p95는 k6 표에서 본다. chat의 시간은 "응답 시작까지"이고 SSE가 끝날 때까지가 아니다(`docs/ec2-observability.md`).
- auth·chat·content는 CPU가 오르면 Pod가 1개에서 2개까지 늘어난다(HPA). 언제 늘었는지 같이 적는다. 늘기 전과 뒤의 숫자를 섞어 읽지 않는다.
- auth·content는 카나리다. 시험 중에 새 버전이 올라가면 자동 판단이 시작되고 Pod가 하나 더 뜬다. **시험하는 동안에는 이미지 변경 PR을 병합하지 않는다.**
- dev의 chat은 SQS 방식이다(gitops#149). DB 방식과 비교하려면 `RUN_LABEL`로 어느 방식인지 남긴다.
- #55 머리말에 "EKS를 켤지, EC2에서 할지 확인 필요"가 남아 있다. 어디서 돌리는지에 따라 `BASE_URL`과 위 표가 달라진다.
- EKS dev는 공개 주소가 없다. 맥에서 돌리면 port-forward를 거치므로 작은 부하만 건다. 큰 부하는 "EKS 안에서 돌리기"로 건다.

## 실제 화면과 다른 점 (12/08, frontend main `c4a1e61` 기준)

대본은 화면이 부르는 API를 거의 따라 하지만 전부는 아니다. 숫자를 읽을 때 이 차이를 같이 본다.

| 화면 | 실제 화면이 부르는 것 | 대본 | 남은 차이 |
|---|---|---|---|
| 홈 | 입력 선택지, TOP 10, 첫 줄 제목 10개마다 검색 1번, 제목이 하나만 맞으면 상세 1번(`features/home/api.ts`). 아래 줄은 화면을 내릴 때 같은 일을 한다 | 첫 줄까지 같다 | 아래 줄(화면을 내릴 때)과 공지 조회는 하지 않는다 |
| 비회원 | 처음에 비회원 토큰을 받는다(`guest-tokens`, 봇 확인 포함) | 토큰 없이 조회 | 비회원 토큰 발급은 재지 않는다. 봇 확인 때문에 k6로는 못 한다 |
| 로그인 뒤 | 내 정보(`users/me`), 약관 변경 확인, 토큰 갱신 | 로그인, 내 정보 | 약관 변경 확인은 하지 않는다. 토큰은 갱신 API 대신 다시 로그인해서 받는다 |
| 채팅 화면 | 대화 목록 전체, 메시지 조회, 한도 조회, 그 뒤 전송 | `chatview`가 조회를, `chat`이 전송을 한다 | 대화 목록·메시지의 다음 쪽(20개, 100개 초과)은 읽지 않는다 |
| 검색 화면 | 인기 검색어, 검색, 최근 검색어 읽기·저장 | 인기 검색어, 검색 | 최근 검색어(회원 전용, 쓰기 포함)는 하지 않는다 |
| 그 밖 | 보러 가기 기록, 관심 없음 | 없음 | 회원 데이터를 바꾸는 쓰기라서 하지 않는다 |

- 홈 한 번에 검색이 10번 나간다. 그래서 `browse`의 요청 대부분은 검색이고, `browse`의 숫자는 사실상 content 검색의 숫자다.
- 홈의 제목 10개는 화면 코드에 적힌 것과 같다(`features/home/collections.ts`). 화면이 바뀌면 `HOME_TITLES`로 맞춘다. 로컬 데이터에 그 제목이 없으면 검색은 200으로 끝나고 상세는 부르지 않는다.
- 그래도 "가상 사용자 N명"은 "실제 사용자 N명"이 아니다. 실제 사용자는 화면을 더 오래 보고, 브라우저는 같은 응답을 다시 부르지 않고 기억해 둔다.

## 확인한 것과 못 한 것 (12/08, 로컬 도커, k6 v2.4.0)

확인함:

| 실행 | 결과 |
|---|---|
| `browse,login,chatview` smoke | 요청 67건, 에러 0%, 끝까지 돎 |
| `browse,login,chatview` load (5명+2명+2명, 30초) | 요청 662건, 에러 0% |
| `browse` spike (2명 → 6명 → 2명, 40초) | 요청 368건, 에러 0% |
| `stress`·`soak` | 단계가 뜻대로 만들어지는 것만 봄(`k6 inspect`). 실제로 길게 돌리지는 않음 |
| 토큰 다시 받기 (`TOKEN_MAX_AGE_SEC=5`, 2명 25초) | 로그인이 8번 나가고 그 뒤 요청이 모두 200 |
| 401이면 다시 로그인 (로컬 auth의 토큰 수명을 6초로 줄임) | 401 7건, 다시 로그인 7번, 흐름 성공률 100%. 401 7건은 에러율에 들어감(6%) |
| `login`(로그아웃 포함)·`chatview`·`chat`을 같은 계정으로 동시에 | 401 없음. 로그아웃이 다른 가상 사용자의 토큰을 끊지 않음 |
| `PROFILE=stress STEPS=10,20,40,80` | 계단이 10 → 20 → 40 → 80으로 만들어짐(`k6 inspect`) |
| `BROWSE_WITH_LOGIN=1` | 토큰을 붙여도 작품 조회가 그대로 됨 |
| `RUN_LABEL=db-mode` | 결과 표와 시작 줄에 이름표가 찍힘 |
| 자동 중단 (content 주소를 죽은 포트로) | 시작 6초쯤 뒤 k6가 스스로 멈춤(종료 코드 99) |
| 주소를 틀리게 줌 (화면 HTML이 200으로 옴) | 흐름 성공률 0%로 잡힘. 상태 코드만이 아니라 응답 내용(`data`)도 본다 |
| `chat,recommend` 1번씩 | 채팅은 `done` 이벤트까지, 추천은 201. 접수된 호출 2건으로 셈 |
| `limit` 허락 0번 | 유료 호출 없이 멈춤 |
| `limit` 10번 허락 | 10번 접수 뒤 11번째가 429. 에러율 0%, 한도에 막힌 응답 1건 |
| `CHAT_CALLS=50` | 상한 20을 넘어 시작하지 않음 |
| 계정·페르소나 SQL | 둘 다 실행됨. 넣은 계정으로 로그인·한도 조회·추천·채팅이 됨 |

못 함:

- **실제 AI로는 돌려 보지 않았다.** 로컬은 AI가 꺼져 있어 가짜 응답이다. 그래서 응답 시간 숫자는 의미가 없고, 실제 AI의 실패(시간 초과 등)가 어떻게 세어지는지는 EKS dev에서 처음 본다.
- **홈 화면의 "제목이 맞은 작품 상세"는 한 번도 불리지 않았다.** 로컬 데이터에 그 제목 10개가 없어서다. 검색 10번까지만 확인했다.
- 15분을 넘겨 실제로 돌려 보지는 않았다. 토큰 다시 받기는 시간을 5초로 줄여서 확인했다.
- `CREATE_PERSONA=1`의 성공 경로(로컬은 AI가 꺼져 있어 503).
- 페르소나가 없을 때의 실패는 확인했다(채팅 404, 추천 400).
- EKS dev 주소로는 돌려 보지 않았다.
