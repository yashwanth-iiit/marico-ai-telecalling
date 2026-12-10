import re
import unicodedata

from .data import LANGUAGES

AFFIRM = {
    "en": {"yes", "yes please", "confirm", "yes confirm", "yes place it", "place the order",
           "yes place the order", "i confirm", "confirmed", "go ahead", "yes go ahead",
           "yes that's correct", "yes that is correct", "yes i confirm", "yes i confirm the order"},
    "hi": {"haan", "ha", "ji haan", "jiha", "haan confirm", "haan confirm kar dijiye", "haan kar dijiye",
           "हाँ", "जी हाँ", "हां", "कन्फर्म", "हाँ कन्फर्म", "हाँ कन्फर्म कर दीजिए",
           "हाँ ऑर्डर लगा दीजिए", "पुष्टि करें", "हाँ पुष्टि करें", "जी हाँ कन्फर्म कर दीजिए"},
    "kn": {"ಹೌದು", "ದೃಢಪಡಿಸಿ", "ಹೌದು ದೃಢಪಡಿಸಿ", "ಹೌದು ಆರ್ಡರ್ ಮಾಡಿ", "ಹೌದು ಆರ್ಡರ್ ಹಾಕಿ",
           "ಹೌದು ಆರ್ಡರ್ ದಾಖಲಿಸಿ", "ಹೌದು ಕನ್ಫರ್ಮ್ ಮಾಡಿ", "ಹೌದು ಕನ್‌ಫರ್ಮ್ ಮಾಡಿ"},
    "ta": {"ஆம்", "உறுதி செய்கிறேன்"},
    "te": {"అవును", "నిర్ధారించండి"}, "ml": {"അതെ", "സ്ഥിരീകരിക്കുന്നു"},
    "gu": {"હા", "પુષ્ટિ કરો"}, "mr": {"हो", "पुष्टी करा"}, "bn": {"হ্যাঁ", "নিশ্চিত করুন"},
    "or": {"ହଁ", "ନିଶ୍ଚିତ କରନ୍ତୁ"}, "as": {"হয়", "নিশ্চিত কৰক"},
}

WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
    "twenty": 20, "ek": 1, "do": 2, "teen": 3, "chaar": 4, "paanch": 5, "chhe": 6,
    "saat": 7, "aath": 8, "nau": 9, "das": 10, "bara": 12, "pandrah": 15,
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पाँच": 5, "छह": 6, "सात": 7,
    "आठ": 8, "नौ": 9, "दस": 10, "बारह": 12, "पंद्रह": 15, "बीस": 20,
    "dedh": 1.5, "डेढ़": 1.5, "dhai": 2.5, "ढाई": 2.5,
}
NUMBER = r"(?:\d+(?:\.\d+)?|" + "|".join(WORDS) + r")"


def normalize(text):
    text = unicodedata.normalize("NFKC", text).lower().strip()
    text = text.replace("’", "'")
    text = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text)
    return " ".join(text.split())


def clean(text):
    return normalize(text).strip(" .!,?।…")


def affirmative(text, language):
    # A transcriber may punctuate a standalone approval. Preserve all words so
    # a condition, correction or negation still fails the allowlist.
    value = approval_phrase(text)
    if language == "kn":
        value = kannada_order_terms(value)
    return value in AFFIRM.get(language, set()) | AFFIRM["en"]


def approval_phrase(text):
    return " ".join(re.sub(r"[,،]", " ", clean(text)).split())


def kannada_order_terms(value):
    return re.sub(r"\b(order|confirm)\b", lambda match: {"order": "ಆರ್ಡರ್", "confirm": "ಕನ್ಫರ್ಮ್"}[match[0]], value)


def act(kind, product=None, quantity=None, unit=None, detail=None):
    return dict(kind=kind, product=product, quantity=quantity, unit=unit, detail=detail)


def num(text):
    return WORDS[text] if text in WORDS else float(text)


def exact_intent(text, state, language):
    value = clean(text)
    if value in {"do not call again", "don't call again", "don't call me again", "stop calling",
                 "never call me again", "फिर फोन मत करना", "दोबारा फोन मत करना"}:
        return act("opt_out")
    if affirmative(value, language) and state in ("REVIEW", "VERIFYING", "CALLBACK_REVIEW"):
        return act("verify" if state == "VERIFYING" else "confirm")
    if state == "VERIFYING" and language == "kn" and approval_phrase(value) in {
        "ಹೌದು ನಮ್ಮ ಅಂಗಡಿ", "ಹೌದು ನಮ್ಮ ಅಂಗಡಿಯ", "ಹೌದು ನಮ್ಮ ಅಂಗಡಿಯೇ",
        "ಹೌದು ಮಾತಾಡಿ", "ಹೌದು ಮಾತನಾಡಿ", "ಮಾತಾಡಿ", "ಮಾತನಾಡಿ",
    }:
        return act("verify")
    if value in {"ಕನ್ನಡ", "ಕನ್ನಡದಲ್ಲಿ ಮಾತಾಡಿ", "ಕನ್ನಡದಲ್ಲಿ ಮಾತನಾಡಿ", "ದಯವಿಟ್ಟು ಕನ್ನಡದಲ್ಲಿ ಮಾತನಾಡಿ"}:
        return act("language", detail="kn")
    if state in ("DISCOVERY", "CART", "REVIEW") and kannada_order_terms(value) in {
        "ಆರ್ಡರ್ ಓದಿ ಹೇಳಿ", "ಪೂರ್ತಿ ಆರ್ಡರ್ ಓದಿ ಹೇಳಿ", "ಆರ್ಡರ್ ಓದಿ", "ಆರ್ಡರ್ ಓದಿ ತಿಳಿಸಿ",
    }:
        return act("review")
    for name, code in LANGUAGES.items():
        if value in {name.lower(), f"switch to {name.lower()}", f"speak in {name.lower()}",
                     f"can we speak in {name.lower()}"}:
            return act("language", detail=code)
    return None


