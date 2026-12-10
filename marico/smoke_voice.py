"""Opt-in live check using two short synthetic requests in each language."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from .agent import Agent, ApiError
from .data import connection, initialize
from .provider import OpenRouter, ProviderError, settings

RECORDINGS = {
    "en": "Send six pieces of Parachute Coconut Oil, two hundred millilitres.",
    "hi": "पैराशूट नारियल तेल, दो सौ मिलीलीटर वाले छह पीस भेज दीजिए।",
    "kn": "ಪ್ಯಾರಾಶೂಟ್ ತೆಂಗಿನ ಎಣ್ಣೆ, ಇನ್ನೂರು ಎಂಎಲ್‌ನ ಆರು ಬಾಟಲಿ ಕಳುಹಿಸಿ.",
    "ta": "பாராசூட் தேங்காய் எண்ணெய் இருநூறு மில்லிலிட்டர், ஆறு பாட்டில் அனுப்புங்கள்.",
    "gu": "પેરાશૂટ નાળિયેર તેલ બસો મિલીલીટરની છ બોટલ મોકલો.",
    "mr": "पॅराशूट खोबरेल तेलाच्या दोनशे मिलीच्या सहा बाटल्या पाठवा.",
    "te": "పారాచూట్ కొబ్బరి నూనె రెండు వందల మిల్లీలీటర్ల ఆరు సీసాలు పంపండి.",
    "ml": "പാരച്യൂട്ട് വെളിച്ചെണ്ണ ഇരുനൂറ് മില്ലിയുടെ ആറു കുപ്പി അയക്കണം.",
    "bn": "প্যারাশুট নারকেল তেলের দুশো মিলিলিটারের ছয়টা বোতল পাঠান।",
    "or": "ପାରାଶୁଟ୍ ନଡ଼ିଆ ତେଲ, ଦୁଇ ଶହ ମିଲିଲିଟରର ଛଅଟି ବୋତଲ ପଠାନ୍ତୁ।",
    "as": "পেৰাচুট নাৰিকল তেল, দুশ মিলিলিটাৰৰ ছটা বটল পঠিয়াই দিয়ক।",
}

AUDIO_FORMATS = {"audio/wav": "wav", "audio/mpeg": "mp3", "audio/ogg": "ogg"}
ORDER_RECORDINGS = (
    "जी हाँ।",
    "जी हाँ।",
    "Switch to English.",
    "Send six pieces of Parachute Coconut Oil two hundred millilitres, "
    "and two packs of Saffola Active one litre.",
    "Please read back the complete order.",
    "Yes, confirm.",
)
KANNADA_ORDER = (
    "ಹೌದು, ನಮ್ಮ ಅಂಗಡಿಯೇ.",
    "ಹೌದು, ಮಾತಾಡಿ.",
    RECORDINGS["kn"],
    "Saffola Active. ಒಂದು ಲೀಟರ್ ಪ್ಯಾಕ್. ಎರಡು ಬೇಕು.",
    "ಆರ್ಡರ್ ಓದಿ ಹೇಳಿ.",
    "ಹೌದು, ಆರ್ಡರ್ ಮಾಡಿ.",
)
KANNADA_REPEAT = "ಸಫೋಲಾ ಆಕ್ಟಿವ್ ಒಂದು ಲೀಟರ್, ಎರಡು ಪ್ಯಾಕ್ ಕಳಿಸಿ."


def order_smoke(provider, language):
    kannada = language == "kn"
    retailer, when = ("R015", "10:00") if kannada else ("R002", "17:10")
    phrases = list(KANNADA_ORDER if kannada else ORDER_RECORDINGS)
    with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=3) as workers:
        db = Path(folder) / "voice-check.sqlite3"
        initialize(db)
        app = Agent(db, provider)
        fixtures = {phrase: workers.submit(provider.speak, phrase) for phrase in dict.fromkeys(phrases)}
        call = app.start({
            "request_id": uuid4().hex, "retailer_id": retailer, "effective_at": f"2026-11-20T{when}:00+05:30",
            "channel": "voice",
        })
        initial_audio, mime = app.speech(call["id"], call["reply"]["id"])
        if call["language"] != ("kn" if kannada else "hi") or len(initial_audio) < 1000 or mime not in AUDIO_FORMATS:
            raise ValueError("Expected a local-language greeting with playable audio.")
        timings = []
        expected = [("P002", 6), ("P008", 2)]
        for index, phrase in enumerate(phrases):
            audio, mime = fixtures[phrase].result() if phrase in fixtures else provider.speak(phrase)
            review = call["review"]
            if phrase == phrases[-1]:
                reviewed = [(line["sku_id"], line["quantity"]) for line in (review or {}).get("items", [])]
                if reviewed != expected or review["total_paise"] != 81600:
                    raise ValueError(f"Read-back did not match the planned order: {reviewed}. Confirmation was withheld.")
            packet = {
                "turn_id": uuid4().hex, "expected_version": call["version"],
                "active_review_id": review["id"] if review else None,
                "format": AUDIO_FORMATS[mime], "audio": base64.b64encode(audio).decode(),
            }
            started = time.monotonic()
            call = app.turn(call["id"], packet)
            reply_audio, mime = app.speech(call["id"], call["reply"]["id"])
            elapsed = time.monotonic() - started
            timings.append(elapsed)
            if len(reply_audio) < 1000 or mime not in AUDIO_FORMATS:
                raise ValueError("The voice reply did not contain playable audio.")
            print(f"  {elapsed:.2f}s | {call['state']} | {call['language']} | {call['turns'][-1]['transcript']}",
                  flush=True)
            if call["review"]:
                call = app.playback(call["id"], {"reply_id": call["reply"]["id"], "review_id": call["review"]["id"]})
            if kannada and phrase == KANNADA_ORDER[3] and not any(
                line["sku_id"] == "P008" and line["quantity"] == 2 for line in call["cart"]
            ):
                print("  Repeating the Saffola line after checking the draft.", flush=True)
                phrases.insert(index + 1, KANNADA_REPEAT)
        if call["outcome"] != "confirmed_order" or call["language"] != ("kn" if kannada else "en"):
            raise ValueError("The spoken conversation did not finish with a confirmed order in the expected language.")
        order = app.order(call["order_id"])
        actual = [(line["sku_id"], line["quantity"]) for line in order["items"]]
        if order["order_total_paise"] != 81600 or actual != expected:
            raise ValueError(f"Unexpected order lines or amount: {actual}, {order['order_total_paise']} paise.")
        replay = app.turn(call["id"], packet)
        with connection(db) as conn:
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            movements = conn.execute("SELECT COUNT(*) FROM movements").fetchone()[0]
        if replay["order_id"] != call["order_id"] or (orders, movements) != (1, 2):
            raise ValueError("The retry changed the order or its stock allocations.")
        locale = "Kannada" if kannada else "Hindi-to-English"
        print(f"PASS: ₹816 order in {locale}, two stock allocations and one idempotent order. "
              f"{len(timings)} turns took {min(timings):.2f}–{max(timings):.2f}s to return reply audio.")


def check_sample(provider, language):
    phrase = RECORDINGS[language]
    started = time.monotonic()
    try:
        audio, mime = provider.speak(phrase)
        format_ = AUDIO_FORMATS[mime]
        spoken = time.monotonic()
        transcript = provider.transcribe(audio, format_, language=language)
        transcribed = time.monotonic()
        result, usage = provider.interpret(transcript, {
            "phase": "DISCOVERY", "language": language,
            "catalogue": [["P002", "Parachute Coconut Oil", "200 ml"],
                          ["P001", "Parachute Coconut Oil", "500 ml"]],
        })
        finished = time.monotonic()
    except ProviderError as error:
        return False, f"{language}: {error}"
    edits = [action for action in result["actions"] if action["kind"] in ("set", "add")]
    matched = len(edits) == 1 and edits[0]["quantity"] == 6 and edits[0]["unit"] == "units"
    if matched:
        product = (edits[0]["product"] or "").lower()
        matched = product == "p002" or "parachute" in product and "200" in product
    cost = f", interpretation ${usage['cost']}" if usage.get("cost") is not None else ""
    return matched, (
        f"{language} {'PASS' if matched else 'CHECK'}: {transcript}\n"
        f"  Speech {spoken-started:.2f}s, transcription {transcribed-spoken:.2f}s, "
        f"interpretation {finished-transcribed:.2f}s{cost}\n  {edits}"
    )


def main():
    parser = argparse.ArgumentParser(description="Run a paid voice smoke test")
    parser.add_argument("--language", choices=(*RECORDINGS, "both", "all"), default="both")
    parser.add_argument("--order", action="store_true", help="Run a complete synthetic recorded-audio order")
    args = parser.parse_args()
    provider = OpenRouter(settings())
    if not provider.key:
        parser.exit(2, "Add OPENROUTER_API_KEY to the local .env first. No requests were sent.\n")
    if args.order:
        if args.language not in ("kn", "en", "hi", "both"):
            parser.error("Full recorded orders are available for Kannada and Hindi-to-English.")
        try:
            order_smoke(provider, args.language)
        except (ProviderError, ApiError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
        return 0
    selected = list(RECORDINGS) if args.language == "all" else ["en", "hi"] if args.language == "both" else [args.language]
    passed = True
    with ThreadPoolExecutor(max_workers=3) as workers:
        for matched, report in workers.map(lambda language: check_sample(provider, language), selected):
            print(report, flush=True)
            passed &= matched
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
