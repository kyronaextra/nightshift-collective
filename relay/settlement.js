"use strict";

const { keccak_256 } = require("@noble/hashes/sha3");

/** Default only. MERCHANT_USDC_ADDRESS replaces it. Not the only destination. */
const DEFAULT_MERCHANT_USDC_ADDRESS = "0xdb0857d91307703cca312fae7712e3c9dfe79e82";
const DEFAULT_PROTOCOL_FEE_BPS = 100;
const UNITS_PER_USDC = 1_000_000;
const UNITS_PER_CENT = 10_000;

const PROVIDERS = {
  venmo: { label: "Venmo", spreadBps: 80 },
  cashapp: { label: "Cash App", spreadBps: 95 },
  wise: { label: "Wise", spreadBps: 55 },
  revolut: { label: "Revolut", spreadBps: 65 },
};

/** Native Circle USDC. Checksums are verified in tests against Circle's published form. */
const CHAINS = {
  base: {
    chain: "base",
    chainId: 8453,
    chainName: "Base",
    usdc: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    testnet: false,
  },
  "base-sepolia": {
    chain: "base-sepolia",
    chainId: 84532,
    chainName: "Base Sepolia",
    usdc: "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
    testnet: true,
  },
  arbitrum: {
    chain: "arbitrum",
    chainId: 42161,
    chainName: "Arbitrum One",
    usdc: "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
    testnet: false,
  },
  "arbitrum-sepolia": {
    chain: "arbitrum-sepolia",
    chainId: 421614,
    chainName: "Arbitrum Sepolia",
    usdc: "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d",
    testnet: true,
  },
};

const ADDRESS_FIELDS = [
  "wallet", "recipient", "destination", "to", "payee", "merchant",
  "merchantAddress", "merchant_address",
];
const IGNORED_FIELDS = [
  ...ADDRESS_FIELDS,
  "chain", "chainId", "chain_id",
  "usdc", "usdc_contract", "usdcContract",
  "usdc_units", "usdcUnits",
  "fee_recipient", "feeRecipient",
  "protocol_fee_bps", "protocolFeeBps",
  "spread_bps", "spreadBps",
];

const CUSTODY_NOTE = "Nightshift does not hold USDC and does not broadcast a transfer. Stripe Checkout, and only with a test key, can charge a card in Stripe test mode. That charge stays as fiat on the platform Stripe balance and does not mint or send USDC.";

class SettlementError extends Error {
  constructor(message, status = 400) {
    super(message);
    this.status = status;
  }
}

function checksumAddress(address) {
  if (typeof address !== "string") {
    throw new SettlementError("Wallet address must be a string.");
  }
  const raw = address.trim();
  if (!/^0x[0-9a-fA-F]{40}$/.test(raw)) {
    throw new SettlementError("Wallet address must be 0x followed by 40 hexadecimal characters.");
  }
  const body = raw.slice(2);
  if (/^0+$/.test(body)) {
    throw new SettlementError("Wallet address must be nonzero.");
  }
  const lower = body.toLowerCase();
  const hash = Buffer.from(keccak_256(new TextEncoder().encode(lower))).toString("hex");
  let checksummed = "0x";
  for (let i = 0; i < lower.length; i += 1) {
    checksummed += parseInt(hash[i], 16) >= 8 ? lower[i].toUpperCase() : lower[i];
  }
  const mixed = body !== lower && body !== body.toUpperCase();
  if (mixed && raw !== checksummed) {
    throw new SettlementError("Wallet address checksum does not match. Use the EIP-55 form or all lowercase.");
  }
  return checksummed;
}

function resolveChain(name) {
  const key = String(name || "base").trim().toLowerCase();
  const chain = CHAINS[key];
  if (!chain) {
    throw new SettlementError("MERCHANT_CHAIN must be base, base-sepolia, arbitrum, or arbitrum-sepolia.");
  }
  return { ...chain, usdc: checksumAddress(chain.usdc) };
}

function parseBps(value, fallback) {
  if (value === undefined || value === null || String(value).trim() === "") return fallback;
  const text = String(value).trim();
  if (!/^\d+$/.test(text)) {
    throw new SettlementError("PROTOCOL_FEE_BPS must be an integer from 0 to 9999.");
  }
  const n = Number(text);
  if (n >= 10_000) throw new SettlementError("PROTOCOL_FEE_BPS must be an integer from 0 to 9999.");
  return n;
}

