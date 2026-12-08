// API 호출 모음. 경로와 요청 모양은 ureka-docs/api/ureka_API명세서_v1.0.md 를 따른다.
import http from 'k6/http';
import { Counter, Rate } from 'k6/metrics';
import { urls, llm } from './config.js';

// 한도에 막힌 응답(429)은 "고장"이 아니다. 에러율(http_req_failed)에 넣지 않고 따로 센다.
http.setResponseCallback(http.expectedStatuses({ min: 200, max: 399 }, 429));

export const limitedResponses = new Counter('limited_responses'); // 429로 막힌 횟수
export const llmCalls = new Counter('llm_calls'); // 서버가 접수한 유료(LLM) 요청 수
export const chatStreamErrors = new Counter('chat_stream_errors'); // 접수 뒤 SSE error 이벤트로 끝난 채팅
export const flowOk = new Rate('flow_ok'); // 한 번의 흐름이 기대대로 끝난 비율
export const relogins = new Counter('relogins_after_401'); // 401을 받아 다시 로그인한 횟수

// 결과 표에 상태 코드별 요청 수를 따로 보여 줄 코드들. 0은 연결 자체가 안 된 경우다.
export const WATCHED_STATUSES = [0, 401, 403, 404, 409, 429, 500, 502, 503, 504];

const JSON_HEADERS = { 'Content-Type': 'application/json' };

function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    return (c === 'x' ? r : (r % 4) + 8).toString(16);
  });
}

function bearer(token, extra) {
  return Object.assign({ Authorization: `Bearer ${token}` }, extra || {});
}

function body(response) {
  try {
    return response.json();
  } catch (_) {
    return null;
  }
}

// 응답이 "200이고 우리 API의 JSON(data가 있음)"인지 본다.
// 주소가 틀리면 프런트 nginx가 화면 HTML을 200으로 돌려주므로 상태 코드만 보면 속는다.
export function okData(response, status) {
  if (response.status !== (status || 200)) return false;
  const parsed = body(response);
  return !!parsed && parsed.data !== undefined && parsed.data !== null;
}

export function errorCode(response) {
  const parsed = body(response);
  return parsed && parsed.error ? parsed.error.code : '';
}

function countLimited(response, api) {
  if (response.status === 429) limitedResponses.add(1, { api });
  return response;
}

// ---- auth ----

// API-AUTH-007 로그인. 성공하면 accessToken을 돌려준다(실패면 null).
export function login(account) {
  const response = http.post(
    `${urls.auth}/api/auth/v1/login`,
    JSON.stringify({ loginId: account.loginId, password: account.password }),
    { headers: JSON_HEADERS, tags: { name: 'POST /auth/login' } },
  );
  const parsed = response.status === 200 ? body(response) : null;
  return { response, token: parsed && parsed.data ? parsed.data.accessToken : null };
}

// API-AUTH-010 내 정보. 화면은 로그인 직후와 새로 고침 때마다 부른다.
export function me(token) {
  return http.get(`${urls.auth}/api/auth/v1/users/me`, {
    headers: bearer(token),
    tags: { name: 'GET /auth/users/me' },
  });
}

// API-AUTH-008 로그아웃. 이 로그인으로 받은 토큰 계열만 끊는다(같은 계정의 다른 로그인은 그대로다). 성공은 204.
export function logout(token) {
  return http.post(`${urls.auth}/api/auth/v1/logout`, null, {
    headers: bearer(token),
    tags: { name: 'POST /auth/logout' },
  });
}

// ---- content (기본은 인증 없음) ----

// BROWSE_WITH_LOGIN=1일 때만 채운다. 가상 사용자마다 따로 가진다.
let contentToken = null;
export function setContentToken(token) {
  contentToken = token;
}

function contentParams(name) {
  const params = { tags: { name } };
  if (contentToken) params.headers = bearer(contentToken);
  return params;
}

export function topContents() {
  return http.get(`${urls.content}/api/content/v1/top-contents`, contentParams('GET /content/top-contents'));
}

export function contentDetail(contentId) {
  return http.get(`${urls.content}/api/content/v1/contents/${contentId}`, contentParams('GET /content/contents/{id}'));
}

export function similarContents(contentId) {
  return http.get(`${urls.content}/api/content/v1/contents/${contentId}/similar`, contentParams('GET /content/contents/{id}/similar'));
}

