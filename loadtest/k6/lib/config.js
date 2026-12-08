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
export const ALL_SCENARIOS = ['browse', 'login', 'recommend', 'chat', 'limit'];
export const LLM_SCENARIOS = ['recommend', 'chat', 'limit'];
export const enabled = (env.SCENARIOS || 'browse,login')
  .split(',')
  .map((name) => name.trim())
  .filter((name) => name !== '');
for (const name of enabled) {
  if (!ALL_SCENARIOS.includes(name)) throw new Error(`모르는 시나리오: ${name} (가능: ${ALL_SCENARIOS.join(', ')})`);
}

// ---- 부하 크기 ----
// smoke: 스크립트가 끝까지 도는지만 본다(가상 사용자 1명, 몇 번).
// load : 실제 측정. 가상 사용자를 천천히 올렸다가 유지하고 내린다.
export const profile = env.PROFILE || 'smoke';
if (!['smoke', 'load'].includes(profile)) throw new Error(`PROFILE은 smoke 또는 load: ${profile}`);

export const load = {
  browseVus: int('BROWSE_VUS', 10),
  loginVus: int('LOGIN_VUS', 5),
  rampUp: env.RAMP_UP || '30s',
  hold: env.HOLD || '2m',
  rampDown: env.RAMP_DOWN || '15s',
};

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
  const needsNormal = enabled.some((name) => ['login', 'recommend', 'chat'].includes(name));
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

// 작품 조회에서 쓰는 검색어. SEARCH_WORDS="사랑,액션" 으로 바꿀 수 있다.
export const searchWords = (env.SEARCH_WORDS || '사랑,액션,가족,스릴러,코미디').split(',').map((w) => w.trim());

// 채팅에 보내는 문장.
export const chatTexts = [
  '주말에 가족이랑 볼 만한 따뜻한 영화 추천해줘',
  '긴장감 있는 스릴러 영화 하나 추천해줘',
  '가볍게 웃을 수 있는 코미디 알려줘',
];

// 추천에 쓸 장르. 비워 두면 서버의 입력 선택지에서 3개를 읽어 온다.
export const fixedGenreIds = (env.GENRE_IDS || '').split(',').map((id) => id.trim()).filter((id) => id !== '');
