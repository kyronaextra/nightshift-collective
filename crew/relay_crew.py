"""Night shift: one Python process, five jobs, no keys.

  clerk       locks a quote into a mandate
  expiry      closes a mandate that outlives its lock
  listener    reads USDC transfers on Base (it cannot send one)
  reconciler  matches a transfer to a mandate, in USDC base units
  notifier    posts one signed webhook per status change

Where AP2 / x402 setups break, and what this process does instead:

  Authorization. A mandate must name the agent and the particular
  purchase. One open mandate per taskId until receipt, refund, or expiry.
  Authenticity. A later request is accepted only when the agent, the
  purchase, the payee, and both units match that mandate.
  Accountability. Events are append-only and hashed to the previous
  line, so a bad payment can be told from the one the user allowed.

  Unit drift. USD cents and USDC base units (6 decimals) are different
  types. They are converted at the boundary and never compared raw.
  Missing taskId. A mandate without a taskId is refused. Every webhook
  carries the same taskId.
  Keys in the prompt path. A private key, seed, or 32-byte hex is
  refused. This process has no signing code.
  Samples are not production. CREW_MODE defaults to demo. Demo never
  releases funds. Live mode has to be set on purpose.

The settlement wallet is the merchant address from the server environment.
A wallet, recipient, or chain on the request is ignored. This process never
signs and never broadcasts a transfer. Live mode only marks a matching
incoming transfer as released in the local ledger.

Run:  python crew/relay_crew.py
24/7: a Render background worker, start command `python crew/relay_crew.py`
Env:  PORT, CREW_TOKEN, CREW_MODE=demo|live, DATABASE_PATH,
      MERCHANT_USDC_ADDRESS, MERCHANT_CHAIN, PROTOCOL_FEE_BPS,
      FEE_RECIPIENT_ADDRESS, BASE_RPC_URL or RPC_URL (read-only, optional),
      WEBHOOK_URL, WEBHOOK_SECRET, POLL_SECONDS
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SAMPLE_WALLET = "0x1111111111111111111111111111111111111111"
DEFAULT_MERCHANT_USDC_ADDRESS = "0xdb0857d91307703cca312fae7712e3c9dfe79e82"
DEFAULT_PROTOCOL_FEE_BPS = 100
# Native Circle USDC. The repo's listener and the Relay page were written for Base.
CHAINS = {
    "base": (8453, USDC_BASE, False, "Base"),
    "base-sepolia": (84532, "0x036CbD53842c5426634e7929541eC2318f3dCF7e", True, "Base Sepolia"),
    "arbitrum": (42161, "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", False, "Arbitrum One"),
    "arbitrum-sepolia": (421614, "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d", True, "Arbitrum Sepolia"),
}
PAYER_RECIPIENT_FIELDS = (
    "wallet", "recipient", "destination", "to", "payee", "merchant",
    "merchant_address", "merchantAddress",
)
SPREAD_BPS = {"venmo": 80, "cashapp": 95, "wise": 55, "revolut": 65}
TERMINAL = {"released", "refunded", "expired"}
ALLOWED = {
    "created": {"quoted"},
    "quoted": {"awaiting_fiat"},
    "awaiting_fiat": {"proof_pending", "expired"},
    "proof_pending": {"filled", "proof_failed"},
    "proof_failed": {"challenged", "expired"},
    "filled": {"released"},
    "challenged": {"released", "refunded"},
}
QUOTE_TTL_MS = 15 * 60 * 1000
WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
KEY_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
AMOUNT_RE = re.compile(r"^\d{1,3}(\.\d{1,2})?$")
KEY_FIELDS = {
    "private_key", "privatekey", "secret_key", "secretkey", "seed",
    "mnemonic", "signing_key", "signingkey", "raw_key", "rawkey",
}
OPEN_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS one_open_mandate ON mandates(task_id) "
    "WHERE status NOT IN ('released', 'refunded', 'expired')"
)


class CrewError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def cents_to_usdc_units(usd_cents: int, spread_bps: int) -> int:
    """Convert a dollar amount into USDC base units. $1.00 at 0 bps is 1_000_000.

    Cents and base units are not the same integer. Callers must use the
    return value. Comparing usd_cents to a transfer amount is the unit-drift bug.
    """
    if not isinstance(usd_cents, int) or isinstance(usd_cents, bool):
        raise CrewError("usd_cents must be an integer number of cents.")
    if not isinstance(spread_bps, int) or isinstance(spread_bps, bool):
        raise CrewError("spread_bps must be an integer.")
    if usd_cents < 0 or not 0 <= spread_bps < 10_000:
        raise CrewError("Spread or amount is out of range.")
    return usd_cents * (10_000 - spread_bps)


def _keccak256(data: bytes) -> bytes:
    from Crypto.Hash import keccak

    digest = keccak.new(digest_bits=256)
    digest.update(data)
    return digest.digest()


def checksum_address(value: str) -> str:
    """EIP-55 checksum. All-lowercase and all-uppercase hex are accepted."""
    if not isinstance(value, str):
        raise CrewError("Wallet address must be a string.")
    raw = value.strip()
    if not WALLET_RE.fullmatch(raw):
        raise CrewError("Wallet address must be 0x followed by 40 hexadecimal characters.")
    body = raw[2:]
    if body.lower() == "0" * 40:
        raise CrewError("Wallet address must be nonzero.")
    lower = body.lower()
    digest = _keccak256(lower.encode("ascii")).hex()
    checksummed = "0x" + "".join(
        char.upper() if int(digest[index], 16) >= 8 else char
        for index, char in enumerate(lower)
    )
    mixed = body != lower and body != body.upper()
    if mixed and raw != checksummed:
        raise CrewError("Wallet address checksum does not match. Use the EIP-55 form or all lowercase.")
    return checksummed


def resolve_chain(name: str | None) -> dict:
    key = (name or "base").strip().lower()
    if key not in CHAINS:
        raise CrewError("MERCHANT_CHAIN must be base, base-sepolia, arbitrum, or arbitrum-sepolia.")
    chain_id, usdc, testnet, label = CHAINS[key]
    return {
        "name": key,
        "label": label,
        "chain_id": chain_id,
        "usdc": checksum_address(usdc),
        "testnet": testnet,
    }


def parse_fee_bps(value, default: int = DEFAULT_PROTOCOL_FEE_BPS) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise CrewError("PROTOCOL_FEE_BPS must be an integer from 0 to 9999.")
    if isinstance(value, str) and not value.strip().isdigit():
        raise CrewError("PROTOCOL_FEE_BPS must be an integer from 0 to 9999.")
    parsed = int(value)
    if parsed < 0 or parsed >= 10_000:
        raise CrewError("PROTOCOL_FEE_BPS must be an integer from 0 to 9999.")
    return parsed


def fee_units(amount_units: int, bps: int) -> int:
    """Floor to a USDC base unit. The caller keeps the remainder."""
    if isinstance(amount_units, bool) or isinstance(bps, bool):
        raise CrewError("Fee math requires integers.")
    if not isinstance(amount_units, int) or not isinstance(bps, int):
        raise CrewError("Fee math requires integers.")
    if amount_units < 0 or bps < 0 or bps >= 10_000:
        raise CrewError("Fee inputs are out of range.")
    return (amount_units * bps) // 10_000


def settlement_amounts(usd_cents: int, spread_bps: int, protocol_fee_bps: int, fee_recipient_set: bool) -> dict:
    gross = usd_cents * 10_000
    spread = fee_units(gross, spread_bps)
    after = gross - spread
    protocol_fee = fee_units(after, protocol_fee_bps)
    if fee_recipient_set and protocol_fee >= after:
        raise CrewError("Protocol fee leaves nothing for the merchant.")
    collected = bool(fee_recipient_set) and protocol_fee > 0
    return {
        "gross_usdc_units": gross,
        "spread_usdc_units": spread,
        "usdc_after_spread_units": after,
        "protocol_fee_usdc_units": protocol_fee,
        "fee_settlement_usdc_units": protocol_fee if collected else 0,
        "merchant_usdc_units": after - protocol_fee if collected else after,
        "fee_collected": collected,
    }


def payer_supplied_recipient(payload: dict) -> bool:
    for field in PAYER_RECIPIENT_FIELDS:
        if field not in payload:
            continue
        value = payload[field]
        if value is None or value == "":
            continue
        return True
    return False


def quote_amount(amount: str, provider: str) -> dict:
    if not isinstance(amount, str) or not AMOUNT_RE.fullmatch(amount):
        raise CrewError("Enter an amount from $5.00 to $500.00 with up to two decimals.")
    whole, _, frac = amount.partition(".")
    usd_cents = int(whole) * 100 + int((frac + "00")[:2])
    if usd_cents < 500 or usd_cents > 50_000:
        raise CrewError("Enter an amount from $5.00 to $500.00 with up to two decimals.")
    if provider not in SPREAD_BPS:
        raise CrewError("Choose a payment method.")
    spread = SPREAD_BPS[provider]
    return {
        "usd_cents": usd_cents,
        "spread_bps": spread,
        "usdc_units": cents_to_usdc_units(usd_cents, spread),
        "unit": "usdc-base-6",
    }


def reject_keys(value, where="body") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower().replace("-", "_") in KEY_FIELDS:
                raise CrewError(f"Refusing {key}. Keys do not belong in this process.", 400)
            reject_keys(item, str(key))
    elif isinstance(value, list):
        for item in value:
            reject_keys(item, where)
    elif isinstance(value, str) and KEY_RE.fullmatch(value.strip()):
        raise CrewError(f"Refusing a private key in {where}.", 400)


def require_task_id(value) -> str:
    if not isinstance(value, str):
        raise CrewError("Missing taskId. The merchant cannot match this payload.", 400)
    task_id = value.strip()
    if not task_id or len(task_id) > 128:
        raise CrewError("Missing taskId. The merchant cannot match this payload.", 400)
    return task_id


def transition(status: str, nxt: str) -> str:
    if nxt not in ALLOWED.get(status, ()):
        raise CrewError(f"Cannot move {status} to {nxt}.", 409)
    return nxt


def classify_payment(expected_units: int, paid_units: int) -> str:
    if not isinstance(paid_units, int) or isinstance(paid_units, bool) or paid_units < 0:
        raise CrewError("paid usdc_units must be a non-negative integer.")
    if paid_units == expected_units:
        return "exact"
    if paid_units < expected_units:
        return "partial"
    return "over"


def sign_body(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class Store:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS mandates (
              id TEXT PRIMARY KEY,
              task_id TEXT NOT NULL,
              ref TEXT NOT NULL,
              provider TEXT NOT NULL,
              wallet TEXT NOT NULL,
              agent TEXT NOT NULL,
              reference TEXT NOT NULL,
              usd_cents INTEGER NOT NULL,
              spread_bps INTEGER NOT NULL,
              usdc_units INTEGER NOT NULL,
              status TEXT NOT NULL,
              expires_at INTEGER NOT NULL,
              receipt_json TEXT,
              created_at INTEGER NOT NULL,
              protocol_fee_bps INTEGER NOT NULL DEFAULT 0,
              protocol_fee_usdc_units INTEGER NOT NULL DEFAULT 0,
              fee_settlement_usdc_units INTEGER NOT NULL DEFAULT 0,
              fee_recipient TEXT,
              merchant_chain TEXT,
              gross_usdc_units INTEGER,
              spread_usdc_units INTEGER
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              task_id TEXT NOT NULL,
              status TEXT NOT NULL,
              at INTEGER NOT NULL,
              note TEXT,
              prev_hash TEXT NOT NULL,
              entry_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              event_key TEXT NOT NULL UNIQUE,
              body TEXT NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0,
              next_at INTEGER NOT NULL,
              delivered_at INTEGER,
              last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS seen_tx (
              tx TEXT PRIMARY KEY,
              task_id TEXT,
              usdc_units INTEGER,
              at INTEGER
            );
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            """
        )
        self.db.execute(OPEN_INDEX)
        self._ensure_columns()
        self.db.commit()

    def _ensure_columns(self) -> None:
        wanted = (
            ("protocol_fee_bps", "INTEGER NOT NULL DEFAULT 0"),
            ("protocol_fee_usdc_units", "INTEGER NOT NULL DEFAULT 0"),
            ("fee_settlement_usdc_units", "INTEGER NOT NULL DEFAULT 0"),
            ("fee_recipient", "TEXT"),
            ("merchant_chain", "TEXT"),
            ("gross_usdc_units", "INTEGER"),
            ("spread_usdc_units", "INTEGER"),
        )
        have = {row[1] for row in self.db.execute("PRAGMA table_info(mandates)")}
        for name, decl in wanted:
            if name not in have:
                self.db.execute(f"ALTER TABLE mandates ADD COLUMN {name} {decl}")

    def trail_intact(self, task_id: str) -> bool:
        prev = "0" * 64
        rows = self.db.execute(
            "SELECT task_id, status, at, note, prev_hash, entry_hash FROM events WHERE task_id = ? ORDER BY id",
            (task_id,),
        )
        for row in rows:
            payload = "|".join((prev, row["task_id"], row["status"], str(row["at"]), row["note"] or ""))
            digest = hashlib.sha256(payload.encode()).hexdigest()
            if row["prev_hash"] != prev or row["entry_hash"] != digest:
                return False
            prev = digest
        return True

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return row["v"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, value),
        )

    def open_mandate(self, task_id: str):
        return self.db.execute(
            "SELECT * FROM mandates WHERE task_id = ? AND status NOT IN ('released','refunded','expired')",
            (task_id,),
        ).fetchone()

    def add_event(self, task_id: str, status: str, now: int, note: str = "") -> None:
        previous = self.db.execute(
            "SELECT entry_hash FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        prev_hash = previous["entry_hash"] if previous else "0" * 64
        payload = "|".join((prev_hash, task_id, status, str(now), note))
        entry_hash = hashlib.sha256(payload.encode()).hexdigest()
        self.db.execute(
            "INSERT INTO events(task_id, status, at, note, prev_hash, entry_hash) VALUES(?, ?, ?, ?, ?, ?)",
            (task_id, status, now, note, prev_hash, entry_hash),
        )
        body = None
        row = self.db.execute("SELECT * FROM mandates WHERE task_id = ? ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
        if row is not None:
            body = canonical_event(row, status, now, note)
            self.db.execute(
                "INSERT OR IGNORE INTO outbox(event_key, body, next_at) VALUES(?, ?, ?)",
                (f"{task_id}:{status}:{now}", json.dumps(body, separators=(",", ":")), now),
            )


def canonical_event(row, status: str, now: int, note: str) -> dict:
    receipt = json.loads(row["receipt_json"]) if row["receipt_json"] else None
    return {
        "taskId": row["task_id"],
        "status": status,
        "usd_cents": row["usd_cents"],
        "usdc_units": row["usdc_units"],
        "unit": "usdc-base-6",
        "wallet": row["wallet"],
        "merchant_address": row["wallet"],
        "protocol_fee_bps": row["protocol_fee_bps"],
        "protocol_fee_usdc_units": row["protocol_fee_usdc_units"],
        "fee_settlement_usdc_units": row["fee_settlement_usdc_units"],
        "fee_recipient": row["fee_recipient"],
        "chain": row["merchant_chain"],
        "gross_usdc_units": row["gross_usdc_units"],
        "spread_usdc_units": row["spread_usdc_units"],
        "agent": row["agent"],
        "reference": row["reference"],
        "ref": row["ref"],
        "note": note,
        "at": now,
        "receipt": receipt,
    }


class Crew:
    def __init__(
        self,
        store: Store,
        mode: str = "demo",
        rpc_url: str = "",
        webhook_url: str = "",
        webhook_secret: str = "",
        merchant_address: str | None = None,
        chain: str = "base",
        protocol_fee_bps: int | str | None = None,
        fee_recipient: str | None = None,
    ):
        if mode not in {"demo", "live"}:
            raise CrewError("CREW_MODE must be demo or live.")
        self.mode = mode
        chain_info = resolve_chain(chain)
        self.chain_name = chain_info["name"]
        self.chain_label = chain_info["label"]
        self.chain_id = chain_info["chain_id"]
        self.usdc_address = chain_info["usdc"]
        self.testnet = chain_info["testnet"]
        self.merchant_address = checksum_address(merchant_address or DEFAULT_MERCHANT_USDC_ADDRESS)
        if self.usdc_address.lower() == self.merchant_address.lower():
            raise CrewError("MERCHANT_USDC_ADDRESS cannot be the USDC contract.")
        self.protocol_fee_bps = parse_fee_bps(protocol_fee_bps)
        self.fee_recipient_same_as_merchant = False
        if fee_recipient:
            recipient = checksum_address(fee_recipient)
            if recipient.lower() == self.merchant_address.lower():
                self.fee_recipient = None
                self.fee_recipient_same_as_merchant = True
            else:
                self.fee_recipient = recipient
        else:
            self.fee_recipient = None
        if self.mode == "live" and self.merchant_address.lower() == SAMPLE_WALLET:
            raise CrewError("The sample wallet is not a production destination.", 409)
        self.store = store
        self.rpc_url = rpc_url
        self.webhook_url = webhook_url
        self.webhook_secret = webhook_secret
        self.jobs = {name: {"last_ok": None, "last_error": ""} for name in ("clerk", "expiry", "listener", "reconciler", "notifier")}
        self._stop = threading.Event()

    def health(self) -> dict:
        return {
            "ok": True,
            "mode": self.mode,
            "releases": self.mode == "live",
            "transfers": False,
            "chain": self.chain_name,
            "chain_id": self.chain_id,
            "usdc": self.usdc_address,
            "merchant": self.merchant_address,
            "protocol_fee_bps": self.protocol_fee_bps,
            "fee_recipient": self.fee_recipient,
            "jobs": self.jobs,
        }

    def create_mandate(self, payload: dict, now: int | None = None) -> dict:
        reject_keys(payload)
        now = int(now if now is not None else time.time() * 1000)
        task_id = require_task_id(payload.get("taskId"))
        provider = payload.get("provider")
        if self.mode == "live" and isinstance(provider, str) and provider.lower().startswith(("mock", "sample", "test")):
            raise CrewError("Sample providers are not production.", 409)
        terms = quote_amount(str(payload.get("usd", "")).strip(), provider)
        # The payer does not choose the destination. Client wallet, chain, and fee fields are ignored.
        ignored = payer_supplied_recipient(payload)
        wallet = self.merchant_address
        amounts = settlement_amounts(
            terms["usd_cents"],
            terms["spread_bps"],
            self.protocol_fee_bps,
            self.fee_recipient is not None,
        )
        agent = str(payload.get("agent") or "").strip()
        reference = str(payload.get("reference") or "").strip()
        if not agent or not reference or len(agent) > 80 or len(reference) > 80:
            raise CrewError("Authorization missing. Name the agent and the particular purchase.")
        with self.store.lock:
            if self.store.open_mandate(task_id) is not None:
                raise CrewError("This taskId already has an open mandate. Wait for a receipt.", 409)
            mandate_id = str(uuid.uuid4())
            ref = mandate_id.split("-")[0].upper()
            try:
                self.store.db.execute(
                    """INSERT INTO mandates
                       (id, task_id, ref, provider, wallet, agent, reference, usd_cents, spread_bps, usdc_units, status, expires_at, created_at,
                        protocol_fee_bps, protocol_fee_usdc_units, fee_settlement_usdc_units, fee_recipient, merchant_chain, gross_usdc_units, spread_usdc_units)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_fiat', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        mandate_id, task_id, ref, provider, wallet, agent, reference,
                        terms["usd_cents"], terms["spread_bps"], amounts["merchant_usdc_units"],
                        now + QUOTE_TTL_MS, now, self.protocol_fee_bps,
                        amounts["protocol_fee_usdc_units"], amounts["fee_settlement_usdc_units"],
                        self.fee_recipient, self.chain_name, amounts["gross_usdc_units"],
                        amounts["spread_usdc_units"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise CrewError("This taskId already has an open mandate. Wait for a receipt.", 409) from exc
            note = "quote locked; settlement is the merchant wallet"
            if ignored:
                note += "; payer recipient ignored"
            self.store.add_event(task_id, "awaiting_fiat", now, note)
            self.store.db.commit()
        self.jobs["clerk"]["last_ok"] = now
        self.jobs["clerk"]["last_error"] = ""
        return {
            "taskId": task_id,
            "ref": ref,
            "status": "awaiting_fiat",
            "usd_cents": terms["usd_cents"],
            "spread_bps": terms["spread_bps"],
            "usdc_units": amounts["merchant_usdc_units"],
            "unit": "usdc-base-6",
            **amounts,
            "protocol_fee_bps": self.protocol_fee_bps,
            "wallet": wallet,
            "merchant_address": wallet,
            "fee_recipient": self.fee_recipient,
            "chain": self.chain_name,
            "chain_id": self.chain_id,
            "usdc_contract": self.usdc_address,
            "payer_recipient_ignored": ignored,
            "settlement": "merchant",
            "transfers": False,
            "agent": agent,
            "reference": reference,
            "mode": self.mode,
        }

    def check_request(self, payload: dict, now: int | None = None) -> dict:
        """Authenticity. The agent's request has to match the purchase the user named."""
        reject_keys(payload)
        now = int(now if now is not None else time.time() * 1000)
        task_id = require_task_id(payload.get("taskId"))
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT * FROM mandates WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                raise CrewError("No mandate for this taskId.", 404)
            mismatches = []
            if str(payload.get("agent") or "") != row["agent"]:
                mismatches.append("agent")
            if str(payload.get("reference") or "") != row["reference"]:
                mismatches.append("reference")
            wallet = str(payload.get("wallet") or row["wallet"]).strip()
            if wallet.lower() != row["wallet"].lower():
                mismatches.append("payee")
            if payload.get("usd_cents") is not None and int(payload["usd_cents"]) != row["usd_cents"]:
                mismatches.append("usd_cents")
            if payload.get("usdc_units") is not None and int(payload["usdc_units"]) != row["usdc_units"]:
                mismatches.append("usdc_units")
            if mismatches:
                note = "authenticity failed: " + ",".join(mismatches)
                self.store.add_event(task_id, row["status"], now, note)
                self.store.db.commit()
                return {"authentic": False, "taskId": task_id, "mismatches": mismatches}
            self.store.add_event(task_id, row["status"], now, "request matches the mandate")
            self.store.db.commit()
        return {"authentic": True, "taskId": task_id}

    def account(self, task_id: str) -> dict:
        """Accountability. Who allowed this, what was asked, and whether the log still matches."""
        task_id = require_task_id(task_id)
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT * FROM mandates WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                raise CrewError("No mandate for this taskId.", 404)
            events = self.store.db.execute(
                "SELECT status, at, note, entry_hash FROM events WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
            intact = self.store.trail_intact(task_id)
        last = events[-1]["note"] if events else ""
        if last == "request matches the mandate":
            authentic = True
        elif last.startswith("authenticity failed"):
            authentic = False
        else:
            authentic = None
        return {
            "authorization": {
                "taskId": row["task_id"],
                "agent": row["agent"],
                "reference": row["reference"],
                "wallet": row["wallet"],
                "usd_cents": row["usd_cents"],
                "usdc_units": row["usdc_units"],
            },
            "authenticity": authentic,
            "accountability": {
                "intact": intact,
                "status": row["status"],
                "events": [{"status": item["status"], "at": item["at"], "note": item["note"]} for item in events],
            },
        }

    def expire_due(self, now: int | None = None) -> int:
        now = int(now if now is not None else time.time() * 1000)
        changed = 0
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT task_id, status FROM mandates WHERE status IN ('awaiting_fiat', 'proof_failed') AND expires_at <= ?",
                (now,),
            ).fetchall()
            for row in rows:
                try:
                    transition(row["status"], "expired")
                except CrewError:
                    continue
                self.store.db.execute("UPDATE mandates SET status = 'expired' WHERE task_id = ? AND status = ?", (row["task_id"], row["status"]))
                self.store.add_event(row["task_id"], "expired", now, "lock ended")
                changed += 1
            self.store.db.commit()
        self.jobs["expiry"]["last_ok"] = now
        return changed

    def observe_transfer(self, wallet: str, paid_units: int, tx: str, now: int | None = None) -> dict:
        """Reconcile one observed USDC transfer. Does not trust a caller's unit label.

        paid_units is USDC base units (6 decimals). A cent-sized integer will not match.
        """
        now = int(now if now is not None else time.time() * 1000)
        if not isinstance(tx, str) or not tx.startswith("0x"):
            raise CrewError("A transfer needs a transaction hash.")
        if not isinstance(paid_units, int) or isinstance(paid_units, bool) or paid_units < 0:
            raise CrewError("paid usdc_units must be a non-negative integer.")
        wallet = wallet.lower()
        with self.store.lock:
            if self.store.db.execute("SELECT 1 FROM seen_tx WHERE tx = ?", (tx,)).fetchone():
                return {"matched": False, "reason": "already seen"}
            # One merchant wallet receives every order, so match the exact amount first.
            row = self.store.db.execute(
                """SELECT * FROM mandates
                   WHERE lower(wallet) = ? AND status = 'awaiting_fiat' AND usdc_units = ?
                   ORDER BY created_at ASC LIMIT 1""",
                (wallet, paid_units),
            ).fetchone()
            if row is None:
                row = self.store.db.execute(
                    """SELECT * FROM mandates
                       WHERE lower(wallet) = ? AND status = 'awaiting_fiat'
                       ORDER BY created_at ASC LIMIT 1""",
                    (wallet,),
                ).fetchone()
            self.store.db.execute(
                "INSERT INTO seen_tx(tx, task_id, usdc_units, at) VALUES(?, ?, ?, ?)",
                (tx, row["task_id"] if row else None, paid_units, now),
            )
            if row is None:
                self.store.db.commit()
                self.jobs["reconciler"]["last_ok"] = now
                return {"matched": False, "reason": "no open mandate"}
            kind = classify_payment(row["usdc_units"], paid_units)
            if kind != "exact":
                self.store.add_event(row["task_id"], row["status"], now, f"{kind} payment {paid_units} usdc-base-6")
                self.store.db.commit()
                self.jobs["reconciler"]["last_ok"] = now
                return {"matched": True, "taskId": row["task_id"], "result": kind, "released": False}
            if self.mode != "live":
                self.store.add_event(row["task_id"], row["status"], now, "exact transfer seen. demo mode does not release")
                self.store.db.commit()
                self.jobs["reconciler"]["last_ok"] = now
                return {"matched": True, "taskId": row["task_id"], "result": "exact", "released": False, "mode": "demo"}
            status = transition(row["status"], "proof_pending")
            status = transition(status, "filled")
            status = transition(status, "released")
            receipt = {
                "taskId": row["task_id"],
                "agent": row["agent"],
                "reference": row["reference"],
                "usdc_units": paid_units,
                "unit": "usdc-base-6",
                "usd_cents": row["usd_cents"],
                "tx": tx,
                "at": now,
            }
            self.store.db.execute(
                "UPDATE mandates SET status = ?, receipt_json = ? WHERE id = ?",
                (status, json.dumps(receipt, separators=(",", ":")), row["id"]),
            )
            release_note = tx
            if (row["fee_settlement_usdc_units"] or 0) > 0:
                release_note = tx + "; merchant net matched; fee transfer is not sent or verified here"
            self.store.add_event(row["task_id"], "released", now, release_note)
            self.store.db.commit()
        self.jobs["reconciler"]["last_ok"] = now
        self.jobs["reconciler"]["last_error"] = ""
        return {"matched": True, "taskId": row["task_id"], "result": "exact", "released": True}

    def poll_listener(self, fetch_logs) -> int:
        now = int(time.time() * 1000)
        try:
            if not self.rpc_url and fetch_logs is None:
                self.jobs["listener"]["last_error"] = "no rpc"
                return 0
            logs = fetch_logs() if fetch_logs else self._fetch_logs()
            seen = 0
            for item in logs:
                self.observe_transfer(item["wallet"], int(item["usdc_units"]), item["tx"], now)
                seen += 1
            self.jobs["listener"]["last_ok"] = now
            self.jobs["listener"]["last_error"] = ""
            return seen
        except Exception as exc:  # noqa: BLE001 — the listener must stay up
            self.jobs["listener"]["last_error"] = str(exc)[:200]
            return 0

    def _fetch_logs(self) -> list[dict]:
        head = int(self._rpc("eth_blockNumber", []), 16)
        with self.store.lock:
            cursor = int(self.store.meta_get("block_cursor", str(head)))
            wallets = [
                row["wallet"] for row in self.store.db.execute(
                    "SELECT wallet FROM mandates WHERE status = 'awaiting_fiat'"
                )
            ]
        start = max(cursor, head - 500)
        found = []
        for wallet in wallets:
            padded = "0x" + wallet[2:].lower().zfill(64)
            logs = self._rpc("eth_getLogs", [{
                "address": self.usdc_address,
                "fromBlock": hex(start),
                "toBlock": hex(head),
                "topics": [TRANSFER_TOPIC, None, padded],
            }])
            for log in logs or []:
                found.append({
                    "wallet": wallet,
                    "usdc_units": int(log["data"], 16),
                    "tx": log["transactionHash"],
                })
        with self.store.lock:
            self.store.meta_set("block_cursor", str(head))
            self.store.db.commit()
        return found

    def _rpc(self, method: str, params: list):
        req = urllib.request.Request(
            self.rpc_url,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            payload = json.loads(res.read().decode())
        if payload.get("error"):
            raise CrewError(str(payload["error"]))
        return payload.get("result")

    def deliver_outbox(self, post=None) -> int:
        now = int(time.time() * 1000)
        sent = 0
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT * FROM outbox WHERE delivered_at IS NULL AND attempts < 8 AND next_at <= ?",
                (now,),
            ).fetchall()
        for row in rows:
            body = row["body"].encode()
            try:
                if not self.webhook_url:
                    raise CrewError("no webhook")
                signature = sign_body(self.webhook_secret, body) if self.webhook_secret else ""
                if post:
                    post(body, signature)
                else:
                    req = urllib.request.Request(
                        self.webhook_url,
                        data=body,
                        headers={"content-type": "application/json", "x-relay-signature": signature},
                    )
                    urllib.request.urlopen(req, timeout=10).read()
                with self.store.lock:
                    self.store.db.execute("UPDATE outbox SET delivered_at = ?, last_error = '' WHERE id = ?", (now, row["id"]))
                    self.store.db.commit()
                sent += 1
            except Exception as exc:  # noqa: BLE001
                delay = min(15 * 60 * 1000, 1000 * (2 ** row["attempts"]))
                with self.store.lock:
                    self.store.db.execute(
                        "UPDATE outbox SET attempts = attempts + 1, next_at = ?, last_error = ? WHERE id = ?",
                        (now + delay, str(exc)[:200], row["id"]),
                    )
                    self.store.db.commit()
                self.jobs["notifier"]["last_error"] = str(exc)[:200]
        self.jobs["notifier"]["last_ok"] = now
        return sent

    def list_mandates(self) -> list[dict]:
        with self.store.lock:
            rows = self.store.db.execute("SELECT * FROM mandates ORDER BY created_at DESC LIMIT 50").fetchall()
        return [canonical_event(row, row["status"], row["created_at"], "") for row in rows]


def make_handler(crew: Crew, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _authorized(self) -> bool:
            if not token:
                return self.client_address[0] in {"127.0.0.1", "::1"}
            header = self.headers.get("authorization", "")
            return hmac.compare_digest(header, f"Bearer {token}")

        def _send(self, code: int, payload: dict):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("content-length", "0"))
            if length > 16_384:
                raise CrewError("Body is too large.", 413)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError as exc:
                raise CrewError("Body must be JSON.") from exc
            if not isinstance(data, dict):
                raise CrewError("Body must be a JSON object.")
            reject_keys(data)
            return data

        def do_GET(self):
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            if self.path in {"/", "/health"}:
                return self._send(200, crew.health())
            if self.path == "/mandates":
                return self._send(200, {"mandates": crew.list_mandates()})
            if self.path == "/rules":
                return self._send(200, {"rules": [
                    "Authorization: name the agent and the particular purchase. One open mandate per taskId.",
                    "Authenticity: a request must match that agent, purchase, payee, and both units.",
                    "The payee is the configured merchant wallet. A payer-supplied recipient is ignored.",
                    "Accountability: events are append-only and hashed to the previous line.",
                    "Convert USD cents to USDC base units before any comparison.",
                    "The protocol fee is floored to USDC base units. It is deducted only when a fee address is set.",
                    "Private keys are refused. This process does not sign or transfer.",
                    "Demo mode never releases. Live mode records a release and still does not transfer.",
                ]})
            if self.path.startswith("/account?"):
                task_id = parse_qs(urlparse(self.path).query).get("taskId", [""])[0]
                try:
                    return self._send(200, crew.account(task_id))
                except CrewError as exc:
                    return self._send(exc.status, {"error": str(exc)})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            try:
                if self.path == "/mandates":
                    return self._send(201, crew.create_mandate(self._read_json()))
                if self.path == "/check":
                    return self._send(200, crew.check_request(self._read_json()))
                self._send(404, {"error": "not found"})
            except CrewError as exc:
                self._send(exc.status, {"error": str(exc)})

    return Handler


def serve(crew: Crew, host: str, port: int, token: str) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(crew, token))
    stop = crew._stop

    def loops():
        while not stop.is_set():
            crew.expire_due()
            crew.poll_listener(None)
            crew.deliver_outbox()
            stop.wait(float(os.environ.get("POLL_SECONDS", "15")))

    threading.Thread(target=loops, name="night-shift", daemon=True).start()
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()


def main() -> None:
    mode = os.environ.get("CREW_MODE", "demo")
    token = os.environ.get("CREW_TOKEN", "")
    host = os.environ.get("CREW_HOST", "0.0.0.0" if token else "127.0.0.1")
    port = int(os.environ.get("PORT", "8787"))
    path = os.environ.get("DATABASE_PATH", os.path.join(os.path.dirname(__file__), "relay.db"))
    # No default mainnet RPC. The listener reads only when a URL is set, and it never sends.
    rpc = os.environ.get("RPC_URL", "").strip() or os.environ.get("BASE_RPC_URL", "").strip()
    fee = os.environ.get("FEE_RECIPIENT_ADDRESS", "").strip() or None
    fee_bps_raw = os.environ.get("PROTOCOL_FEE_BPS")
    fee_bps = None if fee_bps_raw is None or fee_bps_raw.strip() == "" else fee_bps_raw.strip()
    merchant = os.environ.get("MERCHANT_USDC_ADDRESS", "").strip() or None
    crew = Crew(
        Store(path),
        mode=mode,
        rpc_url=rpc,
        webhook_url=os.environ.get("WEBHOOK_URL", ""),
        webhook_secret=os.environ.get("WEBHOOK_SECRET", ""),
        merchant_address=merchant,
        chain=os.environ.get("MERCHANT_CHAIN", "base"),
        protocol_fee_bps=fee_bps,
        fee_recipient=fee,
    )
    print(
        f"night shift listening on {host}:{port} mode={mode} chain={crew.chain_name} merchant={crew.merchant_address} transfers=false",
        flush=True,
    )
    serve(crew, host, port, token)


if __name__ == "__main__":
    main()
