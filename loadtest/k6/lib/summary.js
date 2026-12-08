// 실행이 끝나면 보고서(docs#78)에 옮길 숫자만 표로 보여 준다: RPS, p95, p99, 에러율, 한도에 막힌 횟수.
// 시작·끝 시각도 찍는다. Grafana 그래프에서 같은 구간을 찾을 때 쓴다.
// SUMMARY_FILE=results/이름.json 을 주면 k6가 모은 전체 숫자도 파일로 남긴다.

function metric(data, name) {
  const found = data.metrics[name];
  return found ? found.values : null;
}

function fixed(value, digits) {
  return value === undefined || value === null ? '-' : Number(value).toFixed(digits);
}

function passed(data, name) {
  const found = data.metrics[name];
  if (!found || !found.thresholds) return true;
  return Object.values(found.thresholds).every((result) => result.ok);
}

function clock(date) {
  // 한국 시각(UTC+9)으로 HH:MM:SS
  return new Date(date.getTime() + 9 * 3600 * 1000).toISOString().slice(11, 19);
}

export function buildSummary(data, scenarioNames, p95Limits, p99Limits, profile) {
  const seconds = data.state.testRunDurationMs / 1000;
  const ended = new Date();
  const started = data.setup_data && data.setup_data.startedAt ? new Date(data.setup_data.startedAt) : new Date(ended.getTime() - seconds * 1000);
  const lines = [];
  lines.push('');
  lines.push(`== Ureka k6 결과 (${profile}, 전체 ${fixed(seconds, 0)}초, 한국 시각 ${clock(started)} ~ ${clock(ended)}) ==`);
  lines.push('| 시나리오 | 요청 수 | RPS | p95(ms) | p95 기준 | p99(ms) | p99 기준 | 에러율(%) | 판정 |');
  lines.push('|---|---|---|---|---|---|---|---|---|');
  for (const name of scenarioNames) {
    const reqs = metric(data, `http_reqs{scenario:${name}}`);
    const duration = metric(data, `http_req_duration{scenario:${name}}`);
    const failed = metric(data, `http_req_failed{scenario:${name}}`);
    const ok =
      passed(data, `http_req_duration{scenario:${name}}`) && passed(data, `http_req_failed{scenario:${name}}`);
    lines.push(
      `| ${name} | ${reqs ? reqs.count : 0} | ${fixed(reqs ? reqs.rate : 0, 2)} | ` +
        `${fixed(duration ? duration['p(95)'] : null, 0)} | ${p95Limits[name]} | ` +
        `${fixed(duration ? duration['p(99)'] : null, 0)} | ${p99Limits[name]} | ` +
        `${fixed(failed ? failed.rate * 100 : 0, 2)} | ${ok ? '통과' : '기준 넘음'} |`,
    );
  }
  const total = metric(data, 'http_reqs');
  const limited = metric(data, 'limited_responses');
  const llm = metric(data, 'llm_calls');
  const streamErrors = metric(data, 'chat_stream_errors');
  const flow = metric(data, 'flow_ok');
  lines.push('');
  lines.push(`전체 RPS: ${fixed(total ? total.rate : 0, 2)} (요청 ${total ? total.count : 0}건)`);
  lines.push(`한도에 막힌 응답(429): ${limited ? limited.count : 0}건  ← 에러율에 넣지 않음`);
  lines.push(`서버가 접수한 LLM 호출: ${llm ? llm.count : 0}건`);
  lines.push(`접수 뒤 실패로 끝난 채팅(SSE error): ${streamErrors ? streamErrors.count : 0}건`);
  lines.push(`흐름 성공률: ${flow ? fixed(flow.rate * 100, 1) + '%' : '-'}`);
  lines.push('RPS는 "요청 수 ÷ 전체 실행 시간"이다. 시나리오마다 도는 시간이 다르면 따로 돌려서 비교한다.');
  lines.push('');

  const output = { stdout: lines.join('\n') };
  if (__ENV.SUMMARY_FILE) output[__ENV.SUMMARY_FILE] = JSON.stringify(data, null, 2);
  return output;
}
