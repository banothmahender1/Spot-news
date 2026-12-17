"""
Telugu AI News Bulletin bot  (version 2)
----------------------------------------
Every run:
  1. Reads free news feeds: NTV Telugu, TV9 Telugu (with article photos) + Google News
  2. Groups the same story from different outlets, ranks the biggest stories
  3. Gemini (free tier) picks the most important real news (skips astrology,
     lifestyle, gossip) and writes a short Telugu TV-style bulletin
  4. edge-tts makes the Telugu female anchor voice
  5. Uses the photo from the news article itself (credited on screen);
     falls back to Pixabay / a coloured card when an article has no photo
  6. ffmpeg builds a vertical 1080x1920 news video:
     top bar + LIVE, story photo with slow zoom, anchor panel,
     headline strip and a scrolling ticker
  7. Uploads to YouTube (only if YouTube secrets are set)
  8. Saves used story IDs in posted.json so nothing repeats

Settings come from environment variables (GitHub Secrets / Variables).
"""

import os, re, io, json, html, glob, random, asyncio, hashlib, subprocess, sys, time
from datetime import datetime, timezone, timedelta

import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter

# ---------------- settings ----------------
CHANNEL_NAME  = os.getenv("CHANNEL_NAME") or "Telugu AI News"
VOICE         = os.getenv("TTS_VOICE") or "te-IN-ShrutiNeural"      # female Telugu voice
GEMINI_KEY    = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL  = os.getenv("GEMINI_MODEL") or "gemini-flash-latest"
PEXELS_KEY    = os.getenv("PEXELS_API_KEY", "")
PIXABAY_KEY   = os.getenv("PIXABAY_API_KEY", "")
MAX_STORIES   = int(os.getenv("MAX_STORIES") or "5")
CANDIDATES    = int(os.getenv("CANDIDATES") or "18")     # stories shown to Gemini to choose from
PRIVACY       = os.getenv("YT_PRIVACY") or "public"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}

FEEDS = [
    "https://ntvtelugu.com/feed",
    "https://tv9telugu.com/feed",
    "https://news.google.com/rss/search?q=%E0%B0%A4%E0%B1%86%E0%B0%B2%E0%B0%82%E0%B0%97%E0%B0%BE%E0%B0%A3&hl=te&gl=IN&ceid=IN:te",  # తెలంగాణ
    "https://news.google.com/rss/search?q=Hyderabad&hl=te&gl=IN&ceid=IN:te",
    "https://news.google.com/rss?hl=te&gl=IN&ceid=IN:te",                                   # Top stories (Telugu)
]
EXTRA_FEEDS = [f.strip() for f in os.getenv("EXTRA_FEEDS", "").split(",") if f.strip()]

W, H, FPS = 1080, 1920, 30
PHOTO_Y, PHOTO_H = 170, 830          # story photo area
ANCHOR_Y, ANCHOR_H = 1010, 520       # anchor panel area
HEAD_Y, HEAD_H = 1560, 210           # headline strip
TICK_Y, TICK_H = 1780, 100           # ticker
IST = timezone(timedelta(hours=5, minutes=30))

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "out"); WORK = os.path.join(ROOT, "work")
POSTED_FILE = os.path.join(ROOT, "posted.json")
os.makedirs(OUT, exist_ok=True); os.makedirs(WORK, exist_ok=True)
T0 = time.time()
def log(*a):
    print(f"[{time.time() - T0:6.1f}s]", *a, flush=True)


# ---------------- fonts (Telugu + English mixed) ----------------
def _find(pats):
    for p in pats:
        hits = sorted(glob.glob(f"/usr/share/fonts/**/{p}", recursive=True) +
                      glob.glob(os.path.join(ROOT, p)) + glob.glob(os.path.join(ROOT, "assets", p)))
        if hits:
            return hits[0]
    return None

