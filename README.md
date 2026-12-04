# NightShift — Invoice Checkout

An Express website server with Stripe invoice-checkout and webhook routes.

This is `kyronaextra/nightshift-collective`. The portfolio website and separate Relay test-checkout project live in [NIGHTSHIFTCOLLECTIVE](https://github.com/kyronaextra/NIGHTSHIFTCOLLECTIVE).

## Structure

| Path | Purpose |
| --- | --- |
| `index.html` | Root website page |
| `public/` | Static files served by Express |
| `server.js` | Express server, Stripe checkout and webhook routes |
| `crew/` | Additional site files |
| `package.json` | Dependencies and start command |

## Run the server

Configure environment variables before starting:

| Variable | Purpose |
| --- | --- |
| `STRIPE_SECRET_KEY` | Server-side Stripe API key; use a test key for development |
| `STRIPE_WEBHOOK_SECRET` | Signature verification for `POST /webhook` |
| `RENDER_EXTERNAL_URL` | Absolute base URL for checkout return URLs |
| `PORT` | Server port; defaults to 3000 |

Keep credentials out of Git and browser code. With those variables set:

```bash
npm install
npm start
```

Open http://localhost:3000 when using the default port.

## Request flow

1. Express serves `public/`.
2. `POST /create-checkout` accepts a USD amount and creates a Stripe Checkout Session.
3. `POST /webhook` verifies the Stripe signature and logs the event type.

The webhook currently acknowledges events; it does not implement order fulfillment. A success query parameter is not payment verification.

## Deployment

The Node checkout server requires a web service. Static hosting can serve HTML but cannot run its checkout or webhook routes.

The portfolio publishing project is maintained separately in [NIGHTSHIFTCOLLECTIVE](https://github.com/kyronaextra/NIGHTSHIFTCOLLECTIVE). Check which service and repository a domain uses before changing deployment settings.
