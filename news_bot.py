#!/usr/bin/env python3
"""
Alleyoop: redaksia automatike.
Çdo ekzekutim: lexon RSS të portaleve kosovare -> zgjedh lajmet e basketbollit që s'janë
përpunuar -> Claude shkruan lajm ORIGJINAL në shqip (vetëm nga faktet) -> e ruan në Supabase (tabela news).

Mjedisi (GitHub Secrets):
  SUPABASE_URL, SUPABASE_SERVICE_KEY, dhe GEMINI_API_KEY (falas) ose ANTHROPIC_API_KEY (me pagesë)
Opsionale: ANTHROPIC_MODEL (default claude-haiku-5-5), MAX_NEW (default 4), MAX_AGE_H (default 36)

Përdorimi:
  python news_bot.py              # prodhim
  python news_bot.py --dry-run    # s'shkruan asgjë në bazë, vetëm printon
  python news_bot.py --test       # test i brendshëm me të dhëna false (pa internet)
"""
import argparse, hashlib, json, os, re, sys, time
import urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

try:
    from bs4 import BeautifulSoup
except Exception:
    BeautifulSoup = None
try:
    from cover import make_cover
except Exception:
    make_cover = None
LEAGUE_LABEL = {"superliga": "Superliga e Kosovës", "euroleague": "Euroliga", "nba": "NBA", "fiba": "FIBA", "tjera": "Basketboll"}

UA = "Mozilla/5.0 (compatible; AlleyoopNewsBot/1.0; +https://alleyoopks.online)"

# (emri që shfaqet, [adresat e mundshme të RSS-it - provohen me radhë, përdoren të gjitha që punojnë])
FEEDS = [
    ("Asistionline", ["https://asistionline.com/feed/", "https://asistionline.com/category/kosova/superliga/feed/", "https://asistionline.com/category/nderkombetare/euroleague/feed/"]),
    ("Telegrafi", ["https://telegrafi.com/sport/feed/", "https://telegrafi.com/feed/"]),
    ("Koha.net", ["https://www.koha.net/rss/sport", "https://www.koha.net/feed", "https://www.koha.net/rss"]),
    ("Gazeta Express", ["https://www.gazetaexpress.com/sport/feed/", "https://www.gazetaexpress.com/feed/"]),
    ("Indeksonline", ["https://indeksonline.net/category/sport/feed/", "https://indeksonline.net/feed/"]),
    ("Klan Kosova", ["https://klankosova.tv/category/sport/feed/", "https://klankosova.tv/feed/"]),
    ("EuroLeague", ["https://www.euroleaguebasketball.net/rss/"]),
]
FEEDS_EXTRA = [x for x in os.environ.get("EXTRA_FEEDS", "").split(",") if x.strip()]

KOSOVO_BONUS = re.compile(r"trep[cç]a|bashkimi|peja|ylli|golden eagle|sigal|prishtina|vëllaznimi|vellaznimi|kosov|superlig|kbk|fbk|federata e basketbollit", re.I)
BASKET = re.compile(r"basket|kosh\b|koshar|nba\b|euroliga|euroleague|fiba|superliga e kosov|sigal prishtina|trep[cç]a.{0,40}(kosh|basket)", re.I)


# ---------------- Supabase ----------------
class Supa:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def _req(self, method, path, body=None, extra=None):
        h = {"apikey": self.key, "Authorization": "Bearer " + self.key, "Content-Type": "application/json"}
        h.update(extra or {})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + "/rest/v1/" + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                t = r.read().decode()
                return json.loads(t) if t else None
        except urllib.error.HTTPError as e:
            raise RuntimeError("Supabase %s %s: %s %s" % (method, path, e.code, e.read().decode()[:300]))

    def get(self, path):
        return self._req("GET", path)

    def upload(self, bucket, path, data, ctype="image/jpeg"):
        req = urllib.request.Request("%s/storage/v1/object/%s/%s" % (self.url, bucket, path), data=data, method="POST",
                                     headers={"apikey": self.key, "Authorization": "Bearer " + self.key,
                                              "Content-Type": ctype, "x-upsert": "true"})
        with urllib.request.urlopen(req, timeout=40) as r:
            r.read()
        return "%s/storage/v1/object/public/%s/%s" % (self.url, bucket, path)

    def insert(self, table, rows, conflict=None):
        p = table + ("?on_conflict=" + conflict if conflict else "")
        self._req("POST", p, rows, {"Prefer": "resolution=ignore-duplicates,return=minimal"})


