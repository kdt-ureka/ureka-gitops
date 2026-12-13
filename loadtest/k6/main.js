// Ureka k6 부하 시나리오 (gitops#54). 실행 방법은 같은 폴더 README.md.
//
//   browse    작품 조회(둘러보기)  인증 없음
//   login     로그인 → 내 정보 조회 → 로그아웃
//   chatview  채팅 화면 열기(대화 목록·메시지·남은 한도 조회)  LLM 호출 없음
//   recommend 추천 상담(장르 기반 추천)  LLM 호출, 회원 하루 10회
//   chat      채팅(메시지 전송, SSE)     LLM 호출, 회원 하루 30회
//   limit     한도가 막는지 확인(429)    전용 계정
import { check, sleep } from 'k6';
import exec from 'k6/execution';
import * as api from './lib/api.js';
import * as config from './lib/config.js';
import { buildSummary } from './lib/summary.js';

// 1차 기준값. 12/09 첫 측정 전에 확정하고, 12/14~15 재측정까지 바꾸지 않는다(HPA 전과 후를 같은 기준으로 비교).
// chat → 추천은 "p95 5초가 측정 목표, 전체 기한 15초"(API 명세서 미결정 사항)라서 기한 15초를 넘는지만 판정한다.
const P95_LIMIT_MS = { browse: 1000, login: 2000, chatview: 1000, recommend: 15000, chat: 15000, limit: 15000 };
// p99는 "가장 느린 1%"다. p95는 괜찮은데 p99만 나쁘면 가끔 오래 걸리는 요청이 있다는 뜻이다.
const P99_LIMIT_MS = { browse: 2000, login: 3000, chatview: 2000, recommend: 20000, chat: 20000, limit: 20000 };
const ERROR_RATE_LIMIT = { browse: 0.01, login: 0.01, chatview: 0.01, recommend: 0.05, chat: 0.05, limit: 0.05 };

// 부하 모양. base는 그 시나리오의 기준 인원이다.
function stagesFor(base) {
  const { load } = config;
  if (config.profile === 'stress') {
    // 계단: 각 계단은 "올리기 + 유지". STEPS를 주면 그 숫자대로, 아니면 기준 인원의 1배 → 2배 → …
    const targets = load.steps.length > 0 ? load.steps : Array.from({ length: load.stressSteps }, (_, i) => base * (i + 1));
    const stages = [];
    for (const target of targets) {
      stages.push({ duration: load.rampUp, target });
      stages.push({ duration: load.stressStep, target });
    }
    stages.push({ duration: load.rampDown, target: 0 });
    return stages;
  }
  if (config.profile === 'spike') {
    return [
      { duration: load.rampUp, target: base },
      { duration: load.hold, target: base }, // 평소
      { duration: load.spikeRamp, target: base * load.spikeMult }, // 갑자기 몰림
      { duration: load.spikeHold, target: base * load.spikeMult },
      { duration: load.spikeRamp, target: base }, // 되돌림
      { duration: load.spikeRecover, target: base }, // 회복하는지 본다
      { duration: load.rampDown, target: 0 },
    ];
  }
  const hold = config.profile === 'soak' ? load.soakHold : load.hold;
  return [
    { duration: load.rampUp, target: base },
    { duration: hold, target: base },
    { duration: load.rampDown, target: 0 },
  ];
}

function rampingVus(base) {
  return { executor: 'ramping-vus', startVUs: 0, stages: stagesFor(base), gracefulRampDown: '10s' };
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
  chatview: Object.assign({ exec: 'chatView' }, isSmoke ? smoke(3) : rampingVus(config.load.chatviewVus)),
  // LLM 시나리오는 PROFILE과 상관없이 항상 횟수로 묶는다.
  recommend: Object.assign({ exec: 'recommend' }, capped(config.llm.recommendVus, config.llm.recommendCalls)),
  chat: Object.assign({ exec: 'chat' }, capped(config.llm.chatVus, config.llm.chatCalls)),
  limit: { exec: 'limitCheck', executor: 'per-vu-iterations', vus: 1, iterations: 1, maxDuration: config.llm.maxDuration },
};

