"use strict";

const express = require("express");
const path = require("path");
const {
  SettlementError,
  loadConfig,
  publicConfig,
  quoteFromRequest,
  stripeModeFromKey,
} = require("./relay/settlement");

function publicBaseFromEnv(env, port) {
  const raw = env.PUBLIC_BASE_URL || env.RENDER_EXTERNAL_URL || `http://127.0.0.1:${port}`;
  return String(raw).replace(/\/$/, "");
}

function defaultConstructEvent(body, signature, secret) {
  const Stripe = require("stripe");
  const verifier = new Stripe("sk_test_webhook_verify_only");
  return verifier.webhooks.constructEvent(body, signature, secret);
}

function realStripeClient(key) {
  const Stripe = require("stripe");
  return new Stripe(key);
}

function checkoutMetadata(quote) {
  return {
    settlement: "merchant",
    merchant_usdc_address: quote.merchant_address,
    merchant_chain: quote.chain,
    merchant_chain_id: String(quote.chain_id),
    usdc_contract: quote.usdc_contract,
    merchant_usdc_units: String(quote.merchant_usdc_units),
    protocol_fee_bps: String(quote.protocol_fee_bps),
    protocol_fee_usdc_units: String(quote.protocol_fee_usdc_units),
    fee_recipient: quote.fee_recipient || "",
    fee_settlement_usdc_units: String(quote.fee_settlement_usdc_units),
    payer_recipient_ignored: quote.payer_recipient_ignored ? "true" : "false",
    transfers: "false",
  };
}

function handleWebhookEvent(event) {
  const metadata = event.data && event.data.object && event.data.object.metadata;
  return {
    received: true,
    transferred: false,
    type: event.type,
    merchant: metadata && metadata.merchant_usdc_address ? metadata.merchant_usdc_address : null,
  };
}

async function createCheckout(body, deps) {
  if (deps.stripeMode !== "test") {
    const message = deps.stripeMode === "live-refused"
      ? "Live Stripe keys are refused. Use an sk_test_ key. No charge was created."
      : "Stripe test mode is not configured. No charge was created.";
    throw new SettlementError(message, 403);
  }
  if (!deps.stripeClient) {
    throw new SettlementError("Stripe test mode is not configured. No charge was created.", 403);
  }
  const quote = quoteFromRequest(body, deps.config);
  const base = deps.publicBase.replace(/\/$/, "");
  const session = await deps.stripeClient.checkout.sessions.create({
    mode: "payment",
    payment_method_types: ["card"],
    line_items: [{
      quantity: 1,
      price_data: {
        currency: "usd",
        unit_amount: quote.usd_cents,
        product_data: {
          name: "Relay USD payment to Nightshift Collective",
          description: "Fiat test charge only. This does not buy or transfer USDC. The merchant wallet is in the session metadata.",
        },
      },
    }],
    success_url: `${base}/solutions/?success=true`,
    cancel_url: `${base}/solutions/?canceled=true`,
    metadata: checkoutMetadata(quote),
  });
  return { url: session.url, transferred: false, quote };
}

function sendError(res, err) {
  const status = err.status || 500;
  res.status(status).json({ error: err.message || "Request failed.", transferred: false });
}

function createApp(options = {}) {
  const config = options.config || loadConfig(process.env);
  const stripeMode = options.stripeMode || stripeModeFromKey(process.env.STRIPE_SECRET_KEY);
  const webhookSecret = options.webhookSecret !== undefined
    ? options.webhookSecret
    : process.env.STRIPE_WEBHOOK_SECRET;
  const port = Number(process.env.PORT || 3000);
  const publicBase = options.publicBase || publicBaseFromEnv(process.env, port);
  const constructEvent = options.constructEvent || defaultConstructEvent;
  const app = express();

  app.post("/webhook", express.raw({ type: "application/json" }), (req, res) => {
    if (!webhookSecret) return res.status(500).send("Webhook secret not configured");
    let event;
    try {
      event = constructEvent(req.body, req.headers["stripe-signature"], webhookSecret);
    } catch (err) {
      return res.status(400).send(`Webhook Error: ${err.message}`);
    }
    const result = handleWebhookEvent(event);
    console.log(`relay webhook ${result.type} transferred=false merchant=${result.merchant || ""}`);
    res.json({ received: true, transferred: false });
  });

  app.use(express.json({ limit: "16kb" }));

  app.get("/api/relay/config", (_req, res) => {
    res.json(publicConfig(config, stripeMode));
  });

  app.post("/api/relay/quote", (req, res) => {
    try {
      res.json(quoteFromRequest(req.body || {}, config));
    } catch (err) {
      sendError(res, err);
    }
  });

  const checkout = async (req, res) => {
    try {
      const client = options.stripeClient
        || (stripeMode === "test" ? realStripeClient(process.env.STRIPE_SECRET_KEY) : null);
      const result = await createCheckout(req.body || {}, {
        config,
        stripeMode,
        stripeClient: client,
        publicBase,
      });
      res.json(result);
    } catch (err) {
      sendError(res, err);
    }
  };
  app.post("/api/relay/checkout", checkout);
  app.post("/create-checkout", checkout);

  app.use(express.static(path.join(__dirname, "public")));
  app.get("*", (req, res) => {
    if (req.path.startsWith("/api/")) return res.status(404).json({ error: "not found" });
    res.sendFile(path.join(__dirname, "public", "index.html"));
  });
  return app;
}

if (require.main === module) {
  const port = Number(process.env.PORT || 3000);
  createApp().listen(port, "0.0.0.0", () => {
    console.log(`Running on 0.0.0.0:${port}`);
  });
}

module.exports = {
  createApp,
  createCheckout,
  handleWebhookEvent,
};
