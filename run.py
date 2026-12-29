"""Stream Recap Daily - picks yesterday's top Twitch clips, makes them 9:16 with
subtitles, hosts them, and schedules them on TikTok / YouTube Shorts / Instagram
through Buffer.

Run:  python run.py            (real run: posts to Buffer)
      python run.py --dry-run  (makes the clips only, posts nothing)
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"
WORK = ROOT / "work"
MEDIA = ROOT / "media_branch"
# CONFIG picks the settings file, so one codebase can run several pages
# (config.json = Stream Recap Daily, config_gta.json = the GTA 6 page).
CFG = json.loads((ROOT / os.environ.get("CONFIG", "config.json")).read_text())
MEDIA_BRANCH = CFG.get("media_branch", "media")
PREVIEW_BRANCH = CFG.get("preview_branch", "preview")

def _secret(name):
    # tolerate keys saved with a "Secret:" / "Name:" label or stray spaces pasted in
    v = os.environ.get(name, "").strip()
    v = re.sub(r"^(secret|name)\s*:\s*", "", v, flags=re.I).strip()
    return v.split()[-1] if v else v


TWITCH_ID = _secret("TWITCH_CLIENT_ID")
TWITCH_SECRET = _secret("TWITCH_CLIENT_SECRET")
BUFFER_KEY = _secret("BUFFER_API_KEY")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")

log_lines = []


def log(msg):
    print(msg, flush=True)
    log_lines.append(msg)


# ----------------------------------------------------------------- Twitch ---
def twitch_token():
    r = requests.post("https://id.twitch.tv/oauth2/token", data={
        "client_id": TWITCH_ID, "client_secret": TWITCH_SECRET,
        "grant_type": "client_credentials"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Twitch login failed ({r.status_code}): {r.text[:200]} "
                           f"[client id length {len(TWITCH_ID)}, secret length {len(TWITCH_SECRET)}]")
    return r.json()["access_token"]


def helix(token, path, params):
    for attempt in range(3):
        r = requests.get("https://api.twitch.tv/helix/" + path, params=params, headers={
            "Client-Id": TWITCH_ID, "Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code == 429:
            time.sleep(5)
            continue
        r.raise_for_status()
        return r.json().get("data", [])
    return []


def find_candidates(token, posted):
    now = dt.datetime.now(dt.timezone.utc)
    window = {"started_at": (now - dt.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "ended_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    langs = set(CFG["languages"])

    broadcaster_ids = set()
    clips = {}
    only = CFG.get("only_game_names")
    if only:
        # single-game page: only clips from these Twitch categories, nothing else
        gids = [g["id"] for g in helix(token, "games", [("name", n) for n in only])]
        log(f"Game-only mode: {only} -> category ids {gids}")
        for gid in gids:
            cursor = None
            for _ in range(3):  # up to 300 clips per game
                params = {"game_id": gid, "first": 100, **window}
                if cursor:
                    params["after"] = cursor
                r = requests.get("https://api.twitch.tv/helix/clips", params=params, headers={
                    "Client-Id": TWITCH_ID, "Authorization": f"Bearer {token}"}, timeout=30)
                if r.status_code != 200:
                    break
                body = r.json()
                for c in body.get("data", []):
                    clips[c["id"]] = c
                    broadcaster_ids.add(c["broadcaster_id"])
                cursor = (body.get("pagination") or {}).get("cursor")
                if not cursor:
                    break
    for s in ([] if only else helix(token, "streams", {"first": CFG["top_streams_to_scan"], "language": CFG["languages"][0]})):
        broadcaster_ids.add(s["user_id"])
    logins = [] if only else CFG.get("seed_streamers", []) + CFG.get("campaign_streamers", [])
    for i in range(0, len(logins), 100):
        for u in helix(token, "users", [("login", l) for l in logins[i:i + 100]]):
            broadcaster_ids.add(u["id"])

    for bid in ([] if only else list(broadcaster_ids)):
        for c in helix(token, "clips", {"broadcaster_id": bid, "first": 5, **window}):
            clips[c["id"]] = c
    game_ids = [] if only else [g["id"] for g in helix(token, "games/top", {"first": CFG["top_games_to_scan"]})]
    for gid in ([] if only else dict.fromkeys(CFG.get("always_scan_categories", []) + game_ids)):
        for c in helix(token, "clips", {"game_id": gid, "first": 50, **window}):
            clips[c["id"]] = c

    if CFG.get("kick_enabled") and not only:
        for k in kick_clips():
            clips[k["id"]] = k

    campaign = {s.lower() for s in CFG.get("campaign_streamers", [])}
    seeds = {s.lower() for s in CFG.get("seed_streamers", []) + CFG.get("kick_seed_streamers", [])}
    blocked = {s.lower() for s in CFG.get("blocked_streamers", [])}
    good = []
    for c in clips.values():
        name = c["broadcaster_name"].lower()
        if c["id"] in posted or name in blocked:
            continue
        if blocked_hit(c.get("title", "")) or (CFG.get("skip_mature") and c.get("mature")):
            continue
        if c.get("language") and c["language"].split("-")[0] not in langs:
            continue
        if not (CFG["min_seconds"] <= c["duration"] <= CFG["max_seconds"]):
            continue
        login = c["broadcaster_name"].lower().replace(" ", "")
        boost = 3 if (name in campaign or login in campaign) else 1
        if name in seeds or login in seeds:
            boost *= CFG.get("seed_boost", 1)
        if c.get("game_id") and c["game_id"] in CFG.get("skip_game_ids", []):
            continue  # another page owns this game (GTA 6 -> Vice City Clips), so no duplicates
        if looks_foreign(c.get("title", "")):
            continue  # non-English titles flopped on our pages
        # What did well so far: real moments with real titles. Junk titles and Kick did worst.
        words_ok = len([w for w in c.get("title", "").split() if sum(ch.isalpha() for ch in w) >= 2])
        boost *= CFG.get("titled_boost", 1.5) if words_ok >= 4 else (0.5 if words_ok < 2 else 1)
        if c.get("platform") == "Kick":
            boost *= CFG.get("kick_weight", 1)
        c["score"] = c["view_count"] * boost
        good.append(c)
    # Paid (campaign) clips go first; the rest of the day's slots are filled with top clips.
    for c in good:
        n = c["broadcaster_name"].lower()
        need = CFG.get("campaign_platform_only", {}).get(n.replace(" ", ""))
        c["paid"] = ((n in campaign or n.replace(" ", "") in campaign)
                     and c["view_count"] >= CFG.get("campaign_min_clip_views", 500)
                     and (not need or c.get("platform", "Twitch") == need))
    good.sort(key=lambda c: (c["paid"], c["score"]), reverse=True)

    picked, per = [], {}
    for c in good:
        b = c["broadcaster_id"]
        if per.get(b, 0) >= CFG["max_clips_per_streamer"]:
            continue
        per[b] = per.get(b, 0) + 1
        picked.append(c)
        if len(picked) >= CFG["clips_per_day"] + CFG.get("spare_clips", 2):  # spares if one fails/gets filtered
            break
    log(f"Scanned {len(clips)} clips from {len(broadcaster_ids)} streamers; {len(good)} usable.")
    return picked


# -------------------------------------------------------------------- Kick ---
KICK_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
                "Accept": "application/json"}


def kick_clips():
    """Top Kick clips of the day, shaped like Twitch clips. Never breaks the run."""
    urls = ["https://kick.com/api/v2/clips?sort=view&time=day"]
    urls += [f"https://kick.com/api/v2/channels/{s}/clips?sort=view&time=day"
             for s in CFG.get("kick_seed_streamers", [])]
    out, fails = {}, 0
    for u in urls:
        try:
            r = requests.get(u, headers=KICK_HEADERS, timeout=20)
            if r.status_code != 200:
                fails += 1
                continue
            for k in r.json().get("clips", []):
                ch = k.get("channel") or {}
                name = ch.get("username") or ch.get("slug") or "Kick streamer"
                src = k.get("video_url") or k.get("clip_url")
                if not src:
                    continue
                out[k["id"]] = {
                    "id": k["id"], "url": src, "title": k.get("title") or "",
                    "broadcaster_name": name, "broadcaster_id": "kick:" + (ch.get("slug") or name),
                    "view_count": int(k.get("view_count") or k.get("views") or 0),
                    "duration": float(k.get("duration") or 0), "language": "en",
                    "platform": "Kick", "mature": bool(k.get("is_mature")),
                }
        except Exception:
            fails += 1
    log(f"Kick: {len(out)} clips found ({fails} of {len(urls)} requests blocked/failed).")
    return list(out.values())


# ------------------------------------------------------------------- Safety ---
def blocked_hit(text):
    """First blocked word/phrase found in the text (config "blocked_words"), else ''."""
    t = " " + re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()) + " "
    for w in CFG.get("blocked_words", []):
        if f" {w.lower()} " in t or (len(w) > 5 and w.lower() in t):
            return w
    return ""


FOREIGN = {"la", "el", "los", "las", "que", "se", "de", "del", "por", "jaja", "jajaja", "jajajaja",
           "kkkk", "kkk", "não", "nao", "das", "und", "ist", "ich", "c'est", "est", "pas", "le"}


def looks_foreign(title):
    """Rough check for Spanish/Portuguese/German/French clip titles."""
    ws = re.findall(r"[a-zà-ÿ']+", (title or "").lower())
    if any(w.startswith("jaja") or w.startswith("kkkk") for w in ws):
        return True
    return len(ws) >= 3 and sum(w in FOREIGN for w in ws) >= 2


_nude = None
NUDE_CLASSES = {"FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED", "MALE_GENITALIA_EXPOSED",
                "BUTTOCKS_EXPOSED", "ANUS_EXPOSED"}


def has_nudity(path):
    """Looks at one frame per second; True if any frame shows nudity. If the checker
    can't load, it says so in the log and lets the clip through (keyword filters still apply)."""
    global _nude
    try:
        if _nude is None:
            from nudenet import NudeDetector
            _nude = NudeDetector()
        d = WORK / (Path(path).stem + "_frames")
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir()
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-vf", "fps=1,scale=640:-2",
                        str(d / "f%03d.jpg")], check=True, timeout=120)
        for f in sorted(d.glob("*.jpg")):
            for hit in _nude.detect(str(f)):
                if hit.get("class") in NUDE_CLASSES and hit.get("score", 0) >= CFG.get("nudity_min_score", 0.45):
                    return f"{hit['class']} at {f.stem[1:]}s"
        return ""
    except Exception as e:
        log(f"(nudity check unavailable: {e})")
        return ""