TE_BOLD = _find(["NotoSansTelugu-Bold.ttf", "NotoSansTelugu-Bold.*", "NotoSansTelugu*Bold*", "NotoSansTelugu*", "Lohit-Telugu*", "Pothana*"])
TE_REG  = _find(["NotoSansTelugu-Regular.ttf", "NotoSansTelugu-Regular.*", "NotoSansTelugu*"]) or TE_BOLD
LA_BOLD = _find(["NotoSans-Bold.ttf", "NotoSans-Bold.*", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"])
LA_REG  = _find(["NotoSans-Regular.ttf", "NotoSans-Regular.*", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"]) or LA_BOLD

_fc = {}
def _load(path, size):
    if (path, size) not in _fc:
        try:
            _fc[(path, size)] = ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            try:
                _fc[(path, size)] = ImageFont.truetype(path, size)
            except Exception:
                _fc[(path, size)] = ImageFont.load_default()
    return _fc[(path, size)]

class MixFont:
    """Telugu letters use the Telugu font, everything else (English, numbers) a Latin font."""
    def __init__(self, size, bold=True):
        te = (TE_BOLD if bold else TE_REG) or (LA_BOLD if bold else LA_REG)
        la = (LA_BOLD if bold else LA_REG) or te
        self.te, self.la, self.size = _load(te, size), _load(la, size), size
        try:
            self.ascent = max(self.te.getmetrics()[0], self.la.getmetrics()[0])
        except Exception:
            self.ascent = size

def font(size, bold=True):
    return MixFont(size, bold)

def _runs(text):
    out, cur, mode = [], "", None
    for ch in text:
        m = "te" if ("\u0c00" <= ch <= "\u0c7f" or ch in "\u200c\u200d") else ("sp" if ch == " " else "la")
        if m == "sp":
            m = mode or "la"
        if mode in (None, m):
            cur += ch; mode = m
        else:
            out.append((mode, cur)); cur, mode = ch, m
    if cur:
        out.append((mode, cur))
    return out

_meas = ImageDraw.Draw(Image.new("L", (4, 4)))
def text_w(text, f):
    return sum(_meas.textlength(t, font=f.te if m == "te" else f.la) for m, t in _runs(text))

def draw_text(d, xy, text, f, fill):
    x, base = xy[0], xy[1] + f.ascent
    for m, t in _runs(text):
        ff = f.te if m == "te" else f.la
        d.text((x, base), t, font=ff, fill=fill, anchor="ls")
        x += d.textlength(t, font=ff)


# ---------------- 1. fetch news ----------------
def norm_title(t):
    t = re.sub(r"\s+-\s+[^-]+$", "", t)          # drop " - Publisher"
    return re.sub(r"\W+", " ", t).strip().lower()

def story_id(title):
    return hashlib.md5(norm_title(title).encode()).hexdigest()[:12]

def words(t):
    return {w for w in norm_title(t).split() if len(w) > 2}

def similar(a, b):
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0

def load_posted():
    try:
        return json.load(open(POSTED_FILE, encoding="utf-8"))
    except Exception:
        return []

def entry_image(e, raw):
    for key in ("media_content", "media_thumbnail"):
        for m in e.get(key) or []:
            if m.get("url"):
                return m["url"]
    for enc in e.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image") and enc.get("href"):
            return enc["href"]
    m = re.search(r"<img[^>]+src=[\"']([^\"']+)", raw or "")
    return html.unescape(m.group(1)) if m else ""

def fetch_stories(posted):
    import feedparser
    seen, items = set(posted), []
    for url in FEEDS + EXTRA_FEEDS:
        try:
            r = requests.get(url, headers=UA, timeout=30)
            feed = feedparser.parse(r.content)
        except Exception as ex:
            log("feed error", url, ex); continue
        feed_name = re.sub(r"\s*[-|–].*$", "", (feed.feed.get("title") or "").strip())
        n = 0
        for e in feed.entries[:40]:
            title = html.unescape(e.get("title", "")).strip()
            if not title:
                continue
            sid = story_id(title)
            if sid in seen:
                continue
            content = (e.get("content") or [{}])[0].get("value", "") if e.get("content") else ""
            raw = content or e.get("summary", "")
            text = re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", html.unescape(raw))).strip()
            src = e.get("source")
            pub = (src.get("title", "") if hasattr(src, "get") else "") or \
                  (title.rsplit(" - ", 1)[1].strip() if "news.google" in url and " - " in title else "") or feed_name
            items.append(dict(id=sid, title=re.sub(r"\s+-\s+[^-]+$", "", title) if "news.google" in url else title,
                              snippet=text[:900], publisher=pub, words=words(title),
                              image=entry_image(e, raw), grouped=max(e.get("summary", "").count("<li>"), 1)))
            n += 1
        log(f"feed {feed_name or url[:40]}: {n} new items")

    # group the same story told by different outlets (similar headline words)
    clusters = []
    for it in items:
        for c in clusters:
            if it["id"] in c["ids"] or similar(it["words"], c["words"]) >= 0.5:
                c["publishers"].add(it["publisher"] or it["id"]); c["ids"].add(it["id"])
                c["grouped"] = max(c["grouped"], it["grouped"]); c["count"] += 1
                if not c["image"] and it["image"]:
                    c["image"], c["image_pub"] = it["image"], it["publisher"]
                if len(it["snippet"]) > len(c["snippet"]):
                    c["snippet"] = it["snippet"]
                break
        else:
            clusters.append(dict(it, publishers={it["publisher"] or it["id"]}, ids={it["id"]}, count=1,
                                 image_pub=it["publisher"] if it["image"] else ""))
    for c in clusters:
        c["sources"] = max(len(c["publishers"]), c["grouped"])
        c["all_ids"] = sorted(c["ids"])
    ranked = sorted(clusters, key=lambda c: (c["sources"], c["count"], bool(c["image"])), reverse=True)
    multi = sum(1 for c in ranked if c["sources"] >= 2)
    log(f"{len(items)} new headlines -> {len(clusters)} stories ({multi} reported by 2+ outlets)")
    return ranked[:CANDIDATES]


# ---------------- 2. pick + script with Gemini ----------------
PROMPT = """You are the news editor and script writer for a Telugu TV news channel called "{channel}".

STEP 1 - choose: from the candidate stories below, choose up to {n} of the most important REAL news
stories for a bulletin. Priority: Telangana and Hyderabad news, then Andhra Pradesh, national and big
international news. Prefer stories reported by more outlets ("outlets" field).
Never choose: astrology, horoscopes, rasi phalalu, lifestyle or health tips, recipes, quizzes, riddles,
film gossip, viral/funny social media posts, sponsored content or clickbait questions.
List the ids of candidates that are not real news (the kinds above) in "rejected_ids".

STEP 2 - write: for each chosen story write in simple, natural spoken Telugu (Telugu script only) for a
female news anchor:
- headline: at most 7 words
- script: 2-3 sentences, 25-45 words
- photo_keyword: 2-3 generic ENGLISH words for a backup stock photo (e.g. "hyderabad traffic"). Never a name.
Use ONLY facts in the candidate text. Do not invent numbers, names, quotes or reasons. Neutral tone,
no opinions. If something is a claim or allegation, say who made it.
Also write intro (one sentence greeting viewers, saying these are the top stories) and outro (one sentence
asking viewers to follow/subscribe for more news).

Return JSON only:
{{"intro": "...", "stories": [{{"id": "...", "headline": "...", "script": "...", "photo_keyword": "..."}}],
 "rejected_ids": ["..."], "outro": "..."}}

Candidate stories:
{stories}
"""

def write_script(stories):
    if not GEMINI_KEY:
        sys.exit("GEMINI_API_KEY is missing. Add it in GitHub > Settings > Secrets > Actions.")
    data = [{"id": s["id"], "outlets": s["sources"], "headline": s["title"], "details": s["snippet"][:700]}
            for s in stories]
    body = {"contents": [{"parts": [{"text": PROMPT.format(channel=CHANNEL_NAME, n=MAX_STORIES,
                                     stories=json.dumps(data, ensure_ascii=False, indent=1))}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}}
    models = []
    for m in [GEMINI_MODEL, "gemini-flash-latest", "gemini-2.5-flash", "gemini-flash-lite-latest"]:
        if m and m not in models:
            models.append(m)
    last = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            log(f"asking Gemini ({model}), try {attempt + 1} ...")
            try:
                r = requests.post(url, json=body, timeout=150, headers={"x-goog-api-key": GEMINI_KEY})
            except requests.exceptions.RequestException as e:
                last = f"{model}: {type(e).__name__}"; log("  no reply:", last)
                break                                   # slow model: move on to the next one
            if r.status_code == 200:
                try:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                    log("  Gemini answered")
                    return json.loads(text)
                except Exception as e:
                    last = f"{model}: bad reply ({e})"; log("  ", last); continue
            last = f"{model}: HTTP {r.status_code} {r.text[:300]}"; log("  ", last)
            if r.status_code in (401, 403) or "API key" in r.text:
                sys.exit("Gemini rejected the API key. Check the GEMINI_API_KEY secret.")
            if r.status_code in (400, 404):
                break                                   # model not available: try the next one
            time.sleep(15)                              # busy (429/500/503): wait and retry
    sys.exit("Gemini did not answer. Last problem: " + last)


# ---------------- 3. voice ----------------
def tts(text, path):
    import edge_tts
    async def run():
        await edge_tts.Communicate(text, VOICE, rate="+5%").save(path)
    for attempt in range(3):
        try:
            asyncio.run(run()); return path
        except Exception as e:
            log("voice error, retrying:", e); time.sleep(5)
    raise RuntimeError("Telugu voice (edge-tts) failed 3 times")

def duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout
    return float(out.strip())


# ---------------- 4. pictures ----------------
def cover(img, w, h, focus_y=0.5):
    img = img.convert("RGB"); r = max(w / img.width, h / img.height)
    img = img.resize((max(w, int(img.width * r + 0.5)), max(h, int(img.height * r + 0.5))), Image.LANCZOS)
    x = (img.width - w) // 2; y = int((img.height - h) * focus_y)
    return img.crop((x, y, x + w, y + h))

def gradient_card(w, h, seed, title=""):
    rnd = random.Random(seed)
    c1 = tuple(rnd.randint(20, 120) for _ in range(3)); c2 = tuple(rnd.randint(0, 60) for _ in range(3))
    img = Image.new("RGB", (w, h)); d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / h; d.line([(0, y), (w, y)], fill=tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3)))
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0)); g = ImageDraw.Draw(glow)
    for _ in range(10):
        x, y, r = rnd.randint(0, w), rnd.randint(0, h), rnd.randint(80, 300)
        g.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 14))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB"); d = ImageDraw.Draw(img)
    if title:
        f = font(90); draw_text(d, ((w - text_w(title, f)) / 2, h / 2 - 70), title, f, "white")
    return img

