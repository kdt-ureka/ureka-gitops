// 실행 설정. 값은 모두 환경변수(-e 이름=값)로 받는다. 비밀값은 이 파일에 쓰지 않는다.
import { SharedArray } from 'k6/data';

const env = __ENV;

function int(name, fallback) {
  const raw = env[name];
  if (raw === undefined || raw === '') return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 0) throw new Error(`${name}은 0 이상의 정수여야 한다: ${raw}`);
  return value;
}

function ratio(name, fallback) {
  const raw = env[name];
  if (raw === undefined || raw === '') return fallback;
  const value = Number(raw);
  if (!(value > 0 && value <= 1)) throw new Error(`${name}은 0보다 크고 1 이하인 비율이어야 한다(예: 0.2 = 20%): ${raw}`);
  return value;
}

function trimSlash(url) {
  return (url || '').replace(/\/+$/, '');
}

// ---- 대상 주소 ----
// BASE_URL 하나면 된다(프론트 nginx나 ALB가 /api/* 를 각 서비스로 넘긴다).
// 서비스 포트에 직접 붙을 때만 AUTH_URL·CONTENT_URL·CHAT_URL을 따로 준다.
const base = trimSlash(env.BASE_URL || 'http://localhost:3000');
export const urls = {
  auth: trimSlash(env.AUTH_URL) || base,
  content: trimSlash(env.CONTENT_URL) || base,
  chat: trimSlash(env.CHAT_URL) || base,
};

// ---- 어떤 시나리오를 돌릴지 ----
// LLM을 부르는 recommend·chat·limit은 이름을 직접 적어야만 돈다(기본값에 없음).
// chatview는 채팅 화면을 여는 조회만 한다(LLM을 부르지 않는다).
export const ALL_SCENARIOS = ['browse', 'login', 'chatview', 'recommend', 'chat', 'limit'];
export const LLM_SCENARIOS = ['recommend', 'chat', 'limit'];
export const enabled = (env.SCENARIOS || 'browse,login')
  .split(',')
  .map((name) => name.trim())
  .filter((name) => name !== '');
for (const name of enabled) {
  if (!ALL_SCENARIOS.includes(name)) throw new Error(`모르는 시나리오: ${name} (가능: ${ALL_SCENARIOS.join(', ')})`);
}

// ---- 부하 크기 ----
// smoke : 스크립트가 끝까지 도는지만 본다(가상 사용자 1명, 몇 번).
// load  : 평소 예상 부하. 가상 사용자를 천천히 올렸다가 유지하고 내린다.
// stress: 어디서 무너지는지 본다. 기준 인원의 1배, 2배, 3배…로 계단처럼 올린다.
// spike : 갑자기 몰릴 때를 본다. 기준 인원으로 돌다가 짧은 시간에 몇 배로 올렸다가 되돌린다.
// soak  : 오래 돌려 새는 것이 있는지 본다. 기준 인원으로 길게 유지한다.
// stress·spike·soak는 LLM을 부르지 않는 시나리오(browse·login·chatview)에만 적용된다.
export const PROFILES = ['smoke', 'load', 'stress', 'spike', 'soak'];
export const profile = env.PROFILE || 'smoke';
if (!PROFILES.includes(profile)) throw new Error(`PROFILE은 ${PROFILES.join(', ')} 중 하나: ${profile}`);

// STEPS="10,20,40,80": stress에서 계단마다의 가상 사용자 수를 직접 준다. 주지 않으면 기준 인원의 1배, 2배…로 올린다.
// 켠 시나리오마다 같은 숫자가 걸리므로, STEPS를 쓸 때는 시나리오를 하나씩 돌린다.
const steps = (env.STEPS || '')
  .split(',')
  .map((raw) => raw.trim())
  .filter((raw) => raw !== '')
  .map((raw) => {
    const value = Number(raw);
    if (!Number.isInteger(value) || value <= 0) throw new Error(`STEPS는 1 이상의 정수 목록이어야 한다(예: 10,20,40,80): ${env.STEPS}`);
    return value;
  });

// 기준 인원(가상 사용자 수). stress·spike는 이 숫자에 배수를 곱한다.
export const load = {
  steps,
  browseVus: int('BROWSE_VUS', 10),
  loginVus: int('LOGIN_VUS', 5),
  chatviewVus: int('CHATVIEW_VUS', 5),
  rampUp: env.RAMP_UP || '30s',
  hold: env.HOLD || '2m',
  rampDown: env.RAMP_DOWN || '15s',
  // stress: STRESS_STEPS계단, 계단마다 STRESS_STEP 동안 유지
  stressSteps: int('STRESS_STEPS', 4),
  stressStep: env.STRESS_STEP || '2m',
  // spike: 기준 인원 → SPIKE_MULT배로 SPIKE_RAMP 만에 올려 SPIKE_HOLD 유지 → 되돌려 SPIKE_RECOVER 동안 회복을 본다
  spikeMult: int('SPIKE_MULT', 5),
  spikeRamp: env.SPIKE_RAMP || '10s',
  spikeHold: env.SPIKE_HOLD || '1m',
  spikeRecover: env.SPIKE_RECOVER || '1m',
  // soak: SOAK_HOLD 동안 유지
  soakHold: env.SOAK_HOLD || '30m',
};

