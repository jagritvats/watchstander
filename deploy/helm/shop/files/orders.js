// Steady order traffic for the system under test.
//   RATE=20 TARGET=http://ledger-service:8080 k6 run orders.js
// Half the orders are in INR (no pricing call); the rest exercise the pricing API and Redis.
import http from 'k6/http';
import { check } from 'k6';

const RATE = parseInt(__ENV.RATE || '20', 10);
const TARGET = __ENV.TARGET || 'http://ledger-service:8080';
const CURRENCIES = ['INR', 'INR', 'INR', 'INR', 'INR', 'USD', 'USD', 'USD', 'EUR', 'GBP'];

export const options = {
  discardResponseBodies: true,
  scenarios: {
    orders: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: __ENV.DURATION || '720h',
      preAllocatedVUs: Math.max(10, RATE),
      maxVUs: Math.max(50, RATE * 10),
    },
  },
};

function pick(list) {
  return list[Math.floor(Math.random() * list.length)];
}

export default function () {
  const account = `acct-${Math.floor(Math.random() * 500)}`;
  const body = JSON.stringify({
    accountId: account,
    amountMinor: 100 + Math.floor(Math.random() * 100000),
    currency: pick(CURRENCIES),
  });
  const res = http.post(`${TARGET}/orders`, body, {
    headers: {
      'Content-Type': 'application/json',
      'Idempotency-Key': `${__VU}-${__ITER}-${Date.now()}`,
    },
    timeout: '5s',
    tags: { name: 'POST /orders' },
  });
  check(res, { created: (r) => r.status === 201 });

  if (Math.random() < 0.2) {
    http.get(`${TARGET}/accounts/${account}/balance`, { timeout: '5s', tags: { name: 'GET balance' } });
  }
}