def download_image(url):
    try:
        r = requests.get(url, headers=UA, timeout=30)
        if r.status_code == 200 and len(r.content) > 5000:
            img = Image.open(io.BytesIO(r.content)); img.load()
            if img.width >= 300:
                return img.convert("RGB")
    except Exception as e:
        log("photo download failed:", e)
    return None

USED_PHOTOS = set()
def stock_photo(keyword, seed):
    if PIXABAY_KEY and keyword:
        for q in (keyword, keyword.split()[0]):
            try:
                r = requests.get("https://pixabay.com/api/", params={
                    "key": PIXABAY_KEY, "q": q, "image_type": "photo", "orientation": "horizontal",
                    "safesearch": "true", "per_page": 30}, timeout=30)
                hits = [h for h in r.json().get("hits", []) if h["id"] not in USED_PHOTOS]
                if hits:
                    h = random.Random(seed).choice(hits[:10]); USED_PHOTOS.add(h["id"])
                    img = download_image(h["largeImageURL"])
                    if img:
                        return img
            except Exception as e:
                log("pixabay error:", e)
    return gradient_card(1600, 1000, seed)

def story_photo(story, keyword, seed):
    """Photo from the article itself first (with credit), else stock photo."""
    if story and story.get("image"):
        img = download_image(story["image"])
        if img:
            return img, story.get("image_pub") or story.get("publisher") or ""
    return stock_photo(keyword, seed), ""