export function search(word) {
  return http.get(`${urls.content}/api/content/v1/search?q=${encodeURIComponent(word)}&type=content&limit=20`, {
    tags: { name: 'GET /content/search' },
  });
}

// 검색 화면: 낱말 하나로 작품·인물을 함께 찾는다(type=all).
export function searchAll(word) {
  return http.get(`${urls.content}/api/content/v1/search?q=${encodeURIComponent(word)}&type=all`, contentParams('GET /content/search'));
}

export function popularSearches() {
  return http.get(`${urls.content}/api/content/v1/popular-searches`, contentParams('GET /content/popular-searches'));
}

// 홈 화면 첫 줄: 제목마다 검색을 동시에 보낸다(브라우저처럼 한 서버에 6개씩).
// 제목이 정확히 하나만 맞으면 그 작품의 ID를, 아니면 null을 넣어 돌려준다.
export function homeFeatured(titles) {
  if (titles.length === 0) return [];
  const responses = http.batch(
    titles.map((title) => [
      'GET',
      `${urls.content}/api/content/v1/search?q=${encodeURIComponent(title)}&type=content`,
      null,
      contentParams('GET /content/search (홈 제목)'),
    ]),
  );
  const normalize = (value) => String(value || '').normalize('NFKC').replace(/\s+/g, '').toLowerCase();
  return responses.map((response, index) => {
    const parsed = response.status === 200 ? body(response) : null;
    const items = parsed && parsed.data && Array.isArray(parsed.data.items) ? parsed.data.items : [];
    const matches = items.filter((item) => item.type === 'CONTENT' && normalize(item.title) === normalize(titles[index]));
    return { response, contentId: matches.length === 1 ? matches[0].id : null };
  });
}

export function catalogs() {
  return http.get(`${urls.content}/api/content/v1/catalogs`, contentParams('GET /content/catalogs'));
}

// ---- chat ----

export function personas(token) {
  return http.get(`${urls.chat}/api/chat/v1/personas`, {
    headers: bearer(token),
    tags: { name: 'GET /chat/personas' },
  });
}

// API-CHAT-016 남은 한도. { chatQuota, genreRecommendationQuota } 또는 null.
export function messageQuota(token) {
  const response = http.get(`${urls.chat}/api/chat/v1/message-quota`, {
    headers: bearer(token),
    tags: { name: 'GET /chat/message-quota' },
  });
  const parsed = response.status === 200 ? body(response) : null;
  return parsed ? parsed.data : null;
}

// 채팅 화면이 여는 대화 목록(한 번에 20개). 대화 ID 목록을 돌려준다.
export function conversations(token) {
  const response = http.get(`${urls.chat}/api/chat/v1/conversations?limit=20`, {
    headers: bearer(token),
    tags: { name: 'GET /chat/conversations' },
  });
  const parsed = response.status === 200 ? body(response) : null;
  const items = parsed && parsed.data && Array.isArray(parsed.data.items) ? parsed.data.items : [];
  return { response, ids: items.map((item) => item.conversationId) };
}

// 대화 하나의 메시지 목록(한 번에 100개, 화면과 같다).
export function conversationMessages(token, conversationId) {
  return http.get(`${urls.chat}/api/chat/v1/conversations/${conversationId}/messages?limit=100`, {
    headers: bearer(token),
    tags: { name: 'GET /chat/conversations/{id}/messages' },
  });
}

export function messageQuotaResponse(token) {
  return http.get(`${urls.chat}/api/chat/v1/message-quota`, {
    headers: bearer(token),
    tags: { name: 'GET /chat/message-quota' },
  });
}

// 가장 최근 대화 1개의 ID. 대화는 회원당 10개까지라서 실행할 때마다 새로 만들지 않고 이어 쓴다.
export function latestConversationId(token) {
  const response = http.get(`${urls.chat}/api/chat/v1/conversations?limit=1`, {
    headers: bearer(token),
    tags: { name: 'GET /chat/conversations' },
  });
  const parsed = response.status === 200 ? body(response) : null;
  const items = parsed && parsed.data ? parsed.data.items : [];
  return items.length > 0 ? items[0].conversationId : null;
}