# ---------------- RSS ----------------
def http(url, timeout=12, accept="*/*"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "sq,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        ct = r.headers.get_content_charset() or "utf-8"
    return raw.decode(ct, "replace")


def strip_html(s):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"').replace("&#8217;", "'")
          .replace("&#039;", "'").replace("&lt;", "<").replace("&gt;", ">").replace("&#8220;", '"').replace("&#8221;", '"'))
    return re.sub(r"\s+", " ", s).strip()


def parse_feed(xml_text):
    xml_text = re.sub(r"^[^<]*", "", xml_text)
    root = ET.fromstring(xml_text)
    items = []
    ns = {"c": "http://purl.org/rss/1.0/modules/content/", "a": "http://www.w3.org/2005/Atom"}
    for it in list(root.iter("item")) + list(root.iter("{http://www.w3.org/2005/Atom}entry")):
        def t(tag, nsx=None):
            e = it.find(tag, nsx) if nsx else it.find(tag)
            return (e.text or "").strip() if e is not None and e.text else ""
        link = t("link")
        if not link:
            le = it.find("a:link", ns)
            link = le.get("href") if le is not None else ""
        pub = t("pubDate") or t("a:published", ns) or t("a:updated", ns) or t("{http://purl.org/dc/elements/1.1/}date")
        dt = None
        if pub:
            try:
                dt = parsedate_to_datetime(pub)
            except Exception:
                try:
                    dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                except Exception:
                    dt = None
        if dt and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cats = " ".join((c.text or "") for c in it.findall("category"))
        items.append({
            "title": strip_html(t("title")), "link": link.strip(),
            "summary": strip_html(t("description") or t("a:summary", ns)),
            "content": strip_html(t("c:encoded", ns) or t("a:content", ns)),
            "cats": cats, "date": dt,
        })
    return items


def collect(max_age_h):
    out, seen_links = [], set()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_h)
    feeds = list(FEEDS) + [(urllib.parse.urlparse(u).netloc, [u]) for u in FEEDS_EXTRA]
    for name, urls in feeds:
        got = 0
        for u in urls:
            try:
                items = parse_feed(http(u, accept="application/rss+xml,application/xml,text/xml,*/*"))
            except Exception as e:
                print("  [feed] %s %s -> gabim: %s" % (name, u, str(e)[:100]))
                continue
            print("  [feed] %s %s -> %d artikuj" % (name, u, len(items)))
            for it in items:
                if not it["link"] or it["link"] in seen_links:
                    continue
                if it["date"] and it["date"] < cutoff:
                    continue
                seen_links.add(it["link"])
                it["source"] = name
                out.append(it)
                got += 1
            if got:
                break      # mjafton një adresë që punon për këtë portal
        if not got:
            print("  [feed] %s: asnjë artikull i ri/i arritshëm" % name)
    return out


ONLY_BASKET = {"Asistionline", "EuroLeague"}   # portale vetëm për basketboll: s'kërkojmë fjalë kyçe


def relevant(it):
    if it.get("source") in ONLY_BASKET:
        return True
    blob = " ".join([it["title"], it["summary"], it["cats"], it["link"]])
    return bool(BASKET.search(blob))


def score(it):
    blob = it["title"] + " " + it["summary"]
    s = 1 if it.get("source") in ONLY_BASKET else 0
    if KOSOVO_BONUS.search(blob):
        s += 2
    if re.search(r"basket", blob, re.I):
        s += 1
    return s