def anchor_image():
    for name in ("anchor.png", "anchor.jpg", "anchor.jpeg", "anchor.webp"):
        for p in (os.path.join(ROOT, name), os.path.join(ROOT, "assets", name)):
            if os.path.exists(p):
                return Image.open(p)
    for ext in ("png", "PNG", "jpg", "JPG", "jpeg", "JPEG", "webp"):
        hits = sorted(glob.glob(os.path.join(ROOT, f"*.{ext}")))
        if hits:
            log("anchor photo:", os.path.basename(hits[0]))
            try:
                return Image.open(hits[0])
            except Exception as e:
                log("cannot open anchor photo:", e)
    log("no anchor photo found: using a channel card instead")
    return None


# ---------------- 5. graphics layers ----------------
def wrap(text, f, max_w):
    lines, cur = [], ""
    for wd in text.split():
        test = (cur + " " + wd).strip()
        if text_w(test, f) <= max_w or not cur:
            cur = test
        else:
            lines.append(cur); cur = wd
    if cur:
        lines.append(cur)
    return lines

def make_base(photo, anchor, path):
    """Blurred full-screen background + anchor panel (static layer)."""
    bg = cover(photo, W // 4, H // 4).filter(ImageFilter.GaussianBlur(6)).resize((W, H))
    bg = Image.eval(bg, lambda v: int(v * 0.45))
    if anchor is not None:
        bg.paste(cover(anchor, W, ANCHOR_H, focus_y=0.15), (0, ANCHOR_Y))
    else:
        bg.paste(gradient_card(W, ANCHOR_H, "studio", CHANNEL_NAME), (0, ANCHOR_Y))
    bg.save(path)

def make_overlay(headline, tag, stamp, credit, path):
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(ov)
    # top bar
    d.rectangle([0, 0, W, 160], fill=(12, 22, 60, 255))
    d.rectangle([0, 152, W, 160], fill=(220, 20, 40, 255))
    draw_text(d, (36, 22), CHANNEL_NAME, font(60), "white")
    d.rounded_rectangle([W - 210, 42, W - 36, 112], 12, fill=(220, 20, 40, 255))
    fl = font(46); draw_text(d, (W - 123 - text_w("LIVE", fl) / 2, 46), "LIVE", fl, "white")
    draw_text(d, (38, 104), stamp, font(30, False), (200, 210, 255, 255))
    # photo credit
    if credit:
        fc = font(28, False); txt = "Photo: " + credit; tw = text_w(txt, fc)
        d.rectangle([W - tw - 40, PHOTO_Y + PHOTO_H - 52, W, PHOTO_Y + PHOTO_H], fill=(0, 0, 0, 150))
        draw_text(d, (W - tw - 20, PHOTO_Y + PHOTO_H - 50), txt, fc, (230, 230, 230, 255))
    # divider between photo and anchor
    d.rectangle([0, PHOTO_Y + PHOTO_H, W, ANCHOR_Y], fill=(220, 20, 40, 255))
    # "AI Anchor" disclosure badge
    fa = font(36); aw = text_w("AI Anchor", fa)
    d.rounded_rectangle([24, ANCHOR_Y + 20, 24 + aw + 36, ANCHOR_Y + 78], 10, fill=(0, 0, 0, 170))
    draw_text(d, (42, ANCHOR_Y + 22), "AI Anchor", fa, "white")
    # tag + headline strip
    ft = font(40); tw = text_w(tag, ft)
    d.rectangle([0, HEAD_Y - 64, tw + 60, HEAD_Y], fill=(255, 200, 0, 255))
    draw_text(d, (30, HEAD_Y - 62), tag, ft, (20, 20, 20))
    d.rectangle([0, HEAD_Y, W, HEAD_Y + HEAD_H], fill=(190, 10, 30, 245))
    for size in (66, 58, 50, 44):
        fh = font(size); lines = wrap(headline, fh, W - 80)
        if len(lines) <= 2:
            break
    lines = lines[:2]; lh = size * 1.5
    y = HEAD_Y + (HEAD_H - lh * len(lines)) / 2 - 8
    for ln in lines:
        draw_text(d, (40, y), ln, fh, "white"); y += lh
    # ticker background + bottom strip
    d.rectangle([0, TICK_Y, W, TICK_Y + TICK_H], fill=(10, 10, 10, 255))
    d.rectangle([0, TICK_Y + TICK_H, W, H], fill=(12, 22, 60, 255))
    ov.save(path)

def make_ticker(headlines, path):
    text = "   |   ".join(headlines) + "   |   "
    f = font(48)
    img = Image.new("RGBA", (int(text_w(text, f)) + 20, TICK_H), (0, 0, 0, 0))
    draw_text(ImageDraw.Draw(img), (10, 12), text, f, (255, 215, 0, 255))
    img.save(path)


# ---------------- 6. video ----------------
def render_segment(i, photo, anchor, headline, tag, audio, ticker, t_offset, stamp, credit=""):
    base, ov, ph = (os.path.join(WORK, f"{n}_{i}.png") for n in ("base", "ov", "photo"))
    make_base(photo, anchor, base)
    make_overlay(headline, tag, stamp, credit, ov)
    cover(photo, W, PHOTO_H).save(ph)
    dur = duration(audio) + 0.5
    frames = int(dur * FPS) + 2
    out = os.path.join(WORK, f"seg_{i:02d}.mp4")
    fc = (f"[1:v]scale={int(W*1.5)}:-2,zoompan=z='min(zoom+0.0007,1.15)':x='iw/2-(iw/zoom/2)':"
          f"y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{PHOTO_H}:fps={FPS}[ph];"
          f"[0:v][ph]overlay=0:{PHOTO_Y}[a];[a][2:v]overlay=0:0[b];"
          f"[b][3:v]overlay=x='W-mod((t+{t_offset:.2f})*190,w+W)':y={TICK_Y}[v]")
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-loop", "1", "-framerate", str(FPS), "-i", base,
           "-i", ph,
           "-loop", "1", "-framerate", str(FPS), "-i", ov,
           "-loop", "1", "-framerate", str(FPS), "-i", ticker,
           "-i", audio,
           "-filter_complex", fc, "-map", "[v]", "-map", "4:a", "-af", "apad",
           "-t", f"{dur:.2f}", "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
           "-ar", "44100", "-ac", "2", out]
    subprocess.run(cmd, check=True)
    return out, dur

