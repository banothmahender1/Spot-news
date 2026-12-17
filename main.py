"""
Telugu AI News Bulletin bot  (version 1)
----------------------------------------
Every run:
  1. Reads free Google News RSS feeds (Telugu)
  2. Picks the top new stories (skips ones already posted)
  3. Gemini (free tier) rewrites them as a short Telugu TV-style bulletin
  4. edge-tts makes the Telugu female anchor voice
  5. Pixabay or Pexels (free) gives a different background photo for every story
  6. ffmpeg builds a vertical 1080x1920 news video:
     top bar + LIVE, story photo with slow zoom, anchor panel,
     headline strip and a scrolling ticker
  7. Uploads to YouTube (only if YouTube secrets are set)
  8. Saves posted story IDs in posted.json so nothing repeats

Settings come from environment variables (GitHub Secrets / Variables).
"""

import os, re, json, html, glob, random, asyncio, hashlib, subprocess, sys, time
from datetime import datetime, timezone, timedelta

import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter

# ---------------- settings ----------------
CHANNEL_NAME  = os.getenv("CHANNEL_NAME") or "Telugu AI News"
VOICE         = os.getenv("TTS_VOICE", "te-IN-ShrutiNeural")      # female Telugu voice
GEMINI_KEY    = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL  = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
PEXELS_KEY    = os.getenv("PEXELS_API_KEY", "")
PIXABAY_KEY   = os.getenv("PIXABAY_API_KEY", "")
MAX_STORIES   = int(os.getenv("MAX_STORIES", "5"))
MIN_SOURCES   = int(os.getenv("MIN_SOURCES", "2"))   # story must be reported by this many outlets
PRIVACY       = os.getenv("YT_PRIVACY", "public")

FEEDS = [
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


# ---------------- fonts ----------------
def find_font(bold=True):
    pats = ["NotoSansTelugu-Bold*", "NotoSansTelugu*Bold*"] if bold else ["NotoSansTelugu-Regular*"]
    pats += ["NotoSansTelugu*", "Gidugu*", "Pothana*", "Lohit-Telugu*", "DejaVuSans-Bold*", "DejaVuSans*"]
    for p in pats:
        hits = sorted(glob.glob(f"/usr/share/fonts/**/{p}", recursive=True) +
                      glob.glob(os.path.join(ROOT, "assets", p)))
        if hits:
            return hits[0]
    return None

FONT_BOLD, FONT_REG = find_font(True), find_font(False)

def font(size, bold=True):
    path = FONT_BOLD if bold else (FONT_REG or FONT_BOLD)
    try:
        return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)
    except Exception:
        return ImageFont.truetype(path, size) if path else ImageFont.load_default()


# ---------------- 1. fetch news ----------------
def norm_title(t):
    t = re.sub(r"\s+-\s+[^-]+$", "", t)          # drop " - Publisher"
    return re.sub(r"\W+", " ", t).strip().lower()

def story_id(title):
    return hashlib.md5(norm_title(title).encode()).hexdigest()[:12]

def load_posted():
    try:
        return json.load(open(POSTED_FILE, encoding="utf-8"))
    except Exception:
        return []

def words(t):
    return {w for w in norm_title(t).split() if len(w) > 2}

def similar(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))

def fetch_stories(posted):
    import feedparser
    seen, items = set(posted), []
    for url in FEEDS + EXTRA_FEEDS:
        try:
            feed = feedparser.parse(url)
        except Exception as e:
            print("feed error", url, e); continue
        for e in feed.entries[:40]:
            title = html.unescape(e.get("title", "")).strip()
            if not title:
                continue
            sid = story_id(title)
            if sid in seen:
                continue
            desc = e.get("summary", "")
            snippet = re.sub("<[^>]+>", " ", html.unescape(desc))
            snippet = re.sub(r"\s+", " ", snippet).strip()[:600]
            src = e.get("source")
            pub = (src.get("title", "") if hasattr(src, "get") else "") or \
                  (title.rsplit(" - ", 1)[1].strip() if " - " in title else "")
            items.append(dict(id=sid, title=re.sub(r"\s+-\s+[^-]+$", "", title), snippet=snippet,
                              publisher=pub, words=words(title),
                              grouped=max(desc.count("<li>"), 1)))

    # group the same story told by different outlets (similar headline words)
    clusters = []
    for it in items:
        for c in clusters:
            if it["id"] == c["id"] or similar(it["words"], c["words"]) >= 0.5:
                c["publishers"].add(it["publisher"] or it["id"]); c["ids"].add(it["id"])
                c["grouped"] = max(c["grouped"], it["grouped"]); c["count"] += 1
                break
        else:
            clusters.append(dict(it, publishers={it["publisher"] or it["id"]}, ids={it["id"]}, count=1))
    for c in clusters:
        c["sources"] = max(len(c["publishers"]), c["grouped"])
    ranked = sorted(clusters, key=lambda c: (c["sources"], c["count"]), reverse=True)

    verified = [c for c in ranked if c["sources"] >= MIN_SOURCES]
    picked = verified[:MAX_STORIES]
    if len(picked) < 3:      # not enough double-reported stories: top up with the leading stories
        extra = [c for c in ranked if c not in picked][:max(0, min(MAX_STORIES, 4) - len(picked))]
        picked += extra
        print(f"only {len(verified)} stories had {MIN_SOURCES}+ outlets; added {len(extra)} top single-outlet stories")
    print(f"found {len(items)} new headlines -> {len(clusters)} stories, {len(verified)} with {MIN_SOURCES}+ outlets")
    for c in picked:
        print(f"  [{c['sources']} outlet(s)] {c['title'][:80]}")
    for c in picked:          # remember every headline of the story so it never repeats
        c["all_ids"] = sorted(c["ids"])
    return picked