def article_text(url, fallback):
    txt = ""
    if BeautifulSoup:
        try:
            soup = BeautifulSoup(http(url, accept="text/html,*/*"), "html.parser")
            for t in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
                t.decompose()
            node = soup.find("article") or soup.find(attrs={"itemprop": "articleBody"}) or soup.find("main") or soup
            paras = [p.get_text(" ", strip=True) for p in node.find_all("p")]
            txt = " ".join(p for p in paras if len(p) > 40)
        except Exception as e:
            print("    (faqja nuk u hap: %s)" % str(e)[:80])
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) < len(fallback):
        txt = fallback
    return txt[:6000]


# ---------------- Claude ----------------
SYSTEM = """Je gazetar sporti në redaksinë ALLEYOOP (portal basketbolli në shqip, Kosovë). Të jepet materiali i një lajmi nga një portal tjetër. Detyra: shkruaj një lajm TËRËSISHT ORIGJINAL në gjuhën shqipe, vetëm mbi FAKTET e materialit.

RREGULLA TË PADISKUTUESHME:
- Mos kopjo fjali apo togfjalësha të gjatë nga origjinali. Ndrysho strukturën, hyrjen, titullin dhe renditjen e informacionit.
- Mos shpik asgjë: as rezultate, statistika, citate, emra, data, transferime apo pretendime. Përdor VETËM atë që del nga materiali. Nëse diçka s'është e qartë, lëre jashtë.
- Mos jep citate fjalë për fjalë. Deklaratat mund t'i përshkruash me fjalët e tua dhe duhet t'ia atribuosh personit dhe burimit ("sipas Telegrafit...") kur janë thelbi i lajmit.
- Nëse lajmi nuk është për basketboll, është thjesht opinion/thashetheme pa fakte, reklamë, ose është pothuajse i pamundur të rishkruhet pa mungesë faktesh -> "skip": true.
- Nëse lajmi i përket të njëjtit ngjarje me një nga titujt e publikuar së fundmi (do të të jepen) -> "skip": true, "reason": "dublikat".
- Stil: gazetari profesionale sportive, titull i fortë dhe konkret (jo clickbait i rremë), 70-170 fjalë, 2-4 paragrafë të ndarë me rresht të zbrazët. Përdor shqipen standarde dhe shkruaj "Euroliga" (jo "Evroliga").
- Mos përmend që tekstin e ka shkruar AI.

Kthe VETËM një JSON të vlefshëm (pa tekst tjetër, pa ```), me fushat:
{"skip": bool, "reason": "arsyeja shkurt nëse skip",
 "league": "superliga" (basketboll kosovar: Superliga, klube, përfaqësuesja, lojtarë kosovarë) | "euroleague" | "nba" | "fiba" | "tjera",
 "title": "...", "body": "...", "social": "përshkrim 1-2 fjali + 2-3 hashtag për rrjete sociale",
 "photo": "propozim i shkurtër për foto (p.sh. 'lojtari X në veprim', pa e përmendur burimin e fotos)"}"""