# ------------------------------------------------------------------ Editing ---
_whisper = None


def transcribe(path):
    global _whisper
    from faster_whisper import WhisperModel
    if _whisper is None:
        _whisper = WhisperModel("small.en", device="cpu", compute_type="int8")
    segs, _ = _whisper.transcribe(str(path), word_timestamps=True, vad_filter=True)
    words = []
    for s in segs:
        for w in (s.words or []):
            if w.word.strip():
                words.append((w.start, w.end, w.word.strip()))
    return words


def ass_time(t):
    t = max(t, 0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


# ------------------------------------------------------------- Hook text ---
HOOKS = [
    "{name} did NOT expect this",
    "Wait for the ending...",
    "{name} could not believe this",
    "Nobody saw this coming",
    "Chat went crazy after this",
    "Watch {name}'s reaction",
    "This is why we watch {name}",
    "Rate this moment 1-10",
]
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")


def hook_text(clip):
    """Short white line at the top of the video that makes people keep watching.
    Uses the clip's own title (viewers usually write a good one); falls back to a
    rotating template when the title is junk. No emoji (the video font can't draw them)."""
    name = clip["broadcaster_name"]
    t = _EMOJI.sub("", clip.get("title") or "")
    t = re.sub(r"(?<!\w)[#!@]\w+", "", t)            # hashtags, !commands, @mentions
    t = re.sub(r"\s+", " ", t).strip(" -|:,.")
    letters = sum(ch.isalpha() for ch in t)
    bad = ("*" in t or blocked_hit(t) or len(t) < 8 or len(t.split()) < 3 or letters < len(t) * 0.5
           or t.lower().replace(" ", "") == name.lower().replace(" ", ""))
    if bad:
        pick = int(re.sub(r"\D", "", str(clip["id"]))[-4:] or 0) if re.search(r"\d", str(clip["id"])) else len(clip["id"])
        t = HOOKS[pick % len(HOOKS)].format(name=name)
    if len(t) > 60:                                     # max about two lines, readable in one glance
        t = t[:60].rsplit(" ", 1)[0] + "..."
    return t


def build_ass(words, header, duration, path, overlay="", hook=""):
    lines = []
    chunk = []
    for w in words:
        if chunk and (len(chunk) >= 3 or w[0] - chunk[-1][1] > 0.6):
            lines.append(chunk)
            chunk = []
        chunk.append(w)
    if chunk:
        lines.append(chunk)

    ev = [f"Dialogue: 0,{ass_time(0)},{ass_time(duration)},Header,,0,0,0,,{ass_escape(header)}"]
    if hook:
        ev.append(f"Dialogue: 2,{ass_time(0)},{ass_time(duration)},Hook,,0,0,0,,{ass_escape(hook)}")
    if overlay:
        ev.append(f"Dialogue: 0,{ass_time(0)},{ass_time(duration)},Overlay,,0,0,0,,{ass_escape(overlay)}")
    for i, ch in enumerate(lines):
        start = ch[0][0]
        end = ch[-1][1]
        if i + 1 < len(lines):
            end = min(max(end, start + 0.4), lines[i + 1][0][0])
        text = ass_escape(" ".join(w[2] for w in ch)).upper()
        ev.append(f"Dialogue: 1,{ass_time(start)},{ass_time(end)},Cap,,0,0,0,,{text}")

    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
        "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Cap,Noto Sans,84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,8,60,60,1330,1\n"
        "Style: Header,Noto Sans,58,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,2,2,60,60,1300,1\n"
        "Style: Hook,Noto Sans,74,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,3,8,70,70,250,1\n"
        "Style: Overlay,Noto Sans,50,&H0000D7FF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,4,2,8,60,60,1500,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + "\n".join(ev) + "\n", encoding="utf-8")


def make_vertical(src, ass, dst, duration):
    vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
          "gblur=sigma=40,eq=brightness=-0.18[bg];"
          "[0:v]scale=1080:-2[fg];"
          f"[bg][fg]overlay=(W-w)/2:(H-h)/2,ass={ass}[v]")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
                    "-t", str(min(duration, CFG["max_seconds"])),
                    "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                    "-r", "30", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    str(dst)], check=True)