function loadConfig(env = process.env) {
  const merchantRaw = String(env.MERCHANT_USDC_ADDRESS || "").trim();
  const merchantAddress = checksumAddress(merchantRaw || DEFAULT_MERCHANT_USDC_ADDRESS);
  const chain = resolveChain(env.MERCHANT_CHAIN || "base");
  if (chain.usdc.toLowerCase() === merchantAddress.toLowerCase()) {
    throw new SettlementError("MERCHANT_USDC_ADDRESS cannot be the USDC contract.");
  }
  const protocolFeeBps = parseBps(env.PROTOCOL_FEE_BPS, DEFAULT_PROTOCOL_FEE_BPS);
  const feeRaw = String(env.FEE_RECIPIENT_ADDRESS || "").trim();
  let feeRecipient = null;
  let feeRecipientSameAsMerchant = false;
  if (feeRaw) {
    const checksummed = checksumAddress(feeRaw);
    if (checksummed.toLowerCase() === merchantAddress.toLowerCase()) {
      feeRecipientSameAsMerchant = true;
    } else {
      feeRecipient = checksummed;
    }
  }
  return {
    merchantAddress,
    merchantSource: merchantRaw ? "env" : "default",
    chain: chain.chain,
    chainId: chain.chainId,
    chainName: chain.chainName,
    usdc: chain.usdc,
    testnet: chain.testnet,
    protocolFeeBps,
    feeRecipient,
    feeRecipientSameAsMerchant,
  };
}

/** Floor division in USDC base units. The remainder stays with the merchant. */
function feeUnits(amountUnits, bps) {
  if (!Number.isInteger(amountUnits) || !Number.isInteger(bps)) {
    throw new SettlementError("Fee math requires integers.");
  }
  if (amountUnits < 0 || bps < 0 || bps >= 10_000) {
    throw new SettlementError("Fee inputs are out of range.");
  }
  return Math.floor((amountUnits * bps) / 10_000);
}

function formatUsdc(units) {
  const negative = units < 0;
  const abs = Math.abs(units);
  const whole = Math.floor(abs / UNITS_PER_USDC);
  const frac = String(abs % UNITS_PER_USDC).padStart(6, "0");
  return `${negative ? "-" : ""}${whole}.${frac}`;
}

function formatUsd(cents) {
  const negative = cents < 0;
  const abs = Math.abs(cents);
  return `${negative ? "-" : ""}$${Math.floor(abs / 100)}.${String(abs % 100).padStart(2, "0")}`;
}

function settle(usdCents, spreadBps, protocolFeeBps, feeRecipientSet) {
  const gross = usdCents * UNITS_PER_CENT;
  const spread = feeUnits(gross, spreadBps);
  const after = gross - spread;
  const protocolFee = feeUnits(after, protocolFeeBps);
  if (feeRecipientSet && protocolFee >= after) {
    throw new SettlementError("Protocol fee leaves nothing for the merchant.");
  }
  const collected = Boolean(feeRecipientSet) && protocolFee > 0;
  const merchant = collected ? after - protocolFee : after;
  const feeOut = collected ? protocolFee : 0;
  return {
    gross_usdc_units: gross,
    spread_usdc_units: spread,
    usdc_after_spread_units: after,
    protocol_fee_usdc_units: protocolFee,
    fee_settlement_usdc_units: feeOut,
    merchant_usdc_units: merchant,
    fee_collected: collected,
  };
}

function feeNote(config, amounts) {
  const shown = `${formatUsdc(amounts.protocol_fee_usdc_units)} USDC`;
  const pct = (config.protocolFeeBps / 100).toFixed(2);
  if (amounts.fee_collected) {
    return `Protocol fee ${shown} (${pct}%, ${config.protocolFeeBps} bps of the USDC left after the provider spread) is deducted from the merchant settlement and is owed to ${config.feeRecipient}. Rounded down to a USDC base unit (6 decimals). Any remainder stays with the merchant. Nightshift does not transfer it.`;
  }
  if (config.feeRecipientSameAsMerchant) {
    return `FEE_RECIPIENT_ADDRESS is the merchant wallet, so the fee is not a second transfer. ${shown} stays inside the single settlement to the merchant.`;
  }
  return `Protocol fee ${shown} (${pct}%, ${config.protocolFeeBps} bps of the USDC left after the provider spread) is shown and is not deducted. FEE_RECIPIENT_ADDRESS is unset, so the fee is not collected and is not sent anywhere. The merchant is owed the full post-spread amount.`;
}

