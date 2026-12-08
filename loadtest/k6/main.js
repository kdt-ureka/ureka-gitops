// Ureka k6 부하 시나리오 (gitops#54). 실행 방법은 같은 폴더 README.md.
//
//   browse    작품 조회(둘러보기)  인증 없음
//   login     로그인
//   recommend 추천 상담(장르 기반 추천)  LLM 호출, 회원 하루 10회
//   chat      채팅(메시지 전송, SSE)     LLM 호출, 회원 하루 30회
//   limit     한도가 막는지 확인(429)    전용 계정
import { check, sleep } from 'k6';
import exec from 'k6/execution';
import * as api from './lib/api.js';
import * as config from './lib/config.js';
import { buildSummary } from './lib/summary.js';

// 1차 기준값. 12/09 첫 측정 뒤에 실제 숫자를 보고 고친다.
// chat → 추천은 "p95 5초가 측정 목표, 전체 기한 15초"(API 명세서 미결정 사항)라서 기한 15초를 넘는지만 판정한다.
const P95_LIMIT_MS = { browse: 1000, login: 2000, recommend: 15000, chat: 15000, limit: 15000 };
const ERROR_RATE_LIMIT = { browse: 0.01, login: 0.01, recommend: 0.05, chat: 0.05, limit: 0.05 };

function rampingVus(target) {
  return {
    executor: 'ramping-vus',
    startVUs: 0,
    stages: [
      { duration: config.load.rampUp, target },
      { duration: config.load.hold, target },
      { duration: config.load.rampDown, target: 0 },
    ],
    gracefulRampDown: '10s',
  };
}

function smoke(iterations) {
  return { executor: 'per-vu-iterations', vus: 1, iterations, maxDuration: '2m' };
}

// 전체 합쳐서 정확히 calls번만 돈다 = LLM 호출 수 상한.
function capped(vus, calls) {
  return { executor: 'shared-iterations', vus: Math.max(1, Math.min(vus, calls)), iterations: calls, maxDuration: config.llm.maxDuration };
}

const isSmoke = config.profile === 'smoke';
const catalog = {
  browse: Object.assign({ exec: 'browse' }, isSmoke ? smoke(3) : rampingVus(config.load.browseVus)),
  login: Object.assign({ exec: 'loginOnly' }, isSmoke ? smoke(3) : rampingVus(config.load.loginVus)),
  // LLM 시나리오는 PROFILE과 상관없이 항상 횟수로 묶는다.
  recommend: Object.assign({ exec: 'recommend' }, capped(config.llm.recommendVus, config.llm.recommendCalls)),
  chat: Object.assign({ exec: 'chat' }, capped(config.llm.chatVus, config.llm.chatCalls)),
  limit: { exec: 'limitCheck', executor: 'per-vu-iterations', vus: 1, iterations: 1, maxDuration: config.llm.maxDuration },
};

const scenarios = {};
const thresholds = { flow_ok: ['rate>0.95'], limited_responses: ['count>=0'], llm_calls: ['count>=0'] };
for (const name of config.enabled) {
  if (catalog[name].iterations === 0) continue; // 횟수를 0으로 주면 그 시나리오는 뺀다
  scenarios[name] = catalog[name];
  // 시나리오별 숫자가 결과에 나오게 하려면 시나리오별 기준(threshold)을 걸어야 한다.
  thresholds[`http_req_duration{scenario:${name}}`] = [`p(95)<${P95_LIMIT_MS[name]}`];
  thresholds[`http_req_failed{scenario:${name}}`] = [`rate<${ERROR_RATE_LIMIT[name]}`];
  thresholds[`http_reqs{scenario:${name}}`] = ['count>=0'];
}

export const options = {
  scenarios,
  thresholds,
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  // 로컬·dev의 자체 서명 인증서로도 돌 수 있게 할 때만 INSECURE_TLS=1
  insecureSkipTLSVerify: __ENV.INSECURE_TLS === '1',
};

