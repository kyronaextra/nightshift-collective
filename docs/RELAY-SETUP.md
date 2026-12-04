# Relay setup

Relay is the USD to USDC quote on Nightshift Collective (`/solutions/`). A payer pays the merchant. USDC is quoted to the merchant wallet below, not to a wallet the payer types. The page and the API do not broadcast a transfer.

## Merchant wallet

Set this in Render as `MERCHANT_USDC_ADDRESS`:

```
0xdb0857d91307703cca312fae7712e3c9dfe79e82
```

That string is all lowercase, which is a valid way to write the address. The server checks it and stores the EIP-55 checksum:

```
0xdb0857d91307703CCA312FaE7712e3C9dfe79E82
```

The same value is the code default in `relay/settlement.js` and `crew/relay_crew.py`. An environment variable replaces it. A typo does not fall back to the default. A wallet, recipient, chain, or amount on the HTTP body is ignored.

This is a public receiving address. It is not a secret and it is not a private key. Do not put a seed or a private key in the environment. The crew refuses those fields and has no signing code.

## Chain

This repository targets **Base**.

Evidence already in the tree before this change:

- `crew/relay_crew.py` watched Circle native USDC on Base, `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`, and read `BASE_RPC_URL`.
- The Relay page said the recipient wallet was on Base.

It does not target Arbitrum unless `MERCHANT_CHAIN` says so. The same Ethereum address can hold USDC on both chains, because both are EVM chains, but the USDC contracts are different. Confirm which chain the wallet should be funded on before any real transfer.

| `MERCHANT_CHAIN` | Chain id | Native USDC | Cash value |
| --- | --- | --- | --- |
| `base` (default) | 8453 | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` | Mainnet |
| `base-sepolia` | 84532 | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` | Testnet, none |
| `arbitrum` | 42161 | `0xaf88d065e77c8cC2239327C5EDb3A432268e5831` | Mainnet |
| `arbitrum-sepolia` | 421614 | `0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d` | Testnet, none |

Those contract addresses are Circle native USDC, checksummed. The listener uses the contract for `MERCHANT_CHAIN`. It does not call a remote procedure until `RPC_URL` or `BASE_RPC_URL` is set, and that call is a read.

## Protocol fee

`PROTOCOL_FEE_BPS` defaults to `100` (1.00%). It is applied to the USDC left after the payment-method spread (Venmo 0.80%, Cash App 0.95%, Wise 0.55%, Revolut 0.65%).

USDC has 6 decimals. One dollar is `1000000` base units. The fee uses integer floor division:

```
fee_base_units = floor(usdc_after_spread * PROTOCOL_FEE_BPS / 10000)
```

The leftover fraction of a base unit stays with the merchant. For a whole-cent amount the provider spread itself is exact (`cents * spread_bps` base units). The fee can be a fraction of a unit and is then rounded down.

Example, $100.00 by Wise, fee 100 bps, and a distinct fee address:

| Line | Base units | USDC |
| --- | --- | --- |
| Gross | 100000000 | 100.000000 |
| Provider spread (55 bps) | 550000 | 0.550000 |
| After spread | 99450000 | 99.450000 |
| Protocol fee (100 bps of the remainder) | 994500 | 0.994500 |
| Merchant receives | 98455500 | 98.455500 |

If `FEE_RECIPIENT_ADDRESS` is empty, the fee is still shown and is **not** deducted. The merchant is owed the full post-spread amount (99.450000 USDC in the example). Nothing is sent to a fee address, because there is nowhere to send it and this service does not send it anyway.

If the fee address is the same as the merchant wallet, it is not treated as a second destination. One quoted amount goes to the merchant.

A payer cannot set `protocol_fee_bps`, `fee_recipient`, or `usdc_units`.

## What is held, and what is not

USDC is not custodial in this repository.

- The Node server records the merchant address and will create a Stripe Checkout Session only for an `sk_test_` or `rk_test_` key.
- That Checkout charge is fiat. In Stripe, a successful charge sits in the platform Stripe balance. Stripe Checkout does not mint USDC and this code does not ask it to.
- `sk_live_` and `rk_live_` are refused. No charge is created.
- The webhook answers `checkout.session.completed` with `transferred: false`. It does not call a transfer API.
- The Python worker can read USDC transfer logs and mark a matching mandate released in SQLite. Release is a ledger flag. The worker has no key and cannot send USDC.
- There is no onramp, no hot wallet, and no smart-contract splitter in this repo.