const scenarios = {};
const thresholds = { flow_ok: ['rate>0.95'], limited_responses: ['count>=0'], llm_calls: ['count>=0'] };
// 상태 코드별 요청 수가 결과에 나오게 한다(판정에는 쓰지 않는다).
for (const status of api.WATCHED_STATUSES) thresholds[`http_reqs{status:${status}}`] = ['count>=0'];
for (const name of config.enabled) {
  if (catalog[name].iterations === 0) continue; // 횟수를 0으로 주면 그 시나리오는 뺀다
  scenarios[name] = catalog[name];
  // 시나리오별 숫자가 결과에 나오게 하려면 시나리오별 기준(threshold)을 걸어야 한다.
  thresholds[`http_req_duration{scenario:${name}}`] = [`p(95)<${P95_LIMIT_MS[name]}`, `p(99)<${P99_LIMIT_MS[name]}`];
  const failed = [`rate<${ERROR_RATE_LIMIT[name]}`];
  // 중단 기준: 에러율이 크게 넘으면 k6가 스스로 멈춘다. 횟수가 정해진 LLM 시나리오와 smoke에는 걸지 않는다.
  if (!isSmoke && !config.LLM_SCENARIOS.includes(name)) {
    failed.push({ threshold: `rate<${config.abort.errorRate}`, abortOnFail: true, delayAbortEval: config.abort.delay });
  }
  thresholds[`http_req_failed{scenario:${name}}`] = failed;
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
    `${config.runLabel ? `[${config.runLabel}] ` : ''}대상 ${config.urls.auth} | 시나리오 ${Object.keys(scenarios).join(', ')} | 크기 ${config.profile} | ` +
      `LLM 호출 최대 ${config.plannedLlmCalls}번(상한 ${config.llm.maxCalls})` +
      (isSmoke ? '' : ` | 에러율 ${config.abort.errorRate * 100}% 넘으면 중단`),
  );
  // 시작 시각은 결과 표에 찍는다(Grafana 그래프와 맞춰 보려고).
  return { startedAt: new Date().toISOString() };
}

// 가상 사용자마다 로그인해 토큰을 들고 있는다(가상 사용자끼리는 변수를 나누지 않는다).
// 토큰은 15분 뒤 만료되므로, 받은 지 TOKEN_MAX_AGE_SEC(기본 10분)가 지나면 다시 로그인한다.
// 그래도 401을 받으면 authed()가 한 번만 다시 로그인해서 같은 요청을 다시 보낸다.
let session = null;
function ensureSession(account, force) {
  const fresh = session && (Date.now() - session.loginAt) / 1000 < config.tokenMaxAgeSec;
  if (fresh && !force) return session;
  const { response, token } = api.login(account);
  if (!token) {
    api.flowOk.add(false);
    console.error(`로그인 실패 ${response.status} ${api.errorCode(response)} (계정 ${account.loginId})`);
    return null;
  }
  if (session) {
    session.token = token; // 대화 ID·페르소나처럼 이미 알아낸 것은 그대로 둔다
    session.loginAt = Date.now();
  } else {
    session = { token, loginAt: Date.now(), conversationId: null, looked: false, genreIds: null, personaId: null, personaChecked: false };
  }
  return session;
}