export function setup() {
  const problems = config.accountProblems();
  if (problems.length > 0) exec.test.abort(problems.join(' / '));
  console.log(
    `대상 ${config.urls.auth} | 시나리오 ${Object.keys(scenarios).join(', ')} | 크기 ${config.profile} | ` +
      `LLM 호출 최대 ${config.plannedLlmCalls}번(상한 ${config.llm.maxCalls})`,
  );
}

// 가상 사용자마다 한 번 로그인해 토큰을 들고 있는다(가상 사용자끼리는 변수를 나누지 않는다).
let session = null;
function ensureSession(account) {
  if (session) return session;
  const { response, token } = api.login(account);
  if (!token) {
    api.flowOk.add(false);
    console.error(`로그인 실패 ${response.status} ${api.errorCode(response)} (계정 ${account.loginId})`);
    return null;
  }
  session = { token, conversationId: null, looked: false, genreIds: null, personaId: null, personaChecked: false };
  return session;
}

// 추천·채팅 전에 내 페르소나가 있는지 본다. 없으면 CREATE_PERSONA=1일 때만 만든다(LLM 1번).
function ensurePersona(current, loginId) {
  if (current.personaChecked) return current.personaId;
  current.personaChecked = true;
  current.personaId = api.myPersonaId(current.token);
  if (!current.personaId && config.createPersona) {
    const made = api.createPersona(current.token, genreIds(current));
    current.personaId = made.personaId;
    if (!made.personaId) console.error(`페르소나 만들기 실패 ${made.response.status} ${api.errorCode(made.response)} (계정 ${loginId})`);
  } else if (!current.personaId) {
    console.error(`계정 ${loginId}에 페르소나가 없다. 화면에서 추천 설정을 끝내거나 CREATE_PERSONA=1을 준다(LLM 1번).`);
  }
  return current.personaId;
}

function genreIds(current) {
  if (!current.genreIds) current.genreIds = config.fixedGenreIds.length >= 3 ? config.fixedGenreIds : api.pickGenreIds();
  return current.genreIds;
}

function pause() {
  sleep(1 + Math.random() * 2); // 사람이 화면을 보는 시간 1~3초
}

// ---- 작품 조회: 홈 TOP 10 → 상세 → 비슷한 작품 → 검색 ----
export function browse() {
  const top = api.topContents();
  let ok = check(top, { 'TOP 10 조회 200': (r) => r.status === 200 });
  const parsed = api.body(top);
  const items = parsed && parsed.data ? parsed.data.items : [];
  if (items.length > 0) {
    const contentId = items[Math.floor(Math.random() * items.length)].content.contentId;
    pause();
    ok = check(api.contentDetail(contentId), { '작품 상세 200': (r) => r.status === 200 }) && ok;
    ok = check(api.similarContents(contentId), { '비슷한 작품 200': (r) => r.status === 200 }) && ok;
  }
  pause();
  const word = config.searchWords[Math.floor(Math.random() * config.searchWords.length)];
  ok = check(api.search(word), { '검색 200': (r) => r.status === 200 }) && ok;
  api.flowOk.add(ok);
  pause();
}

// ---- 로그인만 반복 ----
export function loginOnly() {
  const { response } = api.login(config.accountForVu(exec.vu.idInTest));
  api.flowOk.add(check(response, { '로그인 200': (r) => r.status === 200 }));
  sleep(1);
}

// ---- 추천 상담: 로그인 → 내 페르소나 확인 → 장르 고르기 → 장르 기반 추천 ----
export function recommend() {
  const account = config.accountForVu(exec.vu.idInTest);
  const current = ensureSession(account);
  if (!current) return;
  const personaId = ensurePersona(current, account.loginId);
  if (!personaId) {
    api.flowOk.add(false);
    return;
  }
  const response = api.recommend(current.token, personaId, genreIds(current));
  if (response.status === 429) {
    // 한도에 막힘: 고장이 아니다. limited_responses로만 센다.
    console.warn(`추천 한도에 막힘(429). 계정 ${account.loginId}`);
  } else {
    const ok = check(response, { '추천 201': (r) => r.status === 201 });
    if (!ok) console.error(`추천 실패 ${response.status} ${api.errorCode(response)}`);
    api.flowOk.add(ok);
  }
  pause();
}

