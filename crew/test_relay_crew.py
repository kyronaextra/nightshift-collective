"""Checks for the five ways an x402 mandate setup breaks."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import relay_crew as crew  # noqa: E402


def fresh(mode="demo"):
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    return crew.Crew(crew.Store(path), mode=mode)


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

    def test_live_rejects_the_sample_wallet(self):
        bot = fresh("live")
        payload = mandate(wallet=crew.SAMPLE_WALLET)
        with self.assertRaises(crew.CrewError):
            bot.create_mandate(payload)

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


if __name__ == "__main__":
    unittest.main()