// API-CHAT-008 장르 기반 추천(추천 상담). LLM을 부른다. 회원 하루 10회.
export function recommend(token, personaId, genreIds) {
  const response = http.post(
    `${urls.chat}/api/chat/v1/recommendations`,
    JSON.stringify({ personaId, genreIds }),
    {
      headers: bearer(token, Object.assign({ 'Idempotency-Key': uuid() }, JSON_HEADERS)),
      tags: { name: 'POST /chat/recommendations' },
      timeout: llm.chatTimeout,
    },
  );
  if (response.status === 201) llmCalls.add(1, { api: 'recommend' });
  return countLimited(response, 'recommend');
}

// SSE 본문을 이벤트 목록으로 바꾼다. k6는 응답이 끝날 때까지 기다렸다가 본문을 한 번에 준다.
function parseSse(text) {
  const events = [];
  for (const block of (text || '').split(/\r?\n\r?\n/)) {
    let name = '';
    let data = '';
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith('event:')) name = line.slice(6).trim();
      else if (line.startsWith('data:')) data += line.slice(5).trim();
    }
    if (name === '') continue;
    let parsed = null;
    try {
      parsed = JSON.parse(data);
    } catch (_) {
      parsed = null;
    }
    events.push({ name, data: parsed });
  }
  return events;
}

// API-CHAT-014 메시지 전송(채팅). LLM을 부른다. 회원 하루 30회.
// 돌려주는 값: response, outcome('done' | 'error' | 'limited' | 'failed'), conversationId
// 응답 시간(http_req_duration)은 답변이 다 올 때까지 걸린 시간이다.
export function sendChat(token, conversationId, text) {
  const response = http.post(
    `${urls.chat}/api/chat/v1/conversations/chat-requests`,
    JSON.stringify({ conversationId: conversationId || null, text }),
    {
      headers: bearer(token, Object.assign({ 'Idempotency-Key': uuid(), Accept: 'text/event-stream' }, JSON_HEADERS)),
      tags: { name: 'POST /chat/chat-requests' },
      timeout: llm.chatTimeout,
    },
  );
  countLimited(response, 'chat');
  if (response.status === 429) return { response, outcome: 'limited', conversationId };
  if (response.status !== 200) return { response, outcome: 'failed', conversationId };

  const events = parseSse(response.body);
  const accepted = events.find((event) => event.name === 'accepted');
  if (accepted) llmCalls.add(1, { api: 'chat' });
  const nextConversationId = accepted && accepted.data ? accepted.data.conversationId : conversationId;
  if (events.some((event) => event.name === 'done')) return { response, outcome: 'done', conversationId: nextConversationId };
  const failed = events.find((event) => event.name === 'error');
  const code = failed && failed.data ? String(failed.data.code) : 'NO_END_EVENT';
  chatStreamErrors.add(1, { code });
  return { response, outcome: 'error', code, conversationId: nextConversationId };
}

// 입력 선택지에서 같은 작품 종류의 장르 3개를 고른다(추천·페르소나 만들기에 쓴다).
export function pickGenreIds() {
  const catalogBody = body(catalogs());
  const genres = catalogBody && catalogBody.data ? catalogBody.data.genres : [];
  const byType = {};
  for (const genre of genres) {
    (byType[genre.contentTypeId] = byType[genre.contentTypeId] || []).push(genre.id);
  }
  const group = Object.values(byType).find((ids) => ids.length >= 3) || [];
  return group.slice(0, 3);
}

// 내 페르소나 ID. 없으면 null. 추천·채팅은 이것이 있어야 접수된다.
export function myPersonaId(token) {
  const parsed = body(personas(token));
  const custom = parsed && parsed.data ? parsed.data.customPersona : null;
  return custom ? custom.personaId : null;
}

// API-CHAT-005 페르소나 만들기. LLM을 부른다. 계정당 한 번이면 된다.
export function createPersona(token, genreIds) {
  const response = http.post(`${urls.chat}/api/chat/v1/personas`, JSON.stringify({ genreIds }), {
    headers: bearer(token, Object.assign({ 'Idempotency-Key': uuid() }, JSON_HEADERS)),
    tags: { name: 'POST /chat/personas' },
    timeout: llm.chatTimeout,
  });
  if (response.status === 201) llmCalls.add(1, { api: 'persona' });
  const parsed = response.status === 201 ? body(response) : null;
  return { response, personaId: parsed && parsed.data ? parsed.data.persona.personaId : null };
}

export { body };