// ---- 채팅: 로그인 → 내 페르소나 확인 → (있으면 최근 대화 이어 쓰기) → 메시지 전송, 답이 끝날 때까지 기다림 ----
export function chat() {
  const account = config.accountForVu(exec.vu.idInTest);
  const current = ensureSession(account);
  if (!current) return;
  if (!ensurePersona(current, account.loginId)) {
    api.flowOk.add(false);
    return;
  }
  if (!current.looked) {
    current.conversationId = api.latestConversationId(current.token);
    current.looked = true;
  }
  const text = config.chatTexts[exec.scenario.iterationInTest % config.chatTexts.length];
  const result = api.sendChat(current.token, current.conversationId, text);
  current.conversationId = result.conversationId;
  if (result.outcome === 'limited') {
    console.warn(`채팅 한도에 막힘(429). 계정 ${account.loginId}`);
  } else {
    const ok = check(result, { '채팅 답변 완료(done)': (r) => r.outcome === 'done' });
    if (!ok) console.error(`채팅 실패 ${result.response.status} ${result.outcome} ${result.code || api.errorCode(result.response)}`);
    api.flowOk.add(ok);
  }
  pause();
}

// ---- 한도 확인: 전용 계정으로 남은 횟수를 다 쓰고, 그다음 요청이 429로 막히는지 본다 ----
export function limitCheck() {
  const account = config.limitAccounts[0];
  const { token } = api.login(account);
  if (!token) {
    api.flowOk.add(false);
    console.error(`한도 확인: 로그인 실패 (계정 ${account.loginId})`);
    return;
  }
  const quotaBody = api.messageQuota(token);
  const quota = quotaBody ? (config.limitTarget === 'chat' ? quotaBody.chatQuota : quotaBody.genreRecommendationQuota) : null;
  if (!quota) {
    api.flowOk.add(false);
    console.error('한도 확인: 남은 한도를 읽지 못함');
    return;
  }
  if (quota.remaining > config.llm.limitMaxPaidCalls) {
    // 한도를 채우려면 유료 호출이 remaining번 필요하다. 허락된 수보다 많으면 부르지 않고 끝낸다.
    api.flowOk.add(false);
    console.error(
      `한도 확인: 남은 횟수 ${quota.remaining}번 > LIMIT_MAX_PAID_CALLS ${config.llm.limitMaxPaidCalls}. ` +
        '유료 호출 없이 끝냄. AI가 꺼진 환경에서 숫자를 올려 돌리거나, 이미 한도를 다 쓴 계정을 쓴다.',
    );
    return;
  }
  const current = { token, genreIds: null, personaId: null, personaChecked: false };
  const personaId = ensurePersona(current, account.loginId);
  if (!personaId) {
    api.flowOk.add(false);
    return;
  }
  let conversationId = config.limitTarget === 'chat' ? api.latestConversationId(token) : null;
  let lastStatus = 0;
  let lastCode = '';
  // remaining번은 접수되고(한도 소진), 마지막 1번이 429여야 한다.
  for (let i = 0; i <= quota.remaining; i++) {
    let response;
    if (config.limitTarget === 'chat') {
      const result = api.sendChat(token, conversationId, '한도 확인용 메시지');
      conversationId = result.conversationId;
      response = result.response;
    } else {
      response = api.recommend(token, personaId, genreIds(current));
    }
    lastStatus = response.status;
    lastCode = api.errorCode(response);
    if (lastStatus === 429) break;
  }
  const blocked = check(null, {
    '한도 초과 요청이 429 CHAT_DAILY_LIMIT_EXCEEDED로 막힘': () => lastStatus === 429 && lastCode === 'CHAT_DAILY_LIMIT_EXCEEDED',
  });
  if (!blocked) console.error(`한도 확인 실패: 마지막 응답 ${lastStatus} ${lastCode}`);
  api.flowOk.add(blocked);
}

export function handleSummary(data) {
  return buildSummary(data, Object.keys(scenarios), P95_LIMIT_MS);
}