def join(segments, path):
    lst = os.path.join(WORK, "list.txt")
    with open(lst, "w") as f:
        for s in segments:
            f.write(f"file '{s}'\n")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", lst, "-c", "copy", "-movflags", "+faststart", path], check=True)


# ---------------- 7. YouTube upload (optional) ----------------
def youtube_upload(path, title, description):
    cid, csec, rtok = (os.getenv(k, "") for k in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"))
    if not (cid and csec and rtok):
        print("YouTube secrets not set: skipping upload (download the video from the run's Artifacts).")
        return None
    tok = requests.post("https://oauth2.googleapis.com/token", data=dict(
        client_id=cid, client_secret=csec, refresh_token=rtok, grant_type="refresh_token"), timeout=30)
    tok.raise_for_status(); access = tok.json()["access_token"]
    meta = {"snippet": {"title": title[:100], "description": description[:4900],
                        "categoryId": "25", "defaultLanguage": "te", "tags": ["Telugu News", "Telangana", "Shorts"]},
            "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True}}
    size = os.path.getsize(path)
    init = requests.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                         headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json; charset=UTF-8",
                                  "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
                         data=json.dumps(meta), timeout=60)
    if init.status_code != 200:
        print("YouTube init failed:", init.status_code, init.text[:500]); return None
    with open(path, "rb") as f:
        up = requests.put(init.headers["Location"], data=f,
                          headers={"Authorization": f"Bearer {access}", "Content-Type": "video/mp4"}, timeout=600)
    if up.status_code in (200, 201):
        vid = up.json()["id"]; print("Uploaded: https://youtu.be/" + vid); return vid
    print("YouTube upload failed:", up.status_code, up.text[:500]); return None



# ---------------- main ----------------
def main():
    posted = load_posted()
    stories = fetch_stories(posted)
    if len(stories) < 2:
        log("Not enough new stories right now. Exiting without a video."); return
    script = write_script(stories)
    by_id = {s["id"]: s for s in stories}
    items = [s for s in script.get("stories", []) if s.get("script") and s.get("headline")][:MAX_STORIES]
    if not items:
        sys.exit("Gemini returned no stories.")
    for s in items:
        log("chosen:", s["headline"])

    now = datetime.now(IST); stamp = now.strftime("%d-%m-%Y  %I:%M %p IST")
    anchor = anchor_image()
    headlines = [s["headline"] for s in items]
    ticker = os.path.join(WORK, "ticker.png"); make_ticker(headlines, ticker)

    parts = [("ప్రధాన వార్తలు", "నేటి ముఖ్యాంశాలు", script.get("intro", ""), None, "", "intro")]
    for s in items:
        parts.append(("బ్రేకింగ్ న్యూస్", s["headline"], s["script"], by_id.get(s.get("id")),
                      s.get("photo_keyword", ""), s.get("id") or s["headline"]))
    parts.append(("ధన్యవాదాలు", "మరిన్ని వార్తల కోసం ఫాలో అవ్వండి", script.get("outro", ""), None, "", "outro"))

    segs, t = [], 0.0
    for i, (tag, head, text, story, kw, seed) in enumerate(parts):
        if not text.strip():
            continue
        audio = tts(text, os.path.join(WORK, f"voice_{i:02d}.mp3"))
        if seed in ("intro", "outro"):
            photo, credit = gradient_card(1600, 1000, now.strftime("%Y%m%d%H") + seed, tag), ""
        else:
            photo, credit = story_photo(story, kw, seed)
        seg, dur = render_segment(i, photo, anchor, head, tag, audio, ticker, t, stamp, credit)
        segs.append(seg); t += dur
        log(f"segment {i}: {dur:.1f}s  {'[article photo] ' if credit else ''}{head}")

    final = os.path.join(OUT, f"bulletin_{now.strftime('%Y%m%d_%H%M')}.mp4")
    join(segs, final)
    log("VIDEO READY:", final, f"({t:.0f}s)")

    pubs = sorted({by_id[s["id"]]["publisher"] for s in items if s.get("id") in by_id and by_id[s["id"]]["publisher"]})
    title = f"{headlines[0]} | {CHANNEL_NAME} ప్రధాన వార్తలు {now.strftime('%d-%m-%Y %I %p')}"
    desc = ("ఈ రోజు ప్రధాన వార్తలు:\n" + "\n".join("• " + h for h in headlines) +
            "\n\nThis bulletin is presented by an AI-generated anchor. Stories are summarised from "
            "public news reports" + (" (" + ", ".join(pubs) + ")" if pubs else "") +
            ". Photos: respective news outlets.\n\n#TeluguNews #Telangana #Shorts")
    youtube_upload(final, title, desc)

    # remember used and rejected stories so they never come back
    used = set()
    for s in items:
        used.update(by_id.get(s.get("id"), {}).get("all_ids", []))
    for rid in script.get("rejected_ids") or []:
        used.update(by_id.get(rid, {}).get("all_ids", []))
    json.dump((posted + sorted(used))[-3000:], open(POSTED_FILE, "w", encoding="utf-8"))
    log(f"done. remembered {len(used)} headlines")


if __name__ == "__main__":
    main()
