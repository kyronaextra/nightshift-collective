"""Checks for the five ways an x402 mandate setup breaks."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import relay_crew as crew  # noqa: E402


def fresh(mode="demo", **kwargs):
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    return crew.Crew(crew.Store(path), mode=mode, **kwargs)


def mandate(task="task-1", usd="100.00", wallet="0x2222222222222222222222222222222222222222"):
    return {
        "taskId": task, "usd": usd, "provider": "wise", "wallet": wallet,
        "agent": "agent-relay", "reference": "order-100",
    }


class UnitDrift(unittest.TestCase):
    def test_one_dollar_is_a_million_base_units(self):
        self.assertEqual(crew.cents_to_usdc_units(100, 0), 1_000_000)

    def test_cent_limit_is_not_a_base_unit_payment(self):
        quoted = crew.quote_amount("100.00", "wise")
        # $100 at 55 bps. The bug compares 10000 cents to 10000 base units.
        self.assertNotEqual(quoted["usd_cents"], quoted["usdc_units"])
        self.assertEqual(quoted["usdc_units"], 10000 * (10_000 - 55))
        self.assertEqual(crew.classify_payment(quoted["usdc_units"], quoted["usd_cents"]), "partial")
        self.assertEqual(crew.classify_payment(quoted["usdc_units"], quoted["usdc_units"]), "exact")


class TaskId(unittest.TestCase):
    def test_missing_task_id_is_refused(self):
        bot = fresh()
        with self.assertRaises(crew.CrewError) as caught:
            bot.create_mandate({"usd": "10.00", "provider": "wise", "wallet": mandate()["wallet"]})
        self.assertIn("taskId", str(caught.exception))

    def test_webhook_body_carries_task_id_and_both_units(self):
        bot = fresh()
        bot.create_mandate(mandate())
        row = bot.store.db.execute("SELECT body FROM outbox").fetchone()
        body = row["body"]
        self.assertIn('"taskId":"task-1"', body)
        self.assertIn('"usd_cents":', body)
        self.assertIn('"usdc_units":', body)
        self.assertNotIn('"amount":', body)


class Keys(unittest.TestCase):
    def test_private_key_field_is_refused(self):
        bot = fresh()
        payload = mandate()
        payload["private_key"] = "0x" + "ab" * 32
        with self.assertRaises(crew.CrewError) as caught:
            bot.create_mandate(payload)
        self.assertIn("key", str(caught.exception).lower())

    def test_raw_32_byte_hex_is_refused(self):
        bot = fresh()
        payload = mandate()
        payload["note"] = "0x" + "cd" * 32
        with self.assertRaises(crew.CrewError):
            bot.create_mandate(payload)


class Overlap(unittest.TestCase):
    def test_second_open_mandate_is_refused(self):
        bot = fresh()
        bot.create_mandate(mandate())
        with self.assertRaises(crew.CrewError) as caught:
            bot.create_mandate(mandate())
        self.assertEqual(caught.exception.status, 409)

    def test_new_mandate_is_allowed_after_expiry(self):
        bot = fresh()
        created = bot.create_mandate(mandate(), now=1_000)
        self.assertEqual(created["status"], "awaiting_fiat")
        self.assertEqual(bot.expire_due(now=1_000 + crew.QUOTE_TTL_MS), 1)
        again = bot.create_mandate(mandate(), now=1_000 + crew.QUOTE_TTL_MS + 1)
        self.assertEqual(again["status"], "awaiting_fiat")


class SamplesAreNotProduction(unittest.TestCase):
    def test_demo_sees_an_exact_transfer_and_does_not_release(self):
        bot = fresh("demo")
        made = bot.create_mandate(mandate(), now=5_000)
        result = bot.observe_transfer(made["wallet"], made["usdc_units"], "0xabc", now=6_000)
        self.assertFalse(result["released"])
        status = bot.store.db.execute("SELECT status FROM mandates").fetchone()["status"]
        self.assertEqual(status, "awaiting_fiat")

    def test_live_releases_once_on_exact_base_units(self):
        bot = fresh("live")
        made = bot.create_mandate(mandate(), now=5_000)
        result = bot.observe_transfer(made["wallet"], made["usdc_units"], "0xabc", now=6_000)
        self.assertTrue(result["released"])
        again = bot.observe_transfer(made["wallet"], made["usdc_units"], "0xabc", now=7_000)
        self.assertEqual(again["reason"], "already seen")
        status = bot.store.db.execute("SELECT status, receipt_json FROM mandates").fetchone()
        self.assertEqual(status["status"], "released")
        self.assertIn("task-1", status["receipt_json"])

    def test_live_rejects_the_sample_merchant_wallet(self):
        with self.assertRaises(crew.CrewError):
            fresh("live", merchant_address=crew.SAMPLE_WALLET)

    def test_overpay_does_not_release_in_live(self):
        bot = fresh("live")
        made = bot.create_mandate(mandate(), now=5_000)
        result = bot.observe_transfer(made["wallet"], made["usdc_units"] + 1, "0xdef", now=6_000)
        self.assertEqual(result["result"], "over")
        self.assertFalse(result["released"])


class Notifier(unittest.TestCase):
    def test_signature_and_single_delivery(self):
        bot = fresh()
        bot.webhook_url = "https://merchant.example/hook"
        bot.webhook_secret = "secret"
        bot.create_mandate(mandate())
        seen = []

        def post(body, signature):
            seen.append((body, signature))
            self.assertEqual(signature, crew.sign_body("secret", body))

        self.assertEqual(bot.deliver_outbox(post), 1)
        self.assertEqual(bot.deliver_outbox(post), 0)
        self.assertEqual(len(seen), 1)


class Authority(unittest.TestCase):
    def test_a_mandate_must_name_the_agent_and_the_purchase(self):
        bot = fresh()
        payload = mandate()
        del payload["agent"]
        del payload["reference"]
        with self.assertRaises(crew.CrewError) as caught:
            bot.create_mandate(payload)
        self.assertIn("Authorization", str(caught.exception))

    def test_a_different_purchase_is_not_authentic_and_does_not_release(self):
        bot = fresh("live")
        made = bot.create_mandate(mandate(), now=5_000)
        result = bot.check_request({
            "taskId": "task-1", "agent": "agent-relay", "reference": "some-other-order",
            "wallet": made["wallet"], "usd_cents": made["usd_cents"], "usdc_units": made["usdc_units"],
        }, now=6_000)
        self.assertFalse(result["authentic"])
        self.assertIn("reference", result["mismatches"])
        status = bot.store.db.execute("SELECT status FROM mandates").fetchone()["status"]
        self.assertEqual(status, "awaiting_fiat")

    def test_a_matching_request_is_authentic_and_the_log_survives(self):
        bot = fresh()
        made = bot.create_mandate(mandate(), now=5_000)
        result = bot.check_request({
            "taskId": "task-1", "agent": made["agent"], "reference": made["reference"],
            "wallet": made["wallet"], "usd_cents": made["usd_cents"], "usdc_units": made["usdc_units"],
        }, now=6_000)
        self.assertTrue(result["authentic"])
        record = bot.account("task-1")
        self.assertEqual(record["authorization"]["reference"], "order-100")
        self.assertTrue(record["authenticity"])
        self.assertTrue(record["accountability"]["intact"])
        bot.store.db.execute("UPDATE events SET note = 'edited' WHERE task_id = 'task-1'")
        self.assertFalse(bot.store.trail_intact("task-1"))


class MerchantSettlement(unittest.TestCase):
    def test_owner_address_is_checksummed_and_is_only_the_default(self):
        self.assertEqual(
            crew.checksum_address("0xdb0857d91307703cca312fae7712e3c9dfe79e82"),
            "0xdb0857d91307703CCA312FaE7712e3C9dfe79E82",
        )
        self.assertEqual(
            crew.checksum_address("0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"),
            "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
        )
        with self.assertRaises(crew.CrewError):
            crew.checksum_address("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD")
        self.assertEqual(crew.fee_units(10001, 1), 1)
        self.assertEqual(10001, crew.fee_units(10001, 1) + (10001 - crew.fee_units(10001, 1)))
        base = crew.resolve_chain("base")
        self.assertEqual(base["chain_id"], 8453)
        self.assertEqual(base["usdc"], "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")
        self.assertFalse(base["testnet"])
        arbitrum = crew.resolve_chain("arbitrum")
        self.assertEqual(arbitrum["chain_id"], 42161)
        self.assertEqual(arbitrum["usdc"], "0xaf88d065e77c8cC2239327C5EDb3A432268e5831")
        with self.assertRaises(crew.CrewError):
            crew.resolve_chain("ethereum")

    def test_payer_supplied_recipient_is_ignored(self):
        payer = "0x2222222222222222222222222222222222222222"
        bot = fresh()
        payload = mandate(wallet=payer)
        payload["recipient"] = "0x3333333333333333333333333333333333333333"
        payload["chain"] = "arbitrum"
        payload["protocol_fee_bps"] = 0
        made = bot.create_mandate(payload)
        self.assertTrue(made["payer_recipient_ignored"])
        self.assertEqual(made["wallet"], "0xdb0857d91307703CCA312FaE7712e3C9dfe79E82")
        self.assertNotEqual(made["wallet"].lower(), payer)
        self.assertEqual(made["chain"], "base")
        self.assertEqual(made["usdc_contract"], crew.USDC_BASE)
        self.assertEqual(made["protocol_fee_bps"], 100)
        self.assertEqual(made["protocol_fee_usdc_units"], 994_500)
        self.assertEqual(made["fee_settlement_usdc_units"], 0)
        self.assertEqual(made["merchant_usdc_units"], 99_450_000)
        self.assertEqual(made["usdc_units"], 99_450_000)
        self.assertFalse(made["transfers"])
        stored = bot.store.db.execute("SELECT wallet, merchant_chain FROM mandates").fetchone()
        self.assertEqual(stored["wallet"], made["wallet"])
        self.assertNotEqual(stored["wallet"].lower(), payer)

    def test_env_merchant_overrides_the_default_and_the_payer(self):
        other = "0x9999999999999999999999999999999999999999"
        bot = fresh(merchant_address=other, chain="arbitrum", protocol_fee_bps=30, fee_recipient="0x4444444444444444444444444444444444444444")
        made = bot.create_mandate(mandate(usd="5.00", wallet="0x2222222222222222222222222222222222222222"))
        self.assertEqual(made["wallet"], crew.checksum_address(other))
        self.assertEqual(made["chain"], "arbitrum")
        self.assertEqual(made["usdc_contract"], "0xaf88d065e77c8cC2239327C5EDb3A432268e5831")
        self.assertEqual(made["spread_usdc_units"], 27_500)
        self.assertEqual(made["protocol_fee_usdc_units"], 14_917)
        self.assertEqual(made["merchant_usdc_units"], 4_957_583)
        self.assertEqual(made["merchant_usdc_units"] + made["fee_settlement_usdc_units"] + made["spread_usdc_units"], made["gross_usdc_units"])
        self.assertNotEqual(made["wallet"].lower(), "0x2222222222222222222222222222222222222222")

    def test_fee_is_deducted_only_for_a_distinct_fee_address(self):
        bot = fresh("live", fee_recipient="0x4444444444444444444444444444444444444444")
        made = bot.create_mandate(mandate(), now=5_000)
        self.assertEqual(made["protocol_fee_usdc_units"], 994_500)
        self.assertEqual(made["merchant_usdc_units"], 98_455_500)
        self.assertEqual(made["fee_settlement_usdc_units"], 994_500)
        gross_to_merchant = made["usdc_after_spread_units"]
        over = bot.observe_transfer(made["wallet"], gross_to_merchant, "0xover", now=6_000)
        self.assertEqual(over["result"], "over")
        self.assertFalse(over["released"])
        exact = bot.observe_transfer(made["wallet"], made["merchant_usdc_units"], "0xnet", now=7_000)
        self.assertTrue(exact["released"])

    def test_odd_cents_round_the_fee_down_in_base_units(self):
        amounts = crew.settlement_amounts(1001, 80, 100, True)
        self.assertEqual(amounts["protocol_fee_usdc_units"], 99_299)
        self.assertEqual(amounts["merchant_usdc_units"], 9_830_621)
        self.assertEqual(
            amounts["spread_usdc_units"] + amounts["fee_settlement_usdc_units"] + amounts["merchant_usdc_units"],
            amounts["gross_usdc_units"],
        )

    def test_exact_amount_wins_when_every_order_shares_the_merchant_wallet(self):
        bot = fresh()
        bot.create_mandate(mandate(task="older", usd="100.00"), now=1_000)
        smaller = bot.create_mandate(mandate(task="newer", usd="50.00"), now=2_000)
        result = bot.observe_transfer(smaller["wallet"], smaller["usdc_units"], "0xfifty", now=3_000)
        self.assertEqual(result["taskId"], "newer")
        self.assertEqual(result["result"], "exact")
        self.assertFalse(result["released"])


if __name__ == "__main__":
    unittest.main()