// ---- 중단 기준 ----
// 에러율이 이 값을 넘으면 k6가 스스로 멈춘다(공유 환경을 망가뜨리지 않기 위해). 0.2 = 20%.
// 시작 직후의 흔들림은 보지 않도록 ABORT_DELAY가 지난 뒤부터 판정한다. smoke에는 걸지 않는다.
export const abort = {
  errorRate: ratio('ABORT_ERROR_RATE', 0.2),
  delay: env.ABORT_DELAY || '30s',
};

// ---- 실행 이름표 ----
// RUN_LABEL=db-mode 처럼 준다. 결과 표와 결과 파일에 찍혀서, DB 방식과 SQS 방식, 개선 전과 후를 나란히 놓을 때 쓴다.
export const runLabel = (env.RUN_LABEL || '').trim();

// 작품 조회는 인증 없이 되는 것이 정상이다(content SecurityConfig의 permitAll).
// 환경이 달라 401이 나면 BROWSE_WITH_LOGIN=1로 로그인 토큰을 붙여 돌린다(계정 필요).
export const browseWithLogin = env.BROWSE_WITH_LOGIN === '1';

// ---- 로그인 토큰 ----
// auth의 접근 토큰은 15분 뒤 만료된다. 가상 사용자는 이 시간이 지나면 다시 로그인한다(기본 10분).
export const tokenMaxAgeSec = int('TOKEN_MAX_AGE_SEC', 600);

// ---- LLM 비용 상한 ----
// 추천·채팅 1번 = LLM 호출 1번이다. k6의 shared-iterations는 "전체 합쳐서 딱 N번"만 돌기 때문에
// 아래 숫자가 곧 이번 실행의 LLM 호출 수 상한이 된다.
export const llm = {
  chatVus: int('CHAT_VUS', 1),
  chatCalls: int('CHAT_CALLS', 3),
  recommendVus: int('RECOMMEND_VUS', 1),
  recommendCalls: int('RECOMMEND_CALLS', 3),
  // 한도 확인 시나리오가 한도를 채우려고 써도 되는 유료 호출 수. 0이면 이미 한도를 다 쓴 계정만 확인한다.
  limitMaxPaidCalls: int('LIMIT_MAX_PAID_CALLS', 0),
  // 이번 실행 전체에서 허용하는 LLM 호출 수. 위 숫자의 합이 이 값을 넘으면 시작하지 않는다.
  maxCalls: int('LLM_MAX_CALLS', 20),
  maxDuration: env.LLM_MAX_DURATION || '10m',
  // 채팅 응답(SSE)을 끝까지 기다리는 시간. ALB 기준 60초.
  chatTimeout: env.CHAT_TIMEOUT || '60s',
};
export const limitTarget = env.LIMIT_TARGET || 'recommend';
if (!['recommend', 'chat'].includes(limitTarget)) throw new Error(`LIMIT_TARGET은 recommend 또는 chat: ${limitTarget}`);

// 추천·채팅은 회원에게 자기 페르소나가 있어야 한다. 페르소나 만들기(API-CHAT-005)도 LLM을 1번 부른다.
// 기본은 만들지 않고 "없다"고 알려 준다. CREATE_PERSONA=1이면 없는 계정만 만들고, 그 횟수도 상한에 넣는다.
export const createPersona = env.CREATE_PERSONA === '1';
function personaCalls(name, vus) {
  return enabled.includes(name) && createPersona ? vus : 0;
}

export const plannedLlmCalls =
  (enabled.includes('chat') ? llm.chatCalls : 0) +
  (enabled.includes('recommend') ? llm.recommendCalls : 0) +
  (enabled.includes('limit') ? llm.limitMaxPaidCalls : 0) +
  personaCalls('chat', llm.chatVus) +
  personaCalls('recommend', llm.recommendVus) +
  personaCalls('limit', 1);
if (plannedLlmCalls > llm.maxCalls) {
  throw new Error(
    `이번 실행의 LLM 호출 수(${plannedLlmCalls})가 상한 LLM_MAX_CALLS(${llm.maxCalls})를 넘는다. ` +
      '호출 수를 줄이거나, 비용을 확인한 뒤 LLM_MAX_CALLS를 올린다.',
  );
}
if (llm.chatVus > 2 && env.ALLOW_MANY_CHAT_VUS !== '1') {
  throw new Error('CHAT_VUS는 2 이하로 둔다(LLM 비용). 꼭 필요하면 ALLOW_MANY_CHAT_VUS=1을 같이 준다.');
}

