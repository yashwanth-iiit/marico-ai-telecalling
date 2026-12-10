import base64
import io
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from marico.agent import Agent, ApiError
from marico.catalog import match_products, skus
from marico.data import LANGUAGES, connection, initialize
from marico.language import act
from marico.provider import OpenRouter, ProviderError


class FixtureSpeech(OpenRouter):
    def __init__(self, transcripts):
        super().__init__({"OPENROUTER_API_KEY": "fixture-only"})
        self.transcripts = iter(transcripts)

    def transcribe(self, audio, format_, *, language=None):
        return next(self.transcripts)

    def interpret(self, utterance, context):
        if utterance == "ready to order":
            return {"language": None, "actions": [act("review")]}, {"prompt_tokens": 100}
        if utterance == "six please":
            return {"language": "en", "actions": [act("set", "Parachute Coconut Oil 200 ml", 6, "units")]}, {}
        return {"language": None, "actions": [act("unknown")]}, {}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = Path(self.root.name) / "app.db"
        initialize(self.db)
        self.app = Agent(self.db, OpenRouter({}))

    def start(self, *, outlet="R002", language="en", channel="text", verified=True):
        retailer = next(item for item in self.app.retailers() if item["id"] == outlet)
        call = self.app.start({"retailer_id": outlet, "request_id": uuid4().hex,
                               "effective_at": retailer["suggested_at"], "language": language, "channel": channel})
        if verified:
            for _ in range(2):
                call = self.turn(call, "yes", sound=channel == "voice")
        return call

    def packet(self, call, utterance, *, sound=False):
        payload = {"turn_id": uuid4().hex, "expected_version": call["version"],
                   "active_review_id": (call["review"] or {}).get("id")}
        if sound:
            return payload | {"format": "wav", "audio": base64.b64encode(b"test-fixture" * 6).decode()}
        return payload | {"utterance": utterance}

    def turn(self, call, utterance, *, sound=False):
        return self.app.turn(call["id"], self.packet(call, utterance, sound=sound))

    def order_count(self):
        with connection(self.db) as conn:
            return conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

    def test_CS01_interested_and_idempotent_order(self):
        call = self.start()
        call = self.turn(call, "Parachute Coconut Oil 200 ml stock is low")
        self.assertIn("last bought 3", call["reply"]["text"])
        call = self.turn(call, "send 6 pieces of Parachute Coconut Oil 200 ml and 2 packs of Saffola Active 1 litre")
        call = self.turn(call, "review")
        self.assertEqual(call["review"]["total_paise"], 81600)
        payload = self.packet(call, "yes confirm")
        result = self.app.turn(call["id"], payload)
        self.assertEqual(self.app.turn(call["id"], payload)["order_id"], result["order_id"])
        order = self.app.order(result["order_id"])
        self.assertEqual(order["order_total_paise"], 81600)
        self.assertEqual(order["distributor_id"], "D001")
        self.assertEqual(self.order_count(), 1)
        with connection(self.db) as conn:
            stock = conn.execute("SELECT remaining FROM stock WHERE distributor='D001' AND sku='P002'").fetchone()[0]
        self.assertEqual(stock, 85)

    def test_CS02_busy_callback(self):
        call = self.turn(self.start(verified=False), "I'm busy, call me back after 5 PM")
        self.assertIn("exact time", call["reply"]["text"])
        call = self.turn(call, "tomorrow at 5:30 PM")
        self.assertEqual(call["state"], "CALLBACK_REVIEW")
        call = self.turn(call, "yes")
        self.assertEqual(call["outcome"], "callback_scheduled")
        self.assertEqual(self.app.followups()[0]["due"], "2026-11-21T17:30:00+05:30")
        self.assertEqual(self.order_count(), 0)

    def test_CS03_out_of_stock(self):
        call = self.turn(self.start(), "send 5 pieces of Livon Serum 100 ml")
        self.assertIn("out of stock", call["reply"]["text"])
        self.assertIn("50 ml", call["reply"]["text"])
        self.assertFalse(call["cart"])

    def test_CS04_changes_quantity(self):
        call = self.turn(self.start(), "send 10 pieces of P002")
        call = self.turn(call, "make it 15")
        call = self.turn(self.turn(call, "review"), "yes")
        self.assertEqual(self.app.order(call["order_id"])["items"][0]["quantity"], 15)

    def test_CS05_switch_language(self):
        call = self.start(language="hi")
        call = self.turn(call, "send 10 pieces of P002")
        call = self.turn(call, "switch to English")
        self.assertEqual(call["language"], "en")
        self.assertEqual(call["cart"][0]["quantity"], 10)
        self.assertIn("I have", call["reply"]["text"])

    def test_CS06_complaint(self):
        call = self.turn(self.start(), "The last order had the wrong quantity")
        self.assertEqual(call["outcome"], "complaint_logged")
        self.assertEqual(self.app.followups()[0]["kind"], "complaint")

    def test_CS07_boxes_clarified(self):
        call = self.turn(self.start(), "send 2 boxes of P002")
        self.assertIn("box size", call["reply"]["text"])
        self.assertFalse(call["cart"])
        call = self.turn(call, "12 pieces")
        self.assertEqual(call["cart"][0]["quantity"], 12)

    def test_CS08_no_unauthorized_discount(self):
        call = self.turn(self.start(), "Give me a 20 percent discount")
        self.assertIn("approved extra discount", call["reply"]["text"])
        call = self.turn(call, "what is the price of Parachute Coconut Oil 200 ml")
        self.assertIn("₹84", call["reply"]["text"])

    def test_CS09_decline(self):
        call = self.turn(self.start(), "not interested")
        self.assertEqual(call["outcome"], "declined")
        self.assertEqual(self.order_count(), 0)

    def test_CS10_human(self):
        call = self.turn(self.start(), "I'd like to speak to a representative")
        self.assertEqual(call["outcome"], "human_handoff")
        self.assertEqual(self.app.followups()[0]["kind"], "human")

    def test_CS11_ambiguous_quantity(self):
        call = self.turn(self.start(), "send a few more than last time")
        self.assertFalse(call["cart"])
        self.assertIn("How many", call["reply"]["text"])
        self.assertEqual(self.order_count(), 0)

    def test_CS12_ambiguous_pack(self):
        call = self.turn(self.start(), "send 4 pieces of Parachute small bottle")
        self.assertFalse(call["cart"])
        call = self.turn(call, "Coconut Oil 200 ml")
        self.assertEqual(call["cart"][0]["sku_id"], "P002")
        self.assertEqual(call["cart"][0]["quantity"], 4)

    def test_CS13_stock_constraint(self):
        call = self.turn(self.start(), "send 50 packs of P008")
        self.assertFalse(call["cart"])
        self.assertIn("6 units", call["reply"]["text"])
        call = self.turn(call, "5 packs")
        self.assertEqual(call["cart"][0]["quantity"], 5)

    def test_CS14_cross_sell(self):
        call = self.turn(self.start(), "send 6 pieces of P002")
        self.assertIn("Saffola", call["reply"]["text"])
        self.assertEqual(len(call["cart"]), 1)
        call = self.turn(call, "no thanks")
        self.assertEqual(call["state"], "REVIEW")
        self.assertEqual(len(call["cart"]), 1)

    def test_CS15_wrong_retailer(self):
        call = self.turn(self.start(verified=False), "wrong number")
        self.assertEqual(call["outcome"], "wrong_party")
        self.assertNotIn("last bought", call["reply"]["text"])

    def test_CS16_opt_out(self):
        call = self.turn(self.start(), "do not call again")
        self.assertEqual(call["outcome"], "opted_out")
        with self.assertRaisesRegex(ApiError, "Do not call"):
            self.start()

    def test_CS17_correct_readback(self):
        call = self.turn(self.start(), "send 6 pieces of P002")
        call = self.turn(call, "review")
        old_id = call["review"]["id"]
        call = self.turn(call, "yes, but make it 12")
        self.assertEqual(call["state"], "REVIEW")
        self.assertNotEqual(call["review"]["id"], old_id)
        self.assertEqual(self.order_count(), 0)
        call = self.turn(call, "yes")
        self.assertEqual(self.app.order(call["order_id"])["items"][0]["quantity"], 12)

    def test_CS18_unclear(self):
        call = self.turn(self.start(), "zz zzaa")
        self.assertIn("repeat", call["reply"]["text"])
        self.assertFalse(call["cart"])

    def test_CS19_insight(self):
        call = self.turn(self.start(), "I'm stocked up but a competitor has a promotion")
        self.assertEqual(call["outcome"], "no_order")
        self.assertEqual(self.app.followups()[0]["kind"], "insight")
        self.assertEqual(self.order_count(), 0)

    def test_distinct_pack_and_volume(self):
        call = self.turn(self.start(), "Saffola Gold 10 litres")
        self.assertFalse(call["cart"])
        self.assertIn("1 litre", call["reply"]["text"])
        self.assertIn("5 litre", call["reply"]["text"])
        call = self.turn(call, "5 litre")
        self.assertEqual(call["cart"][0]["sku_id"], "P007")
        self.assertEqual(call["cart"][0]["quantity"], 2)

    def test_upsell_and_price_are_grounded(self):
        call = self.turn(self.start(), "Do you have a bigger pack of Saffola Gold?")
        self.assertIn("5 litre", call["reply"]["text"])
        self.assertIn("₹820", call["reply"]["text"])
        self.assertFalse(call["cart"])
        call = self.turn(call, "yes")
        self.assertEqual(call["cart"][0]["sku_id"], "P007")
        self.assertEqual(call["review"]["total_paise"], 82000)

    def test_price_clarification_does_not_mutate_cart(self):
        call = self.turn(self.start(), "What is the price of Saffola Gold?")
        self.assertIn("Which pack", call["reply"]["text"])
        call = self.turn(call, "5 litre")
        self.assertIn("₹820", call["reply"]["text"])
        self.assertFalse(call["cart"])

    def test_review_playback_and_voice_confirmation(self):
        self.app = Agent(self.db, FixtureSpeech(["Jiha.", "जी हाँ।", "six please", "ready to order",
                                                 "Yes, confirm.", "Yes, confirm."]))
        call = self.start(channel="voice", language="hi")
        call = self.turn(call, "", sound=True)
        call = self.turn(call, "", sound=True)
        self.assertEqual(call["state"], "REVIEW")
        call = self.turn(call, "", sound=True)
        self.assertFalse(call["order_id"])
        self.assertFalse(call["review"]["presented"])
        call = self.app.playback(call["id"], {"reply_id": call["reply"]["id"], "review_id": call["review"]["id"]})
        call = self.turn(call, "", sound=True)
        self.assertEqual(call["outcome"], "confirmed_order")

    def test_eligibility_and_current_workbook(self):
        with connection(self.db) as conn:
            counts = [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                      for table in ("retailers", "products", "history", "stock", "scenarios")]
        self.assertEqual(counts, [100, 20, 1000, 200, 19])
        with self.assertRaisesRegex(ApiError, "Do not call"):
            self.start(outlet="R001")
        with self.assertRaisesRegex(ApiError, "Outside calling window"):
            self.app.start({"retailer_id": "R002", "effective_at": "2026-11-20T15:00+05:30",
                            "request_id": "blocked", "channel": "text"})
        initialize(self.db)

    def test_stale_confirm_and_competing_stock(self):
        a = self.turn(self.turn(self.start(), "send 6 packs of P008"), "review")
        b = self.turn(self.turn(self.start(outlet="R003"), "send 6 packs of P008"), "review")
        self.assertEqual(a["distributor_id"], b["distributor_id"])
        initial = [a, b]
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda call: self.turn(call, "yes"), initial))
        self.assertEqual(self.order_count(), 1)
        self.assertEqual(sum(call["order_id"] is not None for call in outcomes), 1)
        rejected = next(call for call in outcomes if not call["order_id"])
        self.assertIn("Stock or price changed", rejected["reply"]["text"])

    def test_hangup_and_outdated_review(self):
        call = self.turn(self.turn(self.start(), "send 5 pieces of P002"), "review")
        old_id = call["review"]["id"]
        call = self.turn(call, "make it 9")
        packet = self.packet(call, "yes") | {"active_review_id": old_id}
        call = self.app.turn(call["id"], packet)
        self.assertIsNone(call["order_id"])
        self.app.end(call["id"])
        self.assertEqual(self.order_count(), 0)

    def test_provider_failure_preserves_state(self):
        class Unavailable(FixtureSpeech):
            def transcribe(self, audio, format_, *, language=None):
                raise ProviderError("Network offline")

        self.app = Agent(self.db, Unavailable([]))
        call = self.start(channel="voice", verified=False)
        with self.assertRaises(ProviderError):
            self.turn(call, "", sound=True)
        self.assertEqual(self.app.get(call["id"])["version"], 0)
        self.assertFalse(self.app.get(call["id"])["cart"])

    def test_transcript_preserves_pack_size_and_limits_clarification(self):
        class MissingPack(FixtureSpeech):
            def interpret(self, utterance, context):
                if utterance.startswith("Parachute"):
                    action = act("set", "Parachute", 6, "units")
                else:
                    action = act("set", "1 litre", 2, "units")
                return {"language": "kn", "actions": [action]}, {}

        self.app = Agent(self.db, MissingPack([]))
        call = self.start(outlet="R015", language="kn")
        call = self.turn(call, "Parachute 200 ml 6 bottle")
        self.assertIn("200 ml", call["reply"]["text"])
        self.assertNotIn("500 ml", call["reply"]["text"])
        self.assertNotIn("1 litre", call["reply"]["text"])
        call = self.turn(call, "1 L 1 L 2 pack kooda kaluvisi")
        self.assertFalse(call["cart"])
        self.assertEqual(self.order_count(), 0)

    def test_sarvam_kannada_request_uses_local_key_and_catalogue_hints(self):
        provider = OpenRouter({"OPENROUTER_API_KEY": "router-fixture", "SARVAM_API_KEY": "sarvam-fixture"})
        with patch("marico.provider.urllib.request.urlopen",
                   return_value=io.BytesIO(b'{"transcript":"Saffola Active"}')) as request:
            self.assertEqual(provider.transcribe(b"synthetic wav", "wav", language="kn"), "Saffola Active")
        sent = request.call_args.args[0]
        self.assertEqual(sent.full_url, "https://api.sarvam.ai/speech-to-text")
        self.assertEqual(sent.get_header("Api-subscription-key"), "sarvam-fixture")
        self.assertIsNone(sent.get_header("Authorization"))
        self.assertIn(b"saaras:v4", sent.data)
        self.assertIn(b"kn-IN", sent.data)
        self.assertIn(b"codemix", sent.data)
        self.assertIn(b'Saffola Active', sent.data)

    def test_all_workbook_languages_use_sarvam_with_correct_locales(self):
        provider = OpenRouter({"OPENROUTER_API_KEY": "router-fixture", "SARVAM_API_KEY": "sarvam-fixture"})
        expected = {"hi": "hi-IN", "en": "en-IN", "ta": "ta-IN", "gu": "gu-IN", "mr": "mr-IN",
                    "te": "te-IN", "kn": "kn-IN", "ml": "ml-IN", "bn": "bn-IN", "or": "od-IN", "as": "as-IN"}
        self.assertEqual(set(expected), set(LANGUAGES.values()))
        for language, locale in expected.items():
            with self.subTest(language=language), patch(
                "marico.provider.urllib.request.urlopen", return_value=io.BytesIO(b'{"transcript":"test"}')
            ) as request:
                self.assertEqual(provider.transcribe(b"fixture", "wav", language=language), "test")
                sent = request.call_args.args[0]
                self.assertEqual(sent.full_url, "https://api.sarvam.ai/speech-to-text")
                self.assertIn(locale.encode(), sent.data)
                self.assertIn(b"codemix", sent.data)

    def test_mixed_script_catalogue_utterances_resolve_exact_pack(self):
        utterances = (
            "Parachute नारियल तेल, 200 ml वाले 6 piece भेज दीजिए।",
            "Parachute ತೆಂಗಿನ ಎಣ್ಣೆ 200 ml-ನ 6 ಬಾಟ್ಲಿ ಕಳುಹಿಸಿ.",
            "Parachute தேங்காய் எண்ணெய் 200 ml 6 bottle அனுப்புங்கள்.",
            "Parachute નાળિયેર તેલ 200 ml-ની 6 bottle મોકલો.",
            "Parachute घोबरेल तेलाच्या 200 ml-च्या 6 बाटल्या पाठवा.",
            "Parachute కొబ్బరి నూనె 200 ml-ల 6 సీసాలు పంపండి.",
            "Parachute വെളിച്ചെണ്ണ 200ml-യുടെ 6 കുപ്പി അയക്കണം.",
            "Parachute নারকেল তেলের 200 ml-এর 6-টা বোতল পাঠান।",
            "Parachute ନଡ଼ିଆ ତେଲ 200 ml-ର 6-ଟି ବୋତଲ ପଠାନ୍ତୁ।",
            "Parachute নারিকেল তেল 200 ml-ৰ 6টা bottle পঠিয়াই দিয়ক।",
        )
        with connection(self.db) as db:
            products = skus(db, "D001")
        for phrase in utterances:
            with self.subTest(phrase=phrase):
                self.assertEqual([p["id"] for p in match_products(products, phrase)], ["P002"])

    def test_sarvam_mixed_script_approval_requires_unqualified_yes(self):
        call = self.start(outlet="R015", language="kn")
        call = self.turn(call, "send 6 pieces of P002")
        call = self.turn(call, "Order ಓದಿ ಹೇಳಿ.")
        self.assertEqual(call["state"], "REVIEW")
        call = self.turn(call, "ಹೌದು, order ಮಾಡಿ, ಆದರೆ ಇನ್ನೆರಡು ಪ್ಯಾಕ್ ಬೇಕು.")
        self.assertIsNone(call["order_id"])
        call = self.turn(call, "ಹೌದು, order ಮಾಡಿ.")
        self.assertEqual(call["outcome"], "confirmed_order")


if __name__ == "__main__":
    unittest.main()
