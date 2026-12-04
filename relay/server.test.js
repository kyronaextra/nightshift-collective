"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Stripe = require("stripe");
const { createApp } = require("../server");
const { loadConfig } = require("./settlement");

const PAYER = "0x2222222222222222222222222222222222222222";
const OWNER = "0xdb0857d91307703CCA312FaE7712e3C9dfe79E82";

function appWith(overrides) {
  return createApp({
    config: loadConfig({}),
    stripeMode: "unconfigured",
    webhookSecret: "",
    publicBase: "http://127.0.0.1:3000",
    ...overrides,
  });
}

async function listen(app) {
  const server = app.listen(0, "127.0.0.1");
  await new Promise((resolve) => server.once("listening", resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

test("the relay page does not ask the payer for a wallet", () => {
  const html = fs.readFileSync(path.join(__dirname, "../public/solutions/index.html"), "utf8");
  assert.equal(html.includes('name="wallet"'), false);
  assert.equal(html.includes("id=\"wallet\""), false);
  assert.equal(html.includes("0xdb0857"), false);
  assert.equal(html.includes("/api/relay/quote"), true);
});

test("quote route ignores a payer wallet and returns the merchant on Base", async () => {
  const running = await listen(appWith());
  try {
    const response = await fetch(`${running.url}/api/relay/quote`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        amount: "100.00",
        provider: "wise",
        wallet: PAYER,
        recipient: "0x3333333333333333333333333333333333333333",
      }),
    });
    const quote = await response.json();
    assert.equal(response.status, 200);
    assert.equal(quote.payer_recipient_ignored, true);
    assert.equal(quote.merchant_address, OWNER);
    assert.equal(quote.chain, "base");
    assert.equal(quote.usdc_contract, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913");
    assert.equal(quote.transfers, false);
    assert.equal(JSON.stringify(quote).includes(PAYER), false);

    const config = await (await fetch(`${running.url}/api/relay/config`)).json();
    assert.equal(config.merchantAddress, OWNER);
    assert.equal(config.chain, "base");
    assert.equal(config.transfers, false);
    assert.equal(JSON.stringify(config).includes("sk_"), false);
  } finally {
    await running.close();
  }
});

test("checkout uses the merchant metadata and refuses a live key without calling Stripe", async () => {
  const calls = [];
  const stripeClient = {
    checkout: {
      sessions: {
        create: async (params) => {
          calls.push(params);
          return { url: "https://checkout.stripe.test/c/session" };
        },
      },
    },
  };
  const running = await listen(appWith({ stripeMode: "test", stripeClient }));
  try {
    const response = await fetch(`${running.url}/api/relay/checkout`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ amount: "100.00", provider: "wise", wallet: PAYER }),
    });
    const body = await response.json();
    assert.equal(response.status, 200);
    assert.equal(body.transferred, false);
    assert.equal(body.url, "https://checkout.stripe.test/c/session");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].line_items[0].price_data.unit_amount, 10000);
    assert.equal(calls[0].metadata.merchant_usdc_address, OWNER);
    assert.equal(calls[0].metadata.merchant_chain, "base");
    assert.equal(calls[0].metadata.transfers, "false");
    const encoded = JSON.stringify(calls[0]);
    assert.equal(encoded.includes(PAYER), false);
  } finally {
    await running.close();
  }

  let called = false;
  const refused = await listen(appWith({
    stripeMode: "live-refused",
    stripeClient: {
      checkout: { sessions: { create: async () => { called = true; return { url: "https://should-not-run" }; } } },
    },
  }));
  try {
    const response = await fetch(`${refused.url}/create-checkout`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ amount: "25.00", provider: "wise", wallet: PAYER }),
    });
    const body = await response.json();
    assert.equal(response.status, 403);
    assert.equal(body.transferred, false);
    assert.match(body.error, /Live Stripe keys are refused/);
    assert.equal(called, false);
  } finally {
    await refused.close();
  }
});

test("a completed checkout webhook does not transfer", async () => {
  const secret = "whsec_test_secret";
  const payload = JSON.stringify({
    id: "evt_test_relay",
    object: "event",
    type: "checkout.session.completed",
    data: { object: { id: "cs_test", metadata: { merchant_usdc_address: OWNER } } },
  });
  const header = Stripe.webhooks.generateTestHeaderString({ payload, secret });
  const running = await listen(appWith({ webhookSecret: secret }));
  try {
    const response = await fetch(`${running.url}/webhook`, {
      method: "POST",
      headers: { "content-type": "application/json", "stripe-signature": header },
      body: payload,
    });
    const body = await response.json();
    assert.equal(response.status, 200);
    assert.equal(body.received, true);
    assert.equal(body.transferred, false);
  } finally {
    await running.close();
  }
});