def produce(clip):
    cid = clip["id"]
    raw = WORK / f"{cid}.mp4"
    if clip.get("platform") == "Kick":
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-user_agent", KICK_HEADERS["User-Agent"],
                        "-i", clip["url"], "-c", "copy", str(raw)], check=True, timeout=300)
    else:
        subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "-f", "best[ext=mp4]/best",
                        "-o", str(raw), clip["url"]], check=True, timeout=300)
    if CFG.get("nudity_check"):
        hit = has_nudity(raw)
        if hit:
            raise RuntimeError(f"nudity on screen ({hit}) - not posting")
    words = transcribe(raw)
    said = blocked_hit(" ".join(w[2] for w in words))
    if said and CFG.get("check_transcript"):
        raise RuntimeError(f"blocked word said in clip ('{said}') - not posting")
    ass = WORK / f"{cid}.ass"
    key = clip["broadcaster_name"].lower().replace(" ", "")
    clip["hook"] = hook_text(clip) if CFG.get("hook_text", True) else ""
    build_ass(words, clip["broadcaster_name"], clip["duration"], ass,
              CFG.get("campaign_overlays", {}).get(key, "") if clip.get("paid") else "", clip["hook"])
    safe = re.sub(r"[^A-Za-z0-9_-]", "", cid)[:60]
    out = OUT / f"{dt.date.today():%Y%m%d}-{safe}.mp4"
    make_vertical(raw, ass, out, clip["duration"])
    clip["transcript"] = " ".join(w[2] for w in words)
    return out