def call_claude(item, text, recent_titles, key, model):
    user = "BURIMI: %s\nTITULLI ORIGJINAL: %s\nDATA: %s\n\nTITUJT E PUBLIKUAR SË FUNDMI NË ALLEYOOP:\n%s\n\nMATERIALI:\n%s" % (
        item["source"], item["title"], item["date"].strftime("%Y-%m-%d %H:%M") if item["date"] else "?",
        "\n".join("- " + t for t in recent_titles[:40]) or "(asnjë)", text)
    body = {"model": model, "max_tokens": 1500, "system": SYSTEM, "messages": [{"role": "user", "content": user}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(), method="POST",
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                resp = json.loads(r.read().decode())
            break
        except urllib.error.HTTPError as e:
            last = "Anthropic %s %s" % (e.code, e.read().decode()[:300])
            if e.code in (429, 500, 502, 503, 529):
                time.sleep(5 * (attempt + 1)); continue
            raise RuntimeError(last)
        except Exception as e:
            last = str(e); time.sleep(3)
    else:
        raise RuntimeError(last)
    out = "".join(b.get("text", "") for b in resp.get("content", []))
    return parse_json(out)


def call_gemini(item, text, recent_titles, key):
    user = "BURIMI: %s\nTITULLI ORIGJINAL: %s\nDATA: %s\n\nTITUJT E PUBLIKUAR SË FUNDMI NË ALLEYOOP:\n%s\n\nMATERIALI:\n%s" % (
        item["source"], item["title"], item["date"].strftime("%Y-%m-%d %H:%M") if item["date"] else "?",
        "\n".join("- " + t for t in recent_titles[:40]) or "(asnjë)", text)
    body = {"systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.5, "maxOutputTokens": 2000, "responseMimeType": "application/json"}}
    models = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-flash-latest", "gemini-flash-lite-latest"] if m]
    last = None
    for model in models:
        url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s" % (model, key)
        for attempt in range(4):
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={"content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    resp = json.loads(r.read().decode())
                parts = resp["candidates"][0]["content"]["parts"]
                return parse_json("".join(p.get("text", "") for p in parts))
            except urllib.error.HTTPError as e:
                last = "Gemini %s %s %s" % (model, e.code, re.sub(r"\s+", " ", e.read().decode())[:140])
                print("      [%s] gabim %s (provë %d)" % (model, e.code, attempt + 1))
                if e.code in (500, 503) and attempt < 3:
                    time.sleep(10 * (attempt + 1)); continue
                break          # 404/400/429: provo modelin tjetër
            except (KeyError, IndexError, ValueError) as e:
                last = "Gemini përgjigje e pavlefshme: %s" % e; break
            except Exception as e:
                last = str(e); time.sleep(3)
    raise RuntimeError(last)


def parse_json(s):
    s = s.strip()
    s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.M).strip()
    i, j = s.find("{"), s.rfind("}")
    return json.loads(s[i:j + 1])


def valid(d):
    if d.get("skip"):
        return True
    if d.get("league") not in ("superliga", "euroleague", "nba", "fiba", "tjera"):
        return False
    t, b = (d.get("title") or "").strip(), (d.get("body") or "").strip()
    return 15 <= len(t) <= 140 and 200 <= len(b) <= 1800


def too_similar(orig, new):
    """Mbrojtje: nëse teksti i ri ka shumë togfjalësha 6-fjalësh identikë me origjinalin, e refuzojmë."""
    def grams(s):
        w = re.findall(r"\w+", s.lower())
        return {" ".join(w[i:i + 6]) for i in range(len(w) - 5)}
    a, b = grams(orig), grams(new)
    if not b:
        return False
    return len(a & b) / len(b) > 0.12


# ---------------- Kryesorja ----------------
def h(s):
    return hashlib.sha1(s.encode()).hexdigest()[:16]


def run(args):
    url, skey, akey = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY"), os.environ.get("ANTHROPIC_API_KEY")
    model = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
    max_new = int(os.environ.get("MAX_NEW", "4"))
    max_age = int(os.environ.get("MAX_AGE_H", "36"))
    gkey = os.environ.get("GEMINI_API_KEY")
    if not (akey or gkey):
        print("GABIM: mungon GEMINI_API_KEY (ose ANTHROPIC_API_KEY) te GitHub -> Settings -> Secrets."); return 2
    print("Modeli: " + ("Gemini" if gkey else "Claude"))
    db = None
    if not args.dry_run:
        if not (url and skey):
            print("GABIM: mungon SUPABASE_URL / SUPABASE_SERVICE_KEY."); return 2
        db = Supa(url, skey)
    print("== Alleyoop bot %s ==" % datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    seen, recent = set(), []
    if db:
        since = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for r in db.get("news_seen?select=id&created_at=gte.%s&limit=3000" % since) or []:
            seen.add(r["id"])
        recent = [r["title"] for r in db.get("news?select=title&order=created_at.desc&limit=40") or []]
    items = collect(max_age)
    cand = [it for it in items if h(it["link"]) not in seen and relevant(it)]
    print("Artikuj gjithsej: %d, relevantë të rinj: %d" % (len(items), len(cand)))
    cand.sort(key=lambda it: (-score(it), -(it["date"].timestamp() if it["date"] else 0)))
    published = 0; fails = 0
    for it in cand:
        if published >= max_new:
            print("Kufiri MAX_NEW arritur; pjesa tjetër vazhdon në ekzekutimin e radhës."); break
        print("- [%s] %s" % (it["source"], it["title"]))
        text = article_text(it["link"], it["content"] or it["summary"])
        if len(text) < 250:
            print("    materiali shumë i shkurtër, kalohet (do provohet sërish)."); continue
        try:
            d = call_gemini(it, text, recent, gkey) if gkey else call_claude(it, text, recent, akey, model)
        except Exception as e:
            print("    GABIM modeli: %s" % str(e)[:200]); fails += 1
            if fails >= 3:
                print("Tri dështime radhazi; ndalem. Do provohet në orën e ardhshme."); break
            continue
        fails = 0
        if not valid(d):
            print("    përgjigje e pavlefshme, kalohet (do provohet sërish)."); continue
        sid = h(it["link"])
        if d.get("skip"):
            print("    SKIP: %s" % d.get("reason"))
            if db: db.insert("news_seen", [{"id": sid, "url": it["link"], "source": it["source"], "title": it["title"], "status": "skip"}], "id")
            continue
        if too_similar(text, d["body"] + " " + d["title"]):
            print("    shumë i ngjashëm me origjinalin, refuzohet.")
            if db: db.insert("news_seen", [{"id": sid, "url": it["link"], "source": it["source"], "title": it["title"], "status": "similar"}], "id")
            continue
        row = {"id": "bot-" + sid, "league": d["league"], "title": d["title"].strip(), "body": d["body"].strip(),
               "breaking": True, "auto": False, "src": "Burimi: " + it["source"], "src_url": it["link"],
               "social": (d.get("social") or "").strip()[:400], "photo_hint": (d.get("photo") or "").strip()[:200],
               "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if make_cover:
            try:
                jpg = make_cover(row["title"], LEAGUE_LABEL.get(row["league"], ""), row["league"] == "superliga")
                if jpg and db:
                    row["img"] = db.upload("news-images", "bot-%s.jpg" % sid, jpg)
                elif jpg:
                    print("    (foto e krijuar, %d KB)" % (len(jpg) // 1024))
            except Exception as e:
                print("    foto nuk u ngarkua (vazhdon pa foto): %s" % str(e)[:120])
        print("    PUBLIKUAR: %s | %s" % (row["league"], row["title"]))
        if db:
            db.insert("news", [row], "id")
            db.insert("news_seen", [{"id": sid, "url": it["link"], "source": it["source"], "title": it["title"], "status": "published"}], "id")
        else:
            print("    ", json.dumps(row, ensure_ascii=False)[:500])
        recent.insert(0, row["title"]); published += 1
    print("U publikuan: %d lajme." % published)
    return 0


def selftest():
    sample = """<?xml version="1.0"?><rss><channel><item><title>Trepça fiton ndaj Pejës në Superligën e basketbollit</title>
    <link>https://x.test/a</link><pubDate>%s</pubDate><description>&lt;p&gt;Ndeshje e mirë&lt;/p&gt;</description><category>Basketboll</category></item>
    <item><title>Futboll: Dukagjini</title><link>https://x.test/b</link><pubDate>Mon, 01 Jan 2001 10:00:00 +0000</pubDate></item></channel></rss>""" % \
        datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    its = parse_feed(sample)
    assert len(its) == 2 and its[0]["title"].startswith("Trepça") and its[0]["date"], its
    assert relevant(its[0]) and not relevant(its[1])
    assert parse_json('```json\n{"skip": false, "league": "superliga"}\n```')["league"] == "superliga"
    ok = {"skip": False, "league": "superliga", "title": "Trepça kalon Pejën pas një ndeshjeje të fortë", "body": "x " * 150}
    assert valid(ok) and not valid({"skip": False, "league": "bar", "title": "a", "body": "b"})
    a = "Trepça ka fituar ndeshjen e javës së tetë ndaj Pejës me rezultat të thellë dhe kreu tabelën e Superligës"
    assert too_similar(a, a) and not too_similar(a, "Skuadra nga Mitrovica triumfoi në udhëtimin e saj në Pejë dhe mbetet lidere")
    print("SELFTEST OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    a = ap.parse_args()
    if a.test:
        selftest(); sys.exit(0)
    sys.exit(run(a))