function quoteFromConfig(amount, provider, config) {
  if (typeof amount !== "string" || !/^\d{1,3}(\.\d{1,2})?$/.test(amount)) {
    throw new SettlementError("Enter an amount from $5.00 to $500.00 with up to two decimals.");
  }
  const [whole, frac = ""] = amount.split(".");
  const usdCents = Number(whole) * 100 + Number((frac + "00").slice(0, 2));
  if (usdCents < 500 || usdCents > 50_000) {
    throw new SettlementError("Enter an amount from $5.00 to $500.00 with up to two decimals.");
  }
  if (typeof provider !== "string" || !Object.prototype.hasOwnProperty.call(PROVIDERS, provider)) {
    throw new SettlementError("Choose a payment method.");
  }
  const method = PROVIDERS[provider];
  const amounts = settle(usdCents, method.spreadBps, config.protocolFeeBps, Boolean(config.feeRecipient));
  const feeDestination = amounts.fee_collected
    ? config.feeRecipient
    : (config.feeRecipientSameAsMerchant ? "Not split (fee address is the merchant wallet)" : "Not collected (no fee address)");
  const lines = [
    { label: "You pay", value: formatUsd(usdCents) },
    { label: "Gross USDC", value: `${formatUsdc(amounts.gross_usdc_units)} USDC` },
    { label: `Provider spread (${(method.spreadBps / 100).toFixed(2)}%)`, value: `${formatUsdc(amounts.spread_usdc_units)} USDC` },
    { label: "USDC after spread", value: `${formatUsdc(amounts.usdc_after_spread_units)} USDC` },
    { label: `Protocol fee (${(config.protocolFeeBps / 100).toFixed(2)}%)`, value: `${formatUsdc(amounts.protocol_fee_usdc_units)} USDC` },
    { label: "Fee destination", value: feeDestination },
    { label: "Merchant receives", value: `${formatUsdc(amounts.merchant_usdc_units)} USDC` },
    { label: "Merchant wallet", value: config.merchantAddress },
    { label: "Network", value: `${config.chainName} (${config.chainId})` },
    { label: "USDC contract", value: config.usdc },
  ];
  return {
    usd_cents: usdCents,
    provider,
    provider_label: method.label,
    spread_bps: method.spreadBps,
    protocol_fee_bps: config.protocolFeeBps,
    ...amounts,
    usdc_units: amounts.merchant_usdc_units,
    unit: "usdc-base-6",
    rounding: "floor-6-decimals",
    merchant_address: config.merchantAddress,
    fee_recipient: config.feeRecipient,
    fee_recipient_same_as_merchant: config.feeRecipientSameAsMerchant,
    chain: config.chain,
    chain_id: config.chainId,
    chain_name: config.chainName,
    usdc_contract: config.usdc,
    testnet: config.testnet,
    settlement: "merchant",
    transfers: false,
    custodial_usdc: false,
    fee_note: feeNote(config, amounts),
    custody_note: CUSTODY_NOTE,
    lines,
  };
}

function quoteFromRequest(body, config) {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    throw new SettlementError("Body must be a JSON object.");
  }
  const ignored = IGNORED_FIELDS.filter((key) => {
    if (!Object.prototype.hasOwnProperty.call(body, key)) return false;
    const value = body[key];
    return value !== undefined && value !== null && String(value).trim() !== "";
  });
  const rawAmount = body.amount !== undefined ? body.amount : body.usd;
  if (typeof rawAmount !== "string") {
    throw new SettlementError("Send the dollar amount as a string, for example \"100.00\".");
  }
  const quote = quoteFromConfig(rawAmount.trim(), body.provider, config);
  const addressIgnored = ignored.some((key) => ADDRESS_FIELDS.includes(key));
  return {
    ...quote,
    payer_recipient_ignored: addressIgnored,
    ignored_fields: ignored,
  };
}

function publicConfig(config, stripeMode) {
  return {
    merchantAddress: config.merchantAddress,
    merchantAddressSource: config.merchantSource,
    chain: config.chain,
    chainId: config.chainId,
    chainName: config.chainName,
    usdc: config.usdc,
    testnet: config.testnet,
    protocolFeeBps: config.protocolFeeBps,
    feeRecipient: config.feeRecipient,
    feeRecipientSameAsMerchant: config.feeRecipientSameAsMerchant,
    feeCollectedOnChain: Boolean(config.feeRecipient),
    stripe: stripeMode,
    transfers: false,
    custodialUsdc: false,
  };
}

function stripeModeFromKey(key) {
  if (!key) return "unconfigured";
  if (key.startsWith("sk_test_") || key.startsWith("rk_test_")) return "test";
  if (key.startsWith("sk_live_") || key.startsWith("rk_live_")) return "live-refused";
  return "invalid";
}

module.exports = {
  ADDRESS_FIELDS,
  CHAINS,
  CUSTODY_NOTE,
  DEFAULT_MERCHANT_USDC_ADDRESS,
  DEFAULT_PROTOCOL_FEE_BPS,
  PROVIDERS,
  SettlementError,
  checksumAddress,
  feeUnits,
  formatUsd,
  formatUsdc,
  loadConfig,
  publicConfig,
  quoteFromConfig,
  quoteFromRequest,
  resolveChain,
  settle,
  stripeModeFromKey,
};
