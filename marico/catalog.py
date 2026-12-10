import re
from datetime import date
from decimal import Decimal

from .language import normalize

ALIASES = {
    "पैराशूट": "parachute", "पेराशूट": "parachute", "सफोला": "saffola",
    "साफोला": "saffola", "गोल्ड": "gold", "एक्टिव": "active", "लिवॉन": "livon",
    "लिवोन": "livon", "निहार": "nihar", "जैस्मिन": "jasmine", "मिली": "ml",
    "एमएल": "ml", "लीटर": "litre", "लिटर": "litre", "liters": "litre", "litres": "litre",
    "liter": "litre", "ltrs": "litre", "milliliters": "ml", "millilitres": "ml",
    "ಪ್ಯಾರಾಶೂಟ್": "parachute", "ಪ್ಯಾರಾಶೂಟು": "parachute", "ಸಫೋಲಾ": "saffola",
    "ಆಕ್ಟಿವ್": "active", "ಗೋಲ್ಡ್": "gold", "ತೆಂಗಿನ ಎಣ್ಣೆ": "coconut oil",
    "ತೆಂಗಿನೆಣ್ಣೆ": "coconut oil", "ಲೀಟರ್": "litre", "ಎಂಎಲ್": "ml",
    "नारियल तेल": "coconut oil", "தேங்காய் எண்ணெய்": "coconut oil",
    "નાળિયેર તેલ": "coconut oil", "खोबरेल तेल": "coconut oil", "घोबरेल तेल": "coconut oil",
    "కొబ్బరి నూనె": "coconut oil", "വെളിച്ചെണ്ണ": "coconut oil",
    "নারকেল তেল": "coconut oil", "নারিকেল তেল": "coconut oil", "ନଡ଼ିଆ ତେଲ": "coconut oil",
}
PACK = re.compile(r"\b(\d+(?:\.\d+)?)\s*(ml|litre|kg|grams?|g|l)\b")
BRANDS = ("parachute", "saffola", "livon", "set wet", "nihar")
TERMS = ("active", "gold", "oats", "masala", "honey", "peanut butter", "jasmine",
         "aloe vera", "coconut oil", "hair cream", "serum", "hair gel", "deodorant")


def normalized_product(text):
    text = normalize(text)
    for alias, canonical in ALIASES.items():
        text = re.sub(rf"(?<!\w){alias}(?!\w)", canonical, text)
    return text


def pack_kind(match):
    amount, unit = match.groups()
    size = Decimal(amount)
    if unit in ("litre", "l"):
        return "ml", size * 1000
    if unit == "kg":
        return "g", size * 1000
    return ("ml" if unit == "ml" else "g"), size


def skus(conn, distributor):
    return [dict(row) for row in conn.execute(
        "SELECT p.*, COALESCE(s.remaining,0) AS available FROM products p "
        "LEFT JOIN stock s ON s.sku=p.id AND s.distributor=? ORDER BY p.id", (distributor,))]


def names_product(phrase):
    source = normalized_product(phrase or "")
    return bool(re.search(r"\bp\d{3}\b", source) or any(name in source for name in BRANDS + TERMS))


def match_products(products, phrase, scope=None):
    source = normalized_product(phrase or "")
    possible = [p for p in products if scope is None or p["id"] in scope]
    exact = re.search(r"\bp\d{3}\b", source)
    if exact:
        return [p for p in possible if p["id"] == exact[0].upper()]
    brands = [word for word in BRANDS if word in source]
    terms = [word for word in TERMS if word in source]
    matches = list(PACK.finditer(source))
    target = pack_kind(matches[-1]) if matches else None
    if not (brands or terms or target):
        return possible if scope else []
    found = []
    for product in possible:
        label = normalized_product(product["name"])
        size = PACK.search(normalized_product(product["pack"]))
        if brands and product["brand"].lower() not in brands:
            continue
        if not all(term in label for term in terms):
            continue
        if target and (size is None or pack_kind(size) != target):
            continue
        found.append(product)
    if any(word in source for word in ("small", "छोटा")) and len(found) > 1 and not target:
        small = [p for p in found if p["pack"] in ("200 ml", "50 ml", "40 g")]
        if len(small) > 1:
            return small
    return found


def units(quantity, unit, product):
    if type(quantity) not in (int, float):
        return None
    number = Decimal(str(quantity))
    if not number.is_finite() or not 0 < number <= 1_000_000 or unit == "boxes":
        return None
    if unit in ("ml", "litres"):
        pack = PACK.search(normalized_product(product["pack"]))
        if pack is None or pack_kind(pack)[0] != "ml":
            return None
        number = number * (1000 if unit == "litres" else 1) / pack_kind(pack)[1]
    if number != number.to_integral_value():
        return None
    return int(number)


def recommendations(conn, outlet, products, at, *, exclude=(), cross=False):
    history = {r["sku"]: r for r in conn.execute(
        "SELECT * FROM history WHERE retailer=?", (outlet["id"],))}
    preferred = {name.strip() for name in outlet["brands"].split(",")}
    scored = []
    for p in products:
        if p["available"] < p["minimum"] or p["id"] in exclude:
            continue
        past = history.get(p["id"])
        days = (at.date() - date.fromisoformat(past["ordered"])).days if past else -1
        if past:
            baseline = past["last"] or round(past["monthly"] * outlet["frequency"] / 30)
        elif cross and p["brand"] in preferred and p["brand"].lower() in outlet["cross_sell"].lower():
            baseline = p["minimum"]
        else:
            continue
        quantity = max(p["minimum"], min(p["available"], baseline))
        ranked = (past is None, days < outlet["frequency"], -days, p["brand"] not in preferred,
                  -(past["last"] if past else 0), p["id"])
        scored.append((ranked, p, quantity, past))
    return [(p, qty, past) for _, p, qty, past in sorted(scored, key=lambda row: row[0])]


def substitute(products, requested):
    possible = [p for p in products if p["id"] != requested["id"]
                and p["available"] >= p["minimum"] and p["category"] == requested["category"]]
    possible.sort(key=lambda p: (p["brand"] != requested["brand"],
                                 p["pack"] != requested["pack"], p["id"]))
    return possible[0] if possible else None


def larger_pack(products, phrase, active_sku):
    matches = match_products(products, phrase)
    active = next((p for p in products if p["id"] == active_sku), None)
    if matches and len({p["name"] for p in matches}) == 1:
        base = active if active in matches else min(matches, key=lambda p: pack_size(p)[1])
    elif not matches and active:
        base = active
    else:
        return None
    unit, size = pack_size(base)
    upsells = [p for p in products if p["name"] == base["name"] and p["available"] >= p["minimum"]
               and pack_size(p)[0] == unit and pack_size(p)[1] > size]
    return min(upsells, key=lambda p: pack_size(p)[1], default=None)


def pack_size(product):
    match = PACK.search(normalized_product(product["pack"]))
    return pack_kind(match) if match else ("", Decimal(0))


def label(product):
    return f"{product['name']} {product['pack']}"


def rupees(paise):
    whole, cents = divmod(paise, 100)
    return f"₹{whole}.{cents:02}" if cents else f"₹{whole}"