# ---------------- 2. script with Gemini ----------------
PROMPT = """You are the script writer for a Telugu TV news channel called "{channel}".
Write a short news bulletin in simple, natural spoken Telugu (Telugu script only) for a female news anchor.

Rules:
- Use ONLY facts present in the input below. Do not invent numbers, names, quotes or reasons.
- Neutral tone. No opinions. If something is a claim or allegation, say who said it.
- Each story: headline of at most 7 words, and a script of 2-3 sentences (25-45 words).
- photo_keyword: 2-3 generic ENGLISH words for a stock photo matching the story's theme
  (e.g. "hyderabad traffic", "farm field", "court building"). Never a person's name.
- intro: one sentence greeting viewers and saying these are the top stories.
- outro: one sentence asking viewers to follow/subscribe for more news.

Return JSON only:
{{"intro": "...", "stories": [{{"id": "...", "headline": "...", "script": "...", "photo_keyword": "..."}}], "outro": "..."}}

Input stories:
{stories}
"""

def write_script(stories):
    if not GEMINI_KEY:
        sys.exit("GEMINI_API_KEY is missing. Add it in GitHub > Settings > Secrets > Actions.")
    data = [{"id": s["id"], "headline": s["title"], "details": s["snippet"]} for s in stories]
    body = {"contents": [{"parts": [{"text": PROMPT.format(channel=CHANNEL_NAME,
                                     stories=json.dumps(data, ensure_ascii=False, indent=1))}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}}
    # try the chosen model first, then free backups; retry slow/busy replies
    models = []
    for m in [GEMINI_MODEL, "gemini-flash-latest", "gemini-flash-lite-latest", "gemini-2.5-flash"]:
        if m and m not in models:
            models.append(m)
    last = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            try:
                print(f"asking Gemini ({model}), try {attempt + 1} ...")
                r = requests.post(url, json=body, timeout=300,
                                  headers={"x-goog-api-key": GEMINI_KEY})
            except requests.exceptions.RequestException as e:
                last = f"{model}: {type(e).__name__}"; print("  no reply:", last)
                time.sleep(10); continue
            if r.status_code == 200:
                try:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                    return json.loads(text)
                except Exception as e:
                    last = f"{model}: bad reply ({e})"; print("  ", last); continue
            last = f"{model}: HTTP {r.status_code} {r.text[:300]}"; print("  ", last)
            if r.status_code in (400, 401, 403):
                if "API key" in r.text or r.status_code in (401, 403):
                    sys.exit("Gemini rejected the API key. Check the GEMINI_API_KEY secret.")
                break                       # model not available: try the next one
            time.sleep(20)                  # busy (429/500/503): wait and retry
    sys.exit("Gemini did not answer. Last problem: " + last)


# ---------------- 3. voice ----------------
def tts(text, path):
    import edge_tts
    async def run():
        await edge_tts.Communicate(text, VOICE, rate="+5%").save(path)
    asyncio.run(run())
    return path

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
    for _ in range(10):                                     # soft circles for depth
        x, y, r = rnd.randint(0, w), rnd.randint(0, h), rnd.randint(80, 300)
        g.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 14))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB"); d = ImageDraw.Draw(img)
    if title:
        f = font(90); tw = d.textlength(title, font=f)
        d.text(((w - tw) / 2, h / 2 - 60), title, font=f, fill="white")
    return img