// ---- 시험 계정 ----
// 가입은 인증 메일과 봇 확인이 있어서 k6로 만들 수 없다. 미리 만든 계정을 받는다.
//  - ACCOUNTS_FILE: JSON 파일 경로(loadtest/k6/ 기준 또는 절대 경로). 모양은 accounts.example.json 참고
//  - 또는 TEST_LOGIN_ID / TEST_PASSWORD: 계정 1개
// "use": "limit" 인 계정은 한도 확인 시나리오만 쓴다(정상 부하와 섞이지 않게).
const accountsFile = env.ACCOUNTS_FILE;
const allAccounts = new SharedArray('accounts', () => {
  if (accountsFile) {
    // open()은 이 파일(lib/) 기준이라, 상대 경로는 loadtest/k6/ 기준이 되도록 한 칸 올린다.
    const path = accountsFile.startsWith('/') ? accountsFile : `../${accountsFile}`;
    const list = JSON.parse(open(path));
    if (!Array.isArray(list)) throw new Error('ACCOUNTS_FILE은 계정 배열(JSON)이어야 한다');
    return list;
  }
  if (env.TEST_LOGIN_ID && env.TEST_PASSWORD) {
    return [{ loginId: env.TEST_LOGIN_ID, password: env.TEST_PASSWORD }];
  }
  return [];
});

export const normalAccounts = [];
export const limitAccounts = [];
for (const account of allAccounts) {
  (account.use === 'limit' ? limitAccounts : normalAccounts).push(account);
}

export function accountForVu(vu) {
  return normalAccounts[(vu - 1) % normalAccounts.length];
}

// 시작 전에 계정이 모자라지 않은지 본다. 문제가 있으면 문장 목록을 돌려준다.
export function accountProblems() {
  const problems = [];
  const needsNormal =
    enabled.some((name) => ['login', 'chatview', 'recommend', 'chat'].includes(name)) ||
    (enabled.includes('browse') && browseWithLogin);
  if (needsNormal && normalAccounts.length === 0) {
    problems.push('시험 계정이 없다. ACCOUNTS_FILE 또는 TEST_LOGIN_ID·TEST_PASSWORD를 준다.');
  }
  // 채팅은 같은 계정으로 동시에 보내면 409(답변 생성 중)가 나므로 가상 사용자마다 계정이 달라야 한다.
  if (enabled.includes('chat') && normalAccounts.length < llm.chatVus) {
    problems.push(`chat은 가상 사용자마다 계정이 필요하다(계정 ${normalAccounts.length}개 < CHAT_VUS ${llm.chatVus}).`);
  }
  if (enabled.includes('limit') && limitAccounts.length === 0) {
    problems.push('limit 시나리오는 "use": "limit" 계정이 1개 필요하다.');
  }
  return problems;
}

function words(raw) {
  return raw.split(',').map((w) => w.trim()).filter((w) => w !== '');
}

// 작품 조회에서 쓰는 검색어. SEARCH_WORDS="사랑,액션" 으로 바꿀 수 있다.
// 모든 가상 사용자가 같은 말만 찾으면 캐시에만 맞으므로 여러 개를 섞는다.
export const searchWords = words(
  env.SEARCH_WORDS ||
    '사랑,액션,가족,스릴러,코미디,로맨스,공포,판타지,범죄,전쟁,음악,여행,학교,우주,복수,형사,요리,겨울,바다,친구',
);

// 홈 화면은 첫 줄(화제작 10개)의 제목마다 검색을 1번씩 부른다(ureka-frontend features/home/collections.ts).
// HOME_TITLES로 바꿀 수 있고, HOME_FEATURED=0이면 이 부분을 건너뛴다.
const homeTitleList = words(
  env.HOME_TITLES || '100일의 거짓말,욕망의 덫,라이어,사랑이 온다,굿 파트너,직장인들,푸른길,재혼 황후,가족관계증명서,대리 수능',
);
export const homeTitles = homeTitleList.slice(0, int('HOME_FEATURED', homeTitleList.length));

// 채팅에 보내는 문장.
export const chatTexts = [
  '주말에 가족이랑 볼 만한 따뜻한 영화 추천해줘',
  '긴장감 있는 스릴러 영화 하나 추천해줘',
  '가볍게 웃을 수 있는 코미디 알려줘',
];

// 추천에 쓸 장르. 비워 두면 서버의 입력 선택지에서 3개를 읽어 온다.
export const fixedGenreIds = (env.GENRE_IDS || '').split(',').map((id) => id.trim()).filter((id) => id !== '');