# ------------------------------------------------------------------ Hosting ---
def load_media_branch():
    if MEDIA.exists():
        shutil.rmtree(MEDIA)
    url = f"https://x-access-token:{GH_TOKEN}@github.com/{REPO}.git"
    ok = subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", MEDIA_BRANCH, url, str(MEDIA)],
                        capture_output=True).returncode == 0
    if not ok:
        MEDIA.mkdir(parents=True)
    (MEDIA / "clips").mkdir(exist_ok=True)
    state = MEDIA / "posted.json"
    return json.loads(state.read_text()) if state.exists() else {}


def prune_clips(folder, today=None, keep_days=4):
    """Delete stored clips older than keep_days, going by the YYYYMMDD at the start of the name.
    (File times can't be used: git gives every file today's time when it downloads the branch.)
    Files without a date in the name are left alone."""
    cutoff = (today or dt.date.today()) - dt.timedelta(days=keep_days)
    removed = 0
    for f in Path(folder).glob("*.mp4"):
        m = re.match(r"(\d{8})-", f.name)
        try:
            made_on = dt.datetime.strptime(m.group(1), "%Y%m%d").date() if m else None
        except ValueError:
            made_on = None
        if made_on and made_on < cutoff:
            f.unlink()
            removed += 1
    return removed