USED_PHOTOS = set()
def story_photo(keyword, seed):
    if PEXELS_KEY and keyword:
        try:
            r = requests.get("https://api.pexels.com/v1/search",
                             params={"query": keyword, "per_page": 20, "orientation": "landscape"},
                             headers={"Authorization": PEXELS_KEY}, timeout=30)
            photos = [p for p in r.json().get("photos", []) if p["id"] not in USED_PHOTOS]
            if photos:
                p = random.Random(seed).choice(photos[:10]); USED_PHOTOS.add(p["id"])
                path = os.path.join(WORK, f"px_{p['id']}.jpg")
                open(path, "wb").write(requests.get(p["src"]["large2x"], timeout=60).content)
                return Image.open(path)
        except Exception as e:
            print("pexels error:", e)
    if PIXABAY_KEY and keyword:
        try:
            r = requests.get("https://pixabay.com/api/", params={
                "key": PIXABAY_KEY, "q": keyword, "image_type": "photo", "orientation": "horizontal",
                "safesearch": "true", "per_page": 30}, timeout=30)
            hits = [h for h in r.json().get("hits", []) if h["id"] not in USED_PHOTOS]
            if not hits and " " in keyword:            # retry with the first word only
                r = requests.get("https://pixabay.com/api/", params={
                    "key": PIXABAY_KEY, "q": keyword.split()[0], "image_type": "photo",
                    "orientation": "horizontal", "safesearch": "true", "per_page": 30}, timeout=30)
                hits = [h for h in r.json().get("hits", []) if h["id"] not in USED_PHOTOS]
            if hits:
                h = random.Random(seed).choice(hits[:10]); USED_PHOTOS.add(h["id"])
                path = os.path.join(WORK, f"pb_{h['id']}.jpg")
                open(path, "wb").write(requests.get(h["largeImageURL"], timeout=60).content)
                return Image.open(path)
        except Exception as e:
            print("pixabay error:", e)
    return gradient_card(1600, 1000, seed)     # no key / no result: coloured card, different per story

def anchor_image():
    for name in ("anchor.png", "anchor.jpg", "anchor.jpeg", "anchor.webp"):
        for p in (os.path.join(ROOT, name), os.path.join(ROOT, "assets", name)):
            if os.path.exists(p):
                return Image.open(p)
    # otherwise use any photo in the main folder, whatever its name
    for ext in ("png", "PNG", "jpg", "JPG", "jpeg", "JPEG", "webp", "heic", "HEIC"):
        hits = sorted(glob.glob(os.path.join(ROOT, f"*.{ext}")))
        if hits:
            print("anchor photo:", os.path.basename(hits[0]))
            try:
                return Image.open(hits[0])
            except Exception as e:
                print("cannot open anchor photo:", e)
    print("no anchor photo found: using a channel card instead")
    return None


# ---------------- 5. graphics layers ----------------
def wrap(draw, text, f, max_w):
    words, lines, cur = text.split(), [], ""
    for wd in words:
        test = (cur + " " + wd).strip()
        if draw.textlength(test, font=f) <= max_w or not cur:
            cur = test
        else:
            lines.append(cur); cur = wd
    if cur: lines.append(cur)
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

def make_overlay(headline, tag, stamp, path):
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(ov)
    # top bar
    d.rectangle([0, 0, W, 160], fill=(12, 22, 60, 255))
    d.rectangle([0, 152, W, 160], fill=(220, 20, 40, 255))
    d.text((36, 30), CHANNEL_NAME, font=font(62), fill="white")
    d.rounded_rectangle([W - 210, 42, W - 36, 112], 12, fill=(220, 20, 40, 255))
    d.text((W - 186, 46), "LIVE", font=font(48), fill="white")
    d.text((38, 108), stamp, font=font(30, False), fill=(200, 210, 255, 255))
    # frame lines around photo and anchor
    d.rectangle([0, PHOTO_Y + PHOTO_H, W, ANCHOR_Y], fill=(220, 20, 40, 255))
    # "AI Anchor" disclosure badge
    d.rounded_rectangle([24, ANCHOR_Y + 20, 300, ANCHOR_Y + 76], 10, fill=(0, 0, 0, 170))
    d.text((40, ANCHOR_Y + 24), "AI Anchor", font=font(38), fill="white")
    # tag + headline strip
    ft = font(40); tw = d.textlength(tag, font=ft)
    d.rectangle([0, HEAD_Y - 62, tw + 60, HEAD_Y], fill=(255, 200, 0, 255))
    d.text((30, HEAD_Y - 58), tag, font=ft, fill=(20, 20, 20))
    d.rectangle([0, HEAD_Y, W, HEAD_Y + HEAD_H], fill=(190, 10, 30, 245))
    for size in (68, 60, 52, 46):
        fh = font(size); lines = wrap(d, headline, fh, W - 80)
        if len(lines) <= 2: break
    lines = lines[:2]; lh = size * 1.45
    y = HEAD_Y + (HEAD_H - lh * len(lines)) / 2 - 6
    for ln in lines:
        d.text((40, y), ln, font=fh, fill="white"); y += lh
    # ticker background + bottom strip
    d.rectangle([0, TICK_Y, W, TICK_Y + TICK_H], fill=(10, 10, 10, 255))
    d.rectangle([0, TICK_Y + TICK_H, W, H], fill=(12, 22, 60, 255))
    ov.save(path)