// 토큰이 필요한 요청을 보낸다. 401이면 한 번만 다시 로그인해서 다시 보낸다.
// call은 토큰을 받아 응답(또는 { response } 를 가진 값)을 돌려주는 함수다.
function authed(current, account, call) {
  let result = call(current.token);
  const status = (result && result.response ? result.response : result).status;
  if (status === 401) {
    api.relogins.add(1);
    if (ensureSession(account, true)) result = call(current.token);
  }
  return result;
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

function pick(list) {
  return list[Math.floor(Math.random() * list.length)];
}

// ---- 작품 조회: 홈 화면 → 작품 상세 → 검색 화면 ----
// 실제 화면이 부르는 순서를 따른다(ureka-frontend features/home, features/search).
export function browse() {
  if (config.browseWithLogin) {
    const current = ensureSession(config.accountForVu(exec.vu.idInTest));
    if (!current) return;
    api.setContentToken(current.token);
  }
  // 1) 홈 화면: 입력 선택지, TOP 10, 첫 줄 제목 10개 검색(동시에), 제목이 맞은 작품의 상세
  let ok = check(api.catalogs(), { '입력 선택지 200': (r) => api.okData(r) });
  const top = api.topContents();
  ok = check(top, { 'TOP 10 조회 200': (r) => api.okData(r) }) && ok;
  const featured = api.homeFeatured(config.homeTitles);
  if (featured.length > 0) {
    ok = check(featured, { '홈 제목 검색 모두 200': (list) => list.every((one) => api.okData(one.response)) }) && ok;
  }
  const featuredIds = featured.map((one) => one.contentId).filter((id) => id !== null);
  for (const contentId of featuredIds) {
    ok = check(api.contentDetail(contentId), { '홈 작품 상세 200': (r) => api.okData(r) }) && ok;
  }

  // 2) 작품 하나를 골라 상세와 비슷한 작품을 본다
  const parsed = api.body(top);
  const topIds = (parsed && parsed.data && Array.isArray(parsed.data.items) ? parsed.data.items : []).map((item) => item.content.contentId);
  const candidates = topIds.concat(featuredIds);
  if (candidates.length > 0) {
    const contentId = pick(candidates);
    pause();
    ok = check(api.contentDetail(contentId), { '작품 상세 200': (r) => api.okData(r) }) && ok;
    ok = check(api.similarContents(contentId), { '비슷한 작품 200': (r) => api.okData(r) }) && ok;
  }

  // 3) 검색 화면: 인기 검색어를 보고, 낱말 하나로 찾는다
  pause();
  ok = check(api.popularSearches(), { '인기 검색어 200': (r) => api.okData(r) }) && ok;
  ok = check(api.searchAll(pick(config.searchWords)), { '검색 200': (r) => api.okData(r) }) && ok;
  api.flowOk.add(ok);
  pause();
}

// ---- 로그인: 로그인 → 내 정보 조회(화면이 로그인 직후에 부른다) → 로그아웃 ----
// 로그아웃은 이번 로그인으로 받은 토큰만 끊는다. 같은 계정을 쓰는 다른 가상 사용자의 토큰은 그대로다.
export function loginOnly() {
  const { response, token } = api.login(config.accountForVu(exec.vu.idInTest));
  let ok = check(response, { '로그인 200': (r) => r.status === 200 });
  if (token) {
    ok = check(api.me(token), { '내 정보 200': (r) => api.okData(r) }) && ok;
    ok = check(api.logout(token), { '로그아웃 204': (r) => r.status === 204 }) && ok;
  }
  api.flowOk.add(ok);
  sleep(1);
}

// ---- 채팅 화면 열기: 로그인 → 내 페르소나 → 대화 목록 → 메시지 목록 → 남은 한도 ----
// 메시지를 보내지 않으므로 LLM을 부르지 않는다. chat의 DB 조회 길에 부하를 줄 때 쓴다.
export function chatView() {
  const account = config.accountForVu(exec.vu.idInTest);
  const current = ensureSession(account);
  if (!current) return;
  let ok = check(authed(current, account, (token) => api.personas(token)), { '페르소나 조회 200': (r) => api.okData(r) });
  const list = authed(current, account, (token) => api.conversations(token));
  ok = check(list.response, { '대화 목록 200': (r) => api.okData(r) }) && ok;
  if (list.ids.length > 0) {
    const conversationId = pick(list.ids);
    ok = check(authed(current, account, (token) => api.conversationMessages(token, conversationId)), { '메시지 목록 200': (r) => api.okData(r) }) && ok;
  }
  ok = check(authed(current, account, (token) => api.messageQuotaResponse(token)), { '남은 한도 200': (r) => api.okData(r) }) && ok;
  api.flowOk.add(ok);
  pause();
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
  const genres = genreIds(current);
  const response = authed(current, account, (token) => api.recommend(token, personaId, genres));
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
  const result = authed(current, account, (token) => api.sendChat(token, current.conversationId, text));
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
  return buildSummary(data, Object.keys(scenarios), P95_LIMIT_MS, P99_LIMIT_MS, {
    profile: config.profile,
    label: config.runLabel,
    target: config.urls.auth,
    statuses: api.WATCHED_STATUSES,
  });
}
