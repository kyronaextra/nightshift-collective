"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  checksumAddress,
  feeUnits,
  loadConfig,
  quoteFromRequest,
  resolveChain,
} = require("./settlement");

const OWNER = "0xdb0857d91307703cca312fae7712e3c9dfe79e82";
const OWNER_CHECKSUM = "0xdb0857d91307703CCA312FaE7712e3C9dfe79E82";
const PAYER = "0x2222222222222222222222222222222222222222";
const FEE = "0x4444444444444444444444444444444444444444";

test("checksums the merchant address and the EIP-55 vectors", () => {
  assert.equal(checksumAddress(OWNER), OWNER_CHECKSUM);
  assert.equal(checksumAddress(OWNER_CHECKSUM), OWNER_CHECKSUM);
  assert.equal(
    checksumAddress("0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"),
    "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
  );
  assert.equal(
    checksumAddress("0xFB6916095CA1DF60BB79CE92CE3EA74C37C5D359"),
    "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
  );
  assert.throws(
    () => checksumAddress("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD"),
    /checksum/,
  );
  assert.throws(() => checksumAddress("0x" + "0".repeat(40)), /nonzero/);
  assert.throws(() => checksumAddress("0x1234"), /40 hexadecimal/);
});

test("defaults to the owner wallet on Base and lets env replace it", () => {
  const config = loadConfig({});
  assert.equal(config.merchantAddress, OWNER_CHECKSUM);
  assert.equal(config.merchantSource, "default");
  assert.equal(config.chain, "base");
  assert.equal(config.chainId, 8453);
  assert.equal(config.usdc, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913");
  assert.equal(config.testnet, false);
  assert.equal(config.protocolFeeBps, 100);
  assert.equal(config.feeRecipient, null);

  const other = "0x9999999999999999999999999999999999999999";
  const overridden = loadConfig({
    MERCHANT_USDC_ADDRESS: other,
    MERCHANT_CHAIN: "arbitrum",
    PROTOCOL_FEE_BPS: "30",
    FEE_RECIPIENT_ADDRESS: FEE,
  });
  assert.equal(overridden.merchantAddress, checksumAddress(other));
  assert.notEqual(overridden.merchantAddress.toLowerCase(), OWNER);
  assert.equal(overridden.merchantSource, "env");
  assert.equal(overridden.chain, "arbitrum");
  assert.equal(overridden.chainId, 42161);
  assert.equal(overridden.usdc, "0xaf88d065e77c8cC2239327C5EDb3A432268e5831");
  assert.equal(overridden.protocolFeeBps, 30);
  assert.equal(overridden.feeRecipient, checksumAddress(FEE));
});

test("rejects a bad merchant address instead of falling back, and rejects unknown chains", () => {
  assert.throws(() => loadConfig({ MERCHANT_USDC_ADDRESS: "0x1234" }), /40 hexadecimal/);
  assert.throws(() => loadConfig({ MERCHANT_CHAIN: "ethereum" }), /MERCHANT_CHAIN/);
  assert.throws(
    () => checksumAddress("0xaf88d065e77c8cC2239327C5EDB3A432268e5831"),
    /checksum/,
  );
  const sepolia = resolveChain("base-sepolia");
  assert.equal(sepolia.chainId, 84532);
  assert.equal(sepolia.testnet, true);
  assert.equal(sepolia.usdc, "0x036CbD53842c5426634e7929541eC2318f3dCF7e");
});

test("floors the protocol fee to 6-decimal base units and the parts sum to the gross", () => {
  assert.equal(feeUnits(10001, 1), 1);
  assert.equal(feeUnits(10001, 1) + (10001 - feeUnits(10001, 1)), 10001);

  const config = loadConfig({ FEE_RECIPIENT_ADDRESS: FEE, PROTOCOL_FEE_BPS: "100" });
  const odd = quoteFromRequest({ amount: "10.01", provider: "venmo" }, config);
  assert.equal(odd.gross_usdc_units, 10_010_000);
  assert.equal(odd.spread_usdc_units, 80_080);
  assert.equal(odd.usdc_after_spread_units, 9_929_920);
  assert.equal(odd.protocol_fee_usdc_units, 99_299);
  assert.equal(odd.fee_settlement_usdc_units, 99_299);
  assert.equal(odd.merchant_usdc_units, 9_830_621);
  assert.equal(
    odd.spread_usdc_units + odd.fee_settlement_usdc_units + odd.merchant_usdc_units,
    odd.gross_usdc_units,
  );

  const half = quoteFromRequest(
    { amount: "5.00", provider: "cashapp" },
    loadConfig({ FEE_RECIPIENT_ADDRESS: FEE, PROTOCOL_FEE_BPS: "30" }),
  );
  assert.equal(half.protocol_fee_usdc_units, 14_857);
  assert.equal(half.merchant_usdc_units, 4_937_643);
  assert.equal(half.spread_usdc_units, 47_500);
});

test("shows the fee and deducts it only when a distinct fee address is set", () => {
  const open = quoteFromRequest({ amount: "100.00", provider: "wise" }, loadConfig({}));
  assert.equal(open.protocol_fee_usdc_units, 994_500);
  assert.equal(open.fee_settlement_usdc_units, 0);
  assert.equal(open.merchant_usdc_units, 99_450_000);
  assert.equal(open.fee_collected, false);
  assert.match(open.fee_note, /not deducted/);
  assert.equal(open.lines.find((line) => line.label === "Merchant wallet").value, OWNER_CHECKSUM);

  const closed = quoteFromRequest(
    { amount: "100.00", provider: "wise" },
    loadConfig({ FEE_RECIPIENT_ADDRESS: FEE }),
  );
  assert.equal(closed.fee_settlement_usdc_units, 994_500);
  assert.equal(closed.merchant_usdc_units, 98_455_500);
  assert.equal(closed.fee_collected, true);
  assert.equal(closed.fee_recipient, checksumAddress(FEE));
  assert.match(closed.fee_note, /deducted/);
  assert.match(closed.custody_note, /does not mint or send USDC/);
});

test("a payer-supplied recipient is ignored", () => {
  const config = loadConfig({});
  const quote = quoteFromRequest({
    amount: "100.00",
    provider: "wise",
    wallet: PAYER,
    recipient: "0x3333333333333333333333333333333333333333",
    merchant_address: "0x5555555555555555555555555555555555555555",
    chain: "arbitrum",
    usdc_units: 1,
    protocol_fee_bps: 0,
  }, config);
  assert.equal(quote.payer_recipient_ignored, true);
  assert.equal(quote.merchant_address, OWNER_CHECKSUM);
  assert.equal(quote.chain, "base");
  assert.equal(quote.usdc_contract, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913");
  assert.equal(quote.usdc_units, 99_450_000);
  assert.equal(quote.protocol_fee_bps, 100);
  assert.equal(quote.transfers, false);
  const encoded = JSON.stringify(quote);
  assert.equal(encoded.includes(PAYER), false);
  assert.equal(encoded.includes("0x3333333333333333333333333333333333333333"), false);
  assert.equal(encoded.includes("0x5555555555555555555555555555555555555555"), false);
});

test("garbage in the wallet field does not select a destination or reject the quote", () => {
  const quote = quoteFromRequest({
    amount: "25.00",
    provider: "revolut",
    wallet: "not-an-address",
  }, loadConfig({}));
  assert.equal(quote.payer_recipient_ignored, true);
  assert.equal(quote.merchant_address, OWNER_CHECKSUM);
  assert.equal(quote.settlement, "merchant");
});