def make_ticker(headlines, path):
    text = "     ●     ".join(headlines) + "     ●     "
    f = font(50); tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tw = int(tmp.textlength(text, font=f)) + 20
    img = Image.new("RGBA", (tw, TICK_H), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((10, 14), text, font=f, fill=(255, 215, 0, 255))
    img.save(path)


# ---------------- 6. video ----------------
def render_segment(i, photo, anchor, headline, tag, audio, ticker, t_offset, stamp):
    base, ov, ph = (os.path.join(WORK, f"{n}_{i}.png") for n in ("base", "ov", "photo"))
    make_base(photo, anchor, base)
    make_overlay(headline, tag, stamp, ov)
    cover(photo, W, PHOTO_H).save(ph)
    dur = duration(audio) + 0.5
    frames = int(dur * FPS) + 2
    out = os.path.join(WORK, f"seg_{i:02d}.mp4")
    fc = (f"[1:v]scale={W*2}:-1,zoompan=z='min(zoom+0.0007,1.15)':x='iw/2-(iw/zoom/2)':"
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
        for s in segments: f.write(f"file '{s}'\n")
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
        print("Not enough new verified stories right now. Exiting without a video."); return
    script = write_script(stories)
    items = [s for s in script.get("stories", []) if s.get("script") and s.get("headline")]
    if not items:
        sys.exit("Gemini returned no stories.")

    now = datetime.now(IST); stamp = now.strftime("%d-%m-%Y  %I:%M %p IST")
    anchor = anchor_image()
    headlines = [s["headline"] for s in items]
    ticker = os.path.join(WORK, "ticker.png"); make_ticker(headlines, ticker)

    parts = [("ప్రధాన వార్తలు", "నేటి ముఖ్యాంశాలు", script.get("intro", ""), None, "intro")]
    for s in items:
        parts.append(("బ్రేకింగ్ న్యూస్", s["headline"], s["script"], s.get("photo_keyword", ""), s.get("id", s["headline"])))
    parts.append(("ధన్యవాదాలు", "మరిన్ని వార్తల కోసం ఫాలో అవ్వండి", script.get("outro", ""), None, "outro"))

    segs, t = [], 0.0
    for i, (tag, head, text, kw, seed) in enumerate(parts):
        if not text.strip():
            continue
        audio = tts(text, os.path.join(WORK, f"voice_{i:02d}.mp3"))
        photo = story_photo(kw, seed) if kw else gradient_card(1600, 1000, now.strftime("%Y%m%d%H"), tag)
        seg, dur = render_segment(i, photo, anchor, head, tag, audio, ticker, t, stamp)
        segs.append(seg); t += dur
        print(f"segment {i}: {dur:.1f}s  {head}")

    final = os.path.join(OUT, f"bulletin_{now.strftime('%Y%m%d_%H%M')}.mp4")
    join(segs, final)
    print("VIDEO READY:", final, f"({t:.0f}s)")

    title = f"{headlines[0]} | {CHANNEL_NAME} ప్రధాన వార్తలు {now.strftime('%d-%m-%Y %I %p')}"
    desc = ("ఈ రోజు ప్రధాన వార్తలు:\n" + "\n".join("• " + h for h in headlines) +
            "\n\nThis bulletin is presented by an AI-generated anchor. Stories are summarised from "
            "public news reports" + (" (" + ", ".join(sorted({s['publisher'] for s in stories if s['publisher']})) + ")" if stories else "") +
            ".\n\n#TeluguNews #Telangana #Shorts")
    youtube_upload(final, title, desc)

    # remember what was used (only after a successful video)
    used = {i for s in stories for i in s.get("all_ids", [s["id"]])}
    json.dump((posted + sorted(used))[-2000:], open(POSTED_FILE, "w", encoding="utf-8"))


if __name__ == "__main__":
    main()