def local_intents(text, state, language, pending):
    value = clean(text)
    simple = exact_intent(text, state, language)
    if simple:
        return [simple]
    if re.search(r"wrong (?:number|shop|retailer)|not (?:the|that|my) (?:store|shop|retailer)|not modern kirana", value):
        return [act("wrong_party")]
    if state == "VERIFYING" and re.search(r"^yes\b|^speaking$|^this is\b|^haan\b|^हाँ", value):
        if not re.search(r"busy|later|callback|call.*back", value):
            return [act("verify")]
    if re.search(r"call\s*(?:me\s*)?back|after\s+(?:\d|five)|callback|\bbusy\b|बाद में", value):
        return [act("callback", detail=value)]
    if re.search(r"complaint|last order.*(?:wrong|missing|incorrect)|wrong quantity|short delivery", value):
        return [act("complaint", detail=text)]
    if re.search(r"(?:speak|talk).*\b(?:human|representative|salesperson|agent)\b", value):
        return [act("human", detail=text)]
    if re.search(r"competitor|promotion at", value):
        return [act("insight", detail=text)]
    if re.search(r"discount|cheaper price", value):
        return [act("discount")]
    if value in {"no", "no thanks", "not interested", "nothing today", "no order", "nahi", "नहीं"}:
        return [act("decline")]
    if re.search(r"^review$|read.*back|read.*order|show.*order|that.s all|^checkout$|summari[sz]e", value):
        return [act("review")]
    if re.search(r"^remove\b|^drop\b", value):
        return [act("remove", value.split(maxsplit=1)[1])]
    if re.search(r"\bprice\b|\bmrp\b|how much (?:does|is)", value):
        return [act("price", value, detail="mrp" if "mrp" in value else None)]
    if re.search(r"\b(?:larger|bigger) (?:pack|size|bottle)", value):
        return [act("recommend", value, detail="larger_pack")]
    if re.search(r"available|in stock|have any", value):
        return [act("stock", value)]
    if re.search(r"recommend|suggest|what should i order|same as last", value):
        return [act("recommend", value)]
    if re.search(r"\ba few\b|\bsome more\b|\bseveral\b", value):
        return [act("clarify", value, detail="quantity")]
    if re.search(r"stock.*(?:low|kam)|low.*stock|running low|running out|स्टॉक कम", value):
        return [act("need", value)]
    # Match a selling quantity before considering the pack-size numbers in the product phrase.
    corrections = re.match(rf"(?:yes[, ]+(?:but )?)?(?:make it|change it to|set it to) ({NUMBER})(?:\b|$)", value)
    if corrections:
        return [act("set", quantity=num(corrections[1]), unit="units")]
    more = re.match(rf"(?:add )?({NUMBER}) more(?:\s+(?:of\s+)?(.*))?$", value)
    if more:
        return [act("add", more[2], num(more[1]), "units")]
    parts = re.split(r"\s+(?:and|aur|और)\s+|;\s*", value)
    edits = []
    for part in parts:
        lead = re.match(
            rf"(?:please\s+)?(?:(?:send|give me|add|order|i want|i.ll take)\s+)?"
            rf"({NUMBER})(?:\s+(boxes?|cases?|lit(?:re|er)s?|ml|pieces?|packs?|bottles?|sachets?|units?|पीस))?"
            r"(?:\s+(?:(?:of|in)\s+)?(.*))?$", part)
        tail = re.search(rf"\s+({NUMBER})\s+(pieces?|packs?|bottles?|units?|boxes?|cases?|पीस)(?:\s|$)", part)
        volume = re.search(rf"\s+({NUMBER})\s+(lit(?:re|er)s?|ml)(?:\s+in\s+(.+))?$", part)
        if lead and not (lead[2] in ("ml", "litre", "liter") and not lead[3] and pending):
            quantity, spoken_unit, product = lead.groups()
        elif tail:
            quantity, spoken_unit = tail.groups()
            product = part[:tail.start()]
        elif volume and (volume[2].endswith("s") or volume[3]):
            quantity, spoken_unit, pack_choice = volume.groups()
            product = " ".join(filter(None, (part[:volume.start()], pack_choice)))
        else:
            continue
        if product and re.match(r"^\d", product) and pending and spoken_unit is None:
            continue
        unit = "boxes" if spoken_unit in ("box", "boxes", "case", "cases") else (
            "ml" if spoken_unit == "ml" else "litres" if spoken_unit and spoken_unit.startswith("lit") else "units")
        edits.append(act("set", product or None, num(quantity), unit))
    if edits and len(edits) == len(parts):
        return edits
    if pending:
        return [act("clarify", value)]
    return [act("unknown", value)]