def ran_today():
    """True if this page already scheduled its clips for today (Central time)."""
    f = MEDIA / "today.json"
    if not f.exists():
        return False
    today = dt.datetime.now(ZoneInfo(CFG["timezone"])).date().isoformat()
    return any(e.get("central_date") == today for e in json.loads(f.read_text()))


def publish_media(files, posted):
    log(f"Cleaned up {prune_clips(MEDIA / 'clips')} old stored clips.")
    for f in files:
        shutil.copy(f, MEDIA / "clips" / f.name)
    (MEDIA / "posted.json").write_text(json.dumps(posted, indent=1))
    shutil.rmtree(MEDIA / ".git", ignore_errors=True)
    g = lambda *a: subprocess.run(["git", "-C", str(MEDIA), *a], check=True, capture_output=True)
    g("init", "-q", "-b", MEDIA_BRANCH)
    g("config", "user.name", "streamrecap-bot")
    g("config", "user.email", "bot@users.noreply.github.com")
    g("add", "-A")
    g("commit", "-q", "-m", f"clips {dt.date.today()}")
    try:
        g("push", "-q", "--force", f"https://x-access-token:{GH_TOKEN}@github.com/{REPO}.git", MEDIA_BRANCH)
    except subprocess.CalledProcessError as e:
        why = (e.stderr or b"").decode(errors="replace").replace(GH_TOKEN or "\0", "***")
        raise RuntimeError(f"Upload to GitHub failed: {why[-800:]}") from None
    urls = {}
    for f in files:
        u = f"https://raw.githubusercontent.com/{REPO}/{MEDIA_BRANCH}/clips/{f.name}"
        for _ in range(30):
            if requests.head(u, timeout=20).status_code == 200:
                break
            time.sleep(10)
        urls[f.name] = u
    return urls


def push_preview(files):
    """Test runs: put the clips on a 'preview' branch so they can be reviewed."""
    d = ROOT / "preview_branch"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    for f in files:
        shutil.copy(f, d / f.name)
    g = lambda *a: subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)
    g("init", "-q", "-b", PREVIEW_BRANCH)
    g("config", "user.name", "streamrecap-bot")
    g("config", "user.email", "bot@users.noreply.github.com")
    g("add", "-A")
    g("commit", "-q", "-m", "test clips")
    g("push", "-q", "--force", f"https://x-access-token:{GH_TOKEN}@github.com/{REPO}.git", PREVIEW_BRANCH)
    log(f"Test clips saved to the '{PREVIEW_BRANCH}' branch.")


# ------------------------------------------------------------------- Buffer ---
def buffer_q(query, variables=None):
    r = requests.post("https://api.buffer.com", json={"query": query, "variables": variables or {}},
                      headers={"Authorization": f"Bearer {BUFFER_KEY}"}, timeout=60)
    data = r.json()
    if "errors" in data:
        raise RuntimeError(json.dumps(data["errors"])[:500])
    return data["data"]


def buffer_channels():
    orgs = buffer_q("query { account { organizations { id name } } }")["account"]["organizations"]
    chans = []
    for o in orgs:
        chans += buffer_q("query($o: OrganizationId!) { channels(input: {organizationId: $o}) "
                          "{ id name service isQueuePaused } }", {"o": o["id"]})["channels"]
    return chans