So a card payment does not become USDC in the merchant wallet by itself. A non-custodial settlement would be an onramp or the payer sending USDC directly to `0xdb0857d91307703CCA312FaE7712e3C9dfe79E82` on the confirmed chain, with a second transfer to `FEE_RECIPIENT_ADDRESS` when that address is set and the quote says the fee is deducted. That sender is not built. A one-destination onramp cannot split the fee. Until a splitter or a second transfer exists, leave `FEE_RECIPIENT_ADDRESS` empty so the quote's merchant amount is the full post-spread figure.

The website and the Python worker do not share a database. Locking a quote in the browser does not create a crew mandate. A Stripe test checkout does not either.

## Environment variables

Set these on the Render **web service**. `.env.example` has the same names.

| Variable | Required | Example | Notes |
| --- | --- | --- | --- |
| `PORT` | Set by Render | `10000` | The process listens on `0.0.0.0:$PORT`. |
| `MERCHANT_USDC_ADDRESS` | Set it in Render | `0xdb0857d91307703cca312fae7712e3c9dfe79e82` | Settlement destination. Checksummed at startup. |
| `MERCHANT_CHAIN` | Set it after confirming | `base` | Default `base`. See the table above. |
| `PROTOCOL_FEE_BPS` | Optional | `100` | Integer `0`–`9999`. Default `100`. |
| `FEE_RECIPIENT_ADDRESS` | Optional | empty | Distinct address deducts the fee on the quote. Empty means the fee is shown and not collected. |
| `STRIPE_SECRET_KEY` | Only for test checkout | `sk_test_...` | Live keys are refused. Quotes work with this unset. |
| `STRIPE_WEBHOOK_SECRET` | Only to verify webhooks | `whsec_...` | Dashboard or Stripe CLI signing secret. |
| `PUBLIC_BASE_URL` | Optional | `https://nightshiftcollective.net` | Success and cancel URLs. Falls back to `RENDER_EXTERNAL_URL`, which Render sets. |
| `RENDER_EXTERNAL_URL` | Set by Render | | Do not invent this locally unless you want return URLs pointed there. |

Python background worker, only if you run `python crew/relay_crew.py`. Use the same merchant, chain, and fee variables. Install `crew/requirements.txt` (`pycryptodome`) so address checksums work.

| Variable | Required | Example | Notes |
| --- | --- | --- | --- |
| `CREW_MODE` | Optional | `demo` | `demo` never marks a release. `live` marks a release in SQLite and still does not transfer. |
| `CREW_TOKEN` | If the port is reachable | long random string | Without it the HTTP API binds to localhost only. |
| `CREW_HOST` | Optional | | Defaults to `0.0.0.0` when `CREW_TOKEN` is set, otherwise `127.0.0.1`. |
| `DATABASE_PATH` | Optional | `/var/data/relay.db` | Default is `crew/relay.db` on local disk. Render's disk is ephemeral unless you attach a persistent disk. |
| `RPC_URL` | Optional | a Base Sepolia HTTPS URL | Read-only. Unset means the listener does not query a chain. |
| `BASE_RPC_URL` | Optional | | Used when `RPC_URL` is empty. There is no built-in mainnet URL. |
| `WEBHOOK_URL` | Optional | | Where the worker POSTs mandate events. |
| `WEBHOOK_SECRET` | Optional | | HMAC for `x-relay-signature`. This is not the Stripe secret. |
| `POLL_SECONDS` | Optional | `15` | Loop delay. |

`GET /api/relay/config` reports the merchant address, chain, fee, and Stripe mode (`test`, `unconfigured`, `live-refused`, or `invalid`). It does not report secrets. `merchantAddressSource` is `env` when the variable is set and `default` when the code default is in use.

## Stripe

Dashboard mode: **test**.

Webhook endpoint, both hosts if both serve this Node app:

- `https://nightshiftcollective.net/webhook`
- `https://nightshift-collective.onrender.com/webhook`

The route is `POST /webhook`. A static site does not serve it.

