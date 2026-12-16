# NightShift Collective / Relay Checkout

**Test-mode payment integration and quote infrastructure.**

Express server that validates payment quotes, creates Stripe test Checkout Sessions and verifies webhook signatures.

Separate from the Sovereign Nexus verification engine. for the low-risk index. 

>  Checkout and webhook handling do not transfer USDC or fulfill orders. you can config that yourself 

## Architecture

``mermaid 🧜‍♀️ 
flowchart LR
    C["Client"] --> Q["Relay quote validation"]
    Q --> S["Stripe test checkout"]
    S --> W["Signed webhook"]
    W --> R["Acknowledgment / transferred: false"]
    classDef gold fill:#15130f,stroke:#c6a36b,color:#f1ede6
    class Q,S,W,R gold
```

## API

| Route | Purpose |
| --- | --- |
| GET /api/relay/config | Public configuration and test-mode status |
| POST /api/relay/quote | Validated payment quote |
| POST /api/relay/checkout | Create test Checkout Session |
| POST /create-checkout | Compatibility checkout route |
| POST /webhook | Verify Stripe signature and acknowledge event |

Merchant and fee information is included as metadata; it does not initiate a stablecoin transfer. A browser success parameter is not evidence of payment or fulfillment.

## Run locally

Install dependencies and run the included test suite:

```sh
npm install
npm test
npm start
```

Open http://localhost:3000 by default. The server can start without live payment credentials; Checkout requires a configured Stripe test key. Configure merchant and chain parameters as required by `relay/settlement.js`.

| Environment variable | Purpose |
| --- | --- |
| STRIPE_SECRET_KEY | Stripe test API key |
| STRIPE_WEBHOOK_SECRET | Signature verification |
| PUBLIC_BASE_URL / RENDER_EXTERNAL_URL | Checkout return URLs |
| PORT | Server port (default 3000) |

Keep all credentials outside Git and browser code.

## Source

- `server.js`: HTTP routes, Stripe session creation and webhook handling.
- `relay/settlement.js`: quote and settlement configuration logic.
- `relay/settlement.test.js` and `relay/server.test.js`: test suite.
- `public/`: website assets.

Deploy using a Node web service rather than static hosting if the API is required.

[Founder profile](https://github.com/kyronaextra) · [Sovereign Nexus](https://github.com/kyronaextra/sovereign-nexus)