def my_channels():
    """Only the Buffer channels that belong to this page (several pages share one Buffer)."""
    want = {n.lower() for n in CFG.get("buffer_channel_names", [])}
    skip = {n.lower() for n in CFG.get("buffer_exclude_channel_names", [])}
    out = []
    for c in buffer_channels():
        if c["service"] not in ("tiktok", "youtube", "instagram"):
            continue
        n = (c.get("name") or "").lower()
        if (want and n not in want) or n in skip:
            continue
        out.append(c)
    return out


CREATE = """mutation($input: CreatePostInput!) { createPost(input: $input) {
  ... on PostActionSuccess { post { id dueAt } }
  ... on MutationError { message } } }"""


def schedule_times(n):
    tz = ZoneInfo(CFG["timezone"])
    now = dt.datetime.now(tz)
    times = []
    for i in range(n):
        hh, mm = map(int, CFG["post_times_central"][i % len(CFG["post_times_central"])].split(":"))
        t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if t < now + dt.timedelta(minutes=20):
            t = now + dt.timedelta(minutes=30 + 60 * i)
        times.append(t)
    # never put two posts closer than 75 minutes (happens when a run starts late in the day)
    times.sort()
    for i in range(1, len(times)):
        if times[i] - times[i - 1] < dt.timedelta(minutes=75):
            times[i] = times[i - 1] + dt.timedelta(minutes=75)
    return [t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") for t in times]


def post_clip(clip, url, due, chans):
    name = clip["broadcaster_name"]
    title = clip["title"].strip()
    words_t = clip.get("transcript", "").split()
    if (len(title) < 4 or (" " not in title and len(title) > 10)
            or sum(ch.isalpha() for ch in title) < len(title) * 0.5):
        # keyboard-mash clip titles ("rsetdryftgy...") make bad hooks; use the quote instead
        title = (f'"{" ".join(words_t[:8])}..."' if len(words_t) >= 4 else f"{name} lost it")
    tag = CFG.get("campaign_hashtags", {}).get(name.lower().replace(" ", ""), "")
    if clip.get("caption"):
        text = clip["caption"]
    else:
        text = f"{title} 😭\n\n🎥 {name} on {clip.get('platform', 'Twitch')}\n{CFG.get('hashtags', '')} #{clip.get('platform', 'Twitch').lower()} #{name.lower().replace(' ', '')} {tag}".rstrip()
    results = []
    for ch in chans:
        svc = ch["service"]
        meta = {}
        if svc == "youtube":
            meta = {"youtube": {"title": (clip.get("yt_title") or f"{title} | {name} #shorts")[:100], "privacy": "public",
                                "categoryId": "20", "madeForKids": False, "notifySubscribers": True}}
        elif svc == "instagram":
            meta = {"instagram": {"type": "reel", "shouldShareToFeed": True}}
        elif svc == "tiktok":
            meta = {"tiktok": {"title": title[:90]}}
        else:
            continue
        inp = {"channelId": ch["id"], "text": text, "schedulingType": "automatic",
               "mode": "customScheduled", "dueAt": due,
               "assets": [{"video": {"url": url, "metadata": {"thumbnailOffset": 1000}}}],
               "metadata": meta}
        try:
            res = buffer_q(CREATE, {"input": inp})["createPost"]
            ok = "post" in res
            results.append(f"{svc}: {'scheduled ' + due if ok else 'ERROR ' + res.get('message', '')}")
        except Exception as e:  # keep going for the other platforms
            results.append(f"{svc}: ERROR {e}")
    return results


def post_batch(folder):
    """batch.json: [{"file": "a.mp4", "caption": "...", "yt_title": "...", "due_central": "2026-11-12 11:00"}]"""
    items = json.loads((folder / "batch.json").read_text())
    chans = my_channels()
    posted = load_media_branch()
    files = [folder / it["file"] for it in items]
    urls = publish_media(files, posted)
    tz = ZoneInfo(CFG["timezone"])
    for it, f in zip(items, files):
        due = dt.datetime.strptime(it["due_central"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        due = due.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        clip = {"title": it.get("yt_title", ""), "broadcaster_name": it.get("streamer", "IShowSpeed"),
                "caption": it["caption"], "yt_title": it.get("yt_title")}
        log(f"{f.name}: " + "; ".join(post_clip(clip, urls[f.name], due, chans)))
    step = os.environ.get("GITHUB_STEP_SUMMARY")
    if step:
        Path(step).write_text("## Batch\n\n" + "\n".join("- " + l for l in log_lines))


# --------------------------------------------------------------------- Main ---
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--batch", help="post a hand-made batch: folder with batch.json + mp4 files")
    ap.add_argument("--once-a-day", action="store_true", help="stop if today's clips were already scheduled")
    args = ap.parse_args()
    if args.batch:
        return post_batch(Path(args.batch))
    if not CFG.get("live", False):
        args.dry_run = True  # posting switched off in config.json
    if not BUFFER_KEY:
        log("No Buffer key saved yet - running in test mode (nothing posted).")
        args.dry_run = True
    OUT.mkdir(exist_ok=True)
    WORK.mkdir(exist_ok=True)

    chans = []
    try:
        chans = my_channels()
        log("Buffer channels: " + ", ".join(f"{c['service']}={c['name']}" for c in chans))
    except Exception as e:
        log(f"Buffer check FAILED: {e} [key length {len(BUFFER_KEY)}]")
        if not args.dry_run:
            raise

    posted = {} if args.dry_run else load_media_branch()
    if args.once_a_day and not args.dry_run and ran_today():
        log("Today's clips are already scheduled - nothing to do.")
        return
    token = twitch_token()
    log("Twitch login OK")
    picks = find_candidates(token, posted)

    made = []
    for clip in picks:
        if len(made) >= CFG["clips_per_day"]:
            break
        try:
            f = produce(clip)
            made.append((clip, f))
            log(f"Made{' (CAMPAIGN)' if clip.get('paid') else ''}: {clip['broadcaster_name']} - {clip['title']} ({clip['view_count']} views) -> {f.name}")
        except Exception as e:
            log(f"Skipped {clip['id']}: {e}")

    summary = [{"streamer": c["broadcaster_name"], "title": c["title"], "hook": c.get("hook", ""), "views": c["view_count"],
                "twitch_url": c["url"], "file": f.name, "transcript": c.get("transcript", "")}
               for c, f in made]
    if args.dry_run and made and GH_TOKEN:
        (OUT / "summary.json").write_text(json.dumps({"log": log_lines, "clips": summary}, indent=1))
        push_preview([f for _, f in made] + [OUT / "summary.json"])

    if not args.dry_run and made:
        for c, _ in made:
            posted[c["id"]] = dt.date.today().isoformat()
        today = [{"streamer": c["broadcaster_name"], "paid": bool(c.get("paid")), "title": c["title"],
                  "platform": c.get("platform", "Twitch"), "date": dt.date.today().isoformat(),
                  "central_date": dt.datetime.now(ZoneInfo(CFG["timezone"])).date().isoformat()} for c, _ in made]
        (MEDIA / "today.json").write_text(json.dumps(today, indent=1))
        urls = publish_media([f for _, f in made], posted)
        # paid clips get the LAST slots of the day (evening), so the 30-minute submit window is easy
        order = sorted(range(len(made)), key=lambda i: made[i][0].get("paid", False))
        times = sorted(schedule_times(len(made)))
        slot = {idx: times[pos] for pos, idx in enumerate(order)}
        for i, ((c, f), s) in enumerate(zip(made, summary)):
            due = slot[i]
            s["posts"] = post_clip(c, urls[f.name], due, chans)
            s["paid"] = bool(c.get("paid"))
            log(f"{c['broadcaster_name']}: " + "; ".join(s["posts"]))

    (OUT / "summary.json").write_text(json.dumps({"log": log_lines, "clips": summary}, indent=1))
    step = os.environ.get("GITHUB_STEP_SUMMARY")
    if step:
        Path(step).write_text(f"## {CFG.get('page_name', 'Stream Recap Daily')}\n\n" + "\n".join("- " + l for l in log_lines))
    if not made:
        sys.exit("No clips were made today.")


if __name__ == "__main__":
    main()