Events to send:

- `checkout.session.completed`
- `checkout.session.expired`
- `checkout.session.async_payment_failed`
- `payment_intent.payment_failed`
- `charge.refunded`

Put the signing secret in `STRIPE_WEBHOOK_SECRET`. The handler checks the signature, logs the event type, and returns `{ "received": true, "transferred": false }`.

Checkout is `POST /api/relay/checkout` (and the older `POST /create-checkout`). The card amount is the quoted USD. Metadata carries the merchant address, chain, USDC contract, merchant base units, and fee. The payer's wallet is not copied into the session.

The old Relay page mentioned Stripe product `prod_Vimg9QJwRIe587`. This server does not use that product id. Do not assume it is a test-mode product.

## Render

There is no `render.yaml`. This change does not alter the Render service, its env, or its deploys.

The site README says to deploy a static site. The quote API will not run on a static site. Relay needs a **Web Service**:

- Build command: `npm install`
- Start command: `npm start` (`node server.js`)
- Health check can be `GET /api/relay/config`
- The process binds `0.0.0.0` and `PORT`

The Python worker is a separate Background Worker if you want reconciliation:

- Build: `pip install -r crew/requirements.txt`
- Start: `python crew/relay_crew.py`

Local SQLite disappears when a Render service restarts or spins down, unless a persistent disk is attached. That database holds mandates, not USDC.

Free web services spin down after inactivity. A spin-down does not move money. It does drop an in-memory process and an ephemeral database file.

## Test-mode checklist

Do this before any live key or mainnet transfer.

1. `npm test`
2. `python3 crew/test_relay_crew.py`
3. Export `MERCHANT_USDC_ADDRESS`, `MERCHANT_CHAIN=base-sepolia` if you want the quote labeled as testnet, and `PROTOCOL_FEE_BPS=100`. Leave `STRIPE_SECRET_KEY` unset for the first pass, or set an `sk_test_` key. Do not export `sk_live_`.
4. `npm start`, then open `/solutions/`.
5. The banner shows the checksummed merchant address. There is no wallet field.
6. `POST /api/relay/quote` with `{ "amount": "100.00", "provider": "wise", "wallet": "0x2222222222222222222222222222222222222222" }`. The response `merchant_address` is the merchant checksum, `payer_recipient_ignored` is true, and the payer address is not in the body.
7. `GET /api/relay/config` shows `transfers: false` and no secret.
8. With an `sk_test_` key, create a checkout and pay with Stripe's test card `4242 4242 4242 4242`. Confirm the session metadata merchant address. Confirm no USDC balance changed.
9. Forward test webhooks with the Stripe CLI to `localhost:$PORT/webhook`. Confirm the response is `transferred: false`.
10. Point `MERCHANT_CHAIN` at `base` only after you mean Base mainnet quotes. Starting the server still does not send USDC.
11. Leave `BASE_RPC_URL` empty unless you intend the worker to read logs. Use a testnet URL for that experiment. Do not send mainnet USDC to "see if it reconciles."

## Still required before real money

1. Confirm Base versus Arbitrum with the owner. The address format is the same. The USDC contract is not.
2. Put the env vars on the Render web service and switch that service from a static site to a web service if it is still static. This branch does not do that.
3. Decide whether the protocol fee is collected. If yes, choose a fee address the owner controls and accept that no code here performs the split. If no, leave `FEE_RECIPIENT_ADDRESS` empty.
4. Choose how USD becomes USDC in the merchant wallet. The honest options are a payer or onramp transfer directly to that wallet, or a future non-custodial onramp session whose destination is set on the server. A platform hot wallet would be custodial and is not implemented. Stripe fiat in the platform balance is custodial and is not USDC.
5. If the worker should reconcile those incoming transfers, run it with the same merchant env, a read-only RPC, and a persistent disk. `CREW_MODE=live` only changes the SQLite status.
6. Connect the website checkout to mandate creation if a card payment should show up in the worker. That link does not exist yet.
7. Two open quotes for the same USDC amount share one merchant wallet. The worker attaches an incoming transfer to the oldest exact amount. Identical amounts can attach to the wrong order.
8. Age verification at `/verify/` is a separate demo. It is not part of settlement.
