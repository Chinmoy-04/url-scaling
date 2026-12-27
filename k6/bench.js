// SCENARIO = health | redirect | mixed (90% redirects, 10% shortens) | write
// DIST     = zipf (default: a few links get most of the traffic) | uniform
import http from 'k6/http';
import { SharedArray } from 'k6/data';
import { Counter, Trend } from 'k6/metrics';

const scenario = __ENV.SCENARIO;
const writeShare = { mixed: 0.1, write: 1 }[scenario] || 0;
const zipf = __ENV.DIST !== 'uniform';
const base = __ENV.TARGET || 'http://app:8080';
const readMs = new Trend('read_ms', true);
const writeMs = new Trend('write_ms', true);
const written = new Counter('written');

// At most 1M codes, spread evenly over the file, to bound k6's memory.
const codes = writeShare === 1 || scenario === 'health' ? [] : new SharedArray('codes', () => {
  const all = open('/codes.txt').trim().split('\n');
  const step = Math.ceil(all.length / 1e6);
  return step === 1 ? all : all.filter((_, i) => i % step === 0);
});

export const options = {
  scenarios: { main: { executor: 'constant-vus', vus: +__ENV.VUS, duration: __ENV.DURATION, gracefulStop: '10s' } },
  discardResponseBodies: true,
  maxRedirects: 0, // measure our 302, do not follow it
  summaryTrendStats: ['med', 'p(95)', 'p(99)'],
};

const get200 = { responseCallback: http.expectedStatuses(200) };
const get302 = { responseCallback: http.expectedStatuses(302), tags: { name: 'redirect' } };
const post = { ...get200, headers: { 'Content-Type': 'application/json' } };

function randomCode() {
  // N^random makes the chance of position i proportional to 1/i: a Zipf-like popularity curve.
  const n = codes.length;
  return codes[Math.floor(zipf ? Math.pow(n, Math.random()) - 1 : Math.random() * n)];
}

export default function () {
  if (scenario === 'health') {
    http.get(`${base}/health`, get200);
  } else if (Math.random() < writeShare) {
    const r = http.post(`${base}/shorten`, `{"url":"https://example.com/new/${__VU}/${__ITER}"}`, post);
    writeMs.add(r.timings.duration);
    if (r.status === 200) written.add(1);
  } else {
    readMs.add(http.get(`${base}/${randomCode()}`, get302).timings.duration);
  }
}

export function handleSummary(data) {
  const out = {};
  for (const m of ['http_reqs', 'http_req_failed', 'http_req_duration', 'read_ms', 'write_ms', 'written']) {
    if (data.metrics[m]) out[m] = data.metrics[m].values;
  }
  return { stdout: JSON.stringify(out) + '\n' };
}
