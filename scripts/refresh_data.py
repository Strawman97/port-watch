#!/usr/bin/env python3
"""Refresh Port Watch's shared data files. Runs in GitHub Actions (see .github/workflows/refresh-data.yml).

- data/covers.json  SteamGridDB covers for games without libretro box art (needs the SGDB_API_KEY secret)
- data/itch.json    the latest devlog posts of projects hosted on itch.io
- data/status.json  every tracked GitHub/GitLab project's latest release, activity, README features and platforms,
                    so visitors can check for updates without their own GitHub token (uses the workflow's GITHUB_TOKEN)

Only the Python standard library is used. Files are rewritten only when their contents change,
so runs with nothing new make no commit.
"""
import datetime, difflib, json, os, re, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pw_analysis as A

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
INDEX = os.path.join(ROOT, "index.html")
SGDB_BASE = os.environ.get("SGDB_BASE", "https://www.steamgriddb.com/api/v2")
AWESOME_URL = os.environ.get("PW_AWESOME_URL", "https://raw.githubusercontent.com/SubmitGame/awesome-decomp-games/main/data/games.json")
ITCH_BASE = os.environ.get("PW_ITCH_BASE", "https://{user}.itch.io")   # overridable for local testing only
MAX_LOOKUPS = int(os.environ.get("PW_MAX_LOOKUPS", "250"))              # SteamGridDB lookups per run
RETRY_MISSES_DAYS = 14
UA = "port-watch-refresh/1.0 (+https://github.com)"
NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

# ---------------------------------------------------------------- helpers
def log(*a): print(*a, flush=True)

def http_get(url, headers=None, tries=3):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise
            if e.code == 404:
                return None
            if e.code == 429 and attempt < tries - 1:
                # never wait long: a big Retry-After (GitLab sends minutes to an hour) used to stall the whole run
                try:
                    wait = int(e.headers.get("Retry-After", "10"))
                except ValueError:
                    wait = 10
                time.sleep(min(max(wait, 1), 20))
                continue
            if e.code == 429:
                raise
            if attempt == tries - 1:
                raise
        except urllib.error.URLError:
            if attempt == tries - 1:
                raise
        time.sleep(2 * (attempt + 1))
    return None

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default

def write_json_if_changed(path, obj, compare_without=("generated",)):
    old = load_json(path, None)
    strip = lambda o: {k: v for k, v in (o or {}).items() if k not in compare_without} if isinstance(o, dict) else o
    if old is not None and strip(old) == strip(obj):
        log(f"  {os.path.relpath(path, ROOT)}: unchanged")
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    log(f"  {os.path.relpath(path, ROOT)}: updated")
    return True

def norm(t):
    t = "".join(c for c in unicodedata.normalize("NFKD", t or "") if not unicodedata.combining(c)).lower().replace("&", " and ")
    t = re.sub(r"[’'`]", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return re.sub(r"^the ", "", t)

ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}
def numbers(t): return sorted(ROMAN.get(w, w) for w in t.split() if w.isdigit() or w in ROMAN)

def strip_parens(t):
    prev = None
    while prev != t:
        prev, t = t, re.sub(r"\s*\((?!\d{4}\))[^()]*\)\s*$", "", t).strip()
    return t
SUFFIX = re.compile(r"[\s-]+(re-?compiled|recomp|recompilation|static recomp|pc port|native port|port|pc|decomp|decompilation|native|hd remaster|android|enhanced)$", re.I)
def cover_title(t):
    t = strip_parens(t or "")
    prev = None
    while prev != t:
        prev, t = t, SUFFIX.sub("", t).strip()
    return t

# ---------------------------------------------------------------- what Port Watch tracks
def seed_projects():
    html = open(INDEX, encoding="utf-8").read()
    m = re.search(r"const SEED = (\[.*?\]);\nconst BUILT", html, re.S)
    if not m:
        sys.exit("Couldn't find Port Watch's built-in list in index.html.")
    return json.loads(m.group(1).replace("<\\/", "</"))

AW_PLAT = {"PC Engine": "PC Engine", "TurboGrafx-16": "PC Engine", "PC Engine CD": "PC Engine", "switch2": "Switch 2", "Switch 2": "Switch 2", "N64": "N64", "N64 / GameCube": "N64", "Xbox 360": "Xbox 360", "xbox360": "Xbox 360", "PS1": "PS1", "ps": "PS1", "GameCube": "GameCube",
           "GBA": "GBA", "PS2": "PS2", "NES": "NES", "Wii": "Wii", "DS": "DS", "SNES": "SNES", "Game Boy Color": "Game Boy Color", "Game Boy": "Game Boy",
           "Genesis": "Mega Drive", "Xbox": "Xbox (original)", "og xbox": "Xbox (original)", "Switch": "Switch", "Wii U": "Wii U", "PS3": "PS3", "PS4": "PS4", "PS5": "PS5", "ps5": "PS5",
           "Arcade": "Arcade", "3DS": "3DS", "Dreamcast": "Dreamcast", "PSP": "PSP", "32X": "32X", "Virtual Boy": "Virtual Boy", "Game Gear": "Game Gear",
           "Saturn": "Saturn", "Master System": "Master System"}
AW_PLAT_FIX = {"supermedo/bloodborne_pc": "PS4", "chasem-dev/sms-launcher": "GameCube", "wurlyfox/c1": "PS1", "999sian/melee-pc": "GameCube"}

# kept in step with isEmulator() in index.html
EMU_REPOS = {"hrydgard/ppsspp", "flyinghead/flycast", "cemu-project/cemu", "melonds-emu/melonds", "azahar-emu/azahar", "tasemulators/bizhawk", "swordfish90/lemuroid",
             "pcsx2/pcsx2", "stenzek/duckstation", "xenia-manager/xenia-manager", "xenia-project/xenia", "xenia-canary/xenia-canary", "jay-day/rmg-k", "rosalie241/rmg",
             "2006-scape/2006scape", "dolphin-emu/dolphin", "rpcs3/rpcs3", "ryujinx/ryujinx", "citra-emu/citra", "mupen64plus/mupen64plus-core", "libretro/retroarch",
             "mednafen/mednafen", "mamedev/mame", "vita3k/vita3k", "shadps4-emu/shadps4", "xemu-project/xemu", "cxbx-reloaded/cxbx-reloaded", "ares-emulator/ares",
             "simple64/simple64", "flathub/org.ppsspp.ppsspp", "xlenore/pscoverdl"}

# Fan games (original games made by fans, GB Studio games, homebrew) aren't ports of retail games. "Fan-made recompilation of X"
# is a fan project of a real game and stays; "Lua mods and fan games" describes features and stays. Kept in sync with isFanGame in index.html.
FAN_RE = re.compile(r"\b(?:a|an|this|is)\s+(?:[\w.'-]+\s+){0,4}fan[- ]?game\b|\bfan[- ]?games?\s+(?:in|for|of|by|made|using)\b|\bfan (?:browser )?game\)"
                    r"|\bbased on [\w\s'-]{0,40}fan[- ]?games\b|\bhomebrew\s+(?:game|title|decomp\w*)\b|\bgb\s*studio\b", re.I)

def is_fan_game(title, desc):
    return bool(FAN_RE.search(" ".join([str(title or ""), str(desc or "")])))

def is_emulator(title, repo, desc):
    if (repo or "").lower() in EMU_REPOS:
        return True
    d, t = desc or "", title or ""
    if re.match(r"\s*(a |small |simple )?(tool|utility|script)s? (to|for|that)\b", d, re.I):
        return True                       # "Small tool to download PS1/PS2 covers"
    if re.search(r"emulat", t, re.I):
        return False                      # a game named "... Emulator" (LSD: Dream Emulator)
    if re.search(r"\b(no|without|not an?|instead of an?|zero|never)\b[^.;:!?]{0,40}\bemulat", d, re.I):
        return False                      # "no emulator", "no Wine or emulator"
    return bool(re.search(r"\bemulat(or|ion)\b", d, re.I)) and not re.search(r"\b(recompil|decompil|native (pc )?port|source port|pc port|port of|ported)", re.sub(r"(?i)\bemulat\w*", "", d), re.I)

def awesome_projects():
    try:
        d = json.loads(http_get(AWESOME_URL) or b"{}")
    except Exception as e:
        log(f"  Awesome Decomp Games couldn't be read ({e}); using the built-in list only")
        return []
    out = []
    for g in d.get("games", []):
        if is_emulator(g.get("title"), g.get("repo"), g.get("description")):
            continue                      # emulators and front ends are not ports
        if is_fan_game(g.get("title"), g.get("description")):
            continue                      # nor are fan games
        t = {"static-recomp": "Recompilation", "source-port": "Decompilation"}.get(g.get("type"))
        if g.get("type") == "decompilation" and g.get("release"):
            t = "Decompilation"
        if not t or not g.get("repo"):
            continue
        k = ("gitlab.com/" if "gitlab.com" in (g.get("url") or "") else "") + g["repo"].lower()
        p = AW_PLAT_FIX.get(k) or AW_PLAT.get(g.get("platform"))
        if p:
            out.append({"k": k, "id": "aw:" + k, "g": g.get("title") or "", "p": p, "t": t, "d": g.get("description") or ""})
    return out

# ---------------------------------------------------------------- SteamGridDB covers
# Years each console's games came out, used to pick between same-named games ("FIFA Street" 2005 vs 2012).
PLATFORM_ERA = {"PS1": (1994, 2006), "PS2": (2000, 2013), "PS3": (2006, 2017), "PS4": (2013, 2023), "PS5": (2020, 2030), "PSP": (2004, 2014), "PS Vita": (2011, 2019),
                "Xbox (original)": (2001, 2008), "Xbox 360": (2005, 2016), "XBLA (Xbox 360)": (2004, 2016), "Xbox One": (2013, 2022),
                "NES": (1983, 1995), "SNES": (1990, 1999), "N64": (1996, 2002), "GameCube": (2001, 2007), "Wii": (2006, 2014), "Wii U": (2012, 2017),
                "Switch": (2017, 2030), "Switch 2": (2025, 2035), "PC Engine": (1987, 1999), "Game Boy": (1989, 2001), "Game Boy Color": (1998, 2003), "GBA": (2001, 2008), "DS": (2004, 2014),
                "3DS": (2011, 2020), "Mega Drive": (1988, 1998), "32X": (1994, 1996), "Saturn": (1994, 2000), "Dreamcast": (1998, 2002),
                "Master System": (1985, 1996), "Game Gear": (1990, 1997), "Virtual Boy": (1995, 1996), "Mobile": (2008, 2030)}
EXTRA_WORDS = re.compile(r"\b(mini|demake|hack|remake|remaster(ed)?|reloaded|fan ?made|deluxe|hd|definitive|collection|anniversary|redux|3d|online|portable)\b", re.I)

ORDINALS = {"1st": "first", "2nd": "second", "3rd": "third", "4th": "fourth", "5th": "fifth", "6th": "sixth", "7th": "seventh", "8th": "eighth", "9th": "ninth"}

def vnorm(t):
    """norm() without a trailing "version", with ordinals spelt out: "Pokémon Emerald" matches "Pokémon Emerald Version",
    "3rd Strike" matches "Third Strike"."""
    n = re.sub(r" version$", "", norm(t))
    return re.sub(r"\b(\d(?:st|nd|rd|th))\b", lambda m: ORDINALS.get(m.group(1), m.group(1)), n)

POSSESSIVE = re.compile(r"^(?:[A-Z][\w.]*\s){0,2}[A-Z][\w.]*['’]s\s+")   # "Sid Meier's ", "Tom Clancy's ", "Peter Jackson's "

def bare_title(t):
    return re.sub(r"\s+", " ", re.sub(r"\s*\([^)]*\)", " ", t or "")).strip()

def title_year(t):
    m = re.search(r"\((?:[^)]*\D)?((?:19|20)\d\d)\)", t or "")
    return int(m.group(1)) if m else None

def pick_match(title, cands, name_of, year_of, platform, threshold=0.88):
    """Best candidate for a title: names compared without brackets; a year in the title, or else the console's era,
    chooses between same-named games; extra words such as "mini" or "remake" count against a candidate."""
    q = vnorm(bare_title(title)); want = title_year(title); era = PLATFORM_ERA.get(platform)
    q_extra = {m.group(0).lower() for m in EXTRA_WORDS.finditer(bare_title(title))}
    best = None
    for c in cands or []:
        raw = name_of(c) or ""
        n = vnorm(bare_title(raw))
        score = 1.0 if n == q else difflib.SequenceMatcher(None, q, n).ratio()
        for side_raw, other in ((raw, q), (title, n)):     # "Sid Meier's Civilization Revolution" vs "Civilization Revolution"
            stripped = vnorm(bare_title(POSSESSIVE.sub("", side_raw)))
            if stripped and stripped != vnorm(bare_title(side_raw)):
                score = max(score, (1.0 if stripped == other else difflib.SequenceMatcher(None, stripped, other).ratio()) - 0.03)
        for longer, shorter in ((n, q), (q, n)):        # extra leading words on one side
            if len(shorter.split()) >= 3 and longer.endswith(" " + shorter) and len(longer.split()) - len(shorter.split()) <= 3:
                score = max(score, 0.93)
        if numbers(q) != numbers(n):
            score -= 0.3
        if {m.group(0).lower() for m in EXTRA_WORDS.finditer(bare_title(raw))} - q_extra:
            score -= 0.2
        y = year_of(c) or title_year(raw)
        rank = score
        if want and y:
            rank += 0.2 if abs(y - want) <= 1 else -0.25
        elif era and y:
            rank += 0.05 if era[0] <= y <= era[1] else -0.15
        if score >= threshold and (best is None or rank > best[0]):
            best = (rank, score, c)
    return (best[1], best[2]) if best else None

def ts_year(v):
    try:
        return datetime.datetime.fromtimestamp(int(v), datetime.timezone.utc).year if v else None
    except (ValueError, OSError, OverflowError):
        return None

def sgdb_lookup(title, key, platform=""):
    res = http_get(SGDB_BASE + "/search/autocomplete/" + urllib.parse.quote(bare_title(title), safe=""), {"Authorization": "Bearer " + key})
    hits = (json.loads(res).get("data") if res else None) or []
    best = pick_match(title, hits, lambda h: h.get("name"), lambda h: ts_year(h.get("release_date")), platform)
    if not best:
        return None
    score, hit = best
    time.sleep(0.25)
    res = http_get(f"{SGDB_BASE}/grids/game/{hit['id']}?dimensions=600x900,342x482,660x930&types=static&nsfw=false&humor=false&epilepsy=false",
                   {"Authorization": "Bearer " + key})
    imgs = (json.loads(res).get("data") if res else None) or []
    if not imgs:
        return None
    return {"url": imgs[0].get("url"), "thumb": imgs[0].get("thumb"), "name": hit.get("name"), "match": round(score, 3), "rev": 2}

def load_overrides():
    """Shared fixes from overrides.json in the repository root (title, cover, platform, type, pcRelease, runsOn, hide)."""
    return (load_json(os.path.join(ROOT, "overrides.json"), {}) or {}).get("projects") or {}

def games_of(p, fix):
    """Other games a project covers: [{title, platform}] from a shared fix or the added entry."""
    raw = fix.get("games") if fix.get("games") is not None else p.get("games")
    out = []
    for e in raw or []:
        if isinstance(e, dict):
            t, pl = str(e.get("title") or "").strip(), str(e.get("platform") or "").strip()
        else:
            t, _, pl = str(e).partition("|")
            t, pl = t.strip(), pl.strip()
        if t:
            out.append({"title": t, "platform": pl or p.get("p") or ""})
    return out

def with_games(projects, overrides):
    """Each extra game becomes its own entry (key k#title) so it gets a cover and screenshots."""
    out = list(projects)
    for p in projects:
        key = p.get("k") or p["id"]
        fix = overrides.get(key) or overrides.get(p["id"]) or {}
        if fix.get("hide"):
            continue
        for g in games_of(p, fix):
            gk = f"{key}#{norm(g['title'])}"
            out.append({"k": gk, "id": gk, "g": g["title"], "p": g["platform"], "ghost": True})
    return out

def load_added():
    """Projects the maintainer added for everyone (the "added" section of overrides.json)."""
    out = []
    for key, e in ((load_json(os.path.join(ROOT, "overrides.json"), {}) or {}).get("added") or {}).items():
        if not isinstance(e, dict) or key.startswith("link:"):
            continue                      # links that aren't GitHub, GitLab or itch.io can't be checked
        k = key.lower()
        out.append({"k": k, "id": "shared:" + k, "g": e.get("title") or k.split("/")[-1], "p": e.get("platform") or "Unknown",
                    "cover": e.get("cover") or "", "games": e.get("games") or []})
    return out

MAX_ART = int(os.environ.get("PW_MAX_ART", "200"))                       # games per run that get hero/logo/icon art looked up

def sgdb_first(kind, game_id, key, query=""):
    """First image of one kind (heroes, logos, icons, grids) for a SteamGridDB game, or ""."""
    res = http_get(f"{SGDB_BASE}/{kind}/game/{game_id}?types=static&nsfw=false&humor=false&epilepsy=false{query}", {"Authorization": "Bearer " + key})
    imgs = (json.loads(res).get("data") if res else None) or []
    time.sleep(0.2)
    return (imgs[0].get("url") or "") if imgs else ""

def refresh_art(projects, overrides):
    """data/art.json: SteamGridDB hero, logo, icon and wide capsule per game, for Port Launcher's Big Picture mode and
    its Steam shortcuts. Separate from covers.json so the page's covers are untouched. A few hundred games per run."""
    key = os.environ.get("SGDB_API_KEY", "").strip()
    path = os.path.join(DATA, "art.json")
    data = load_json(path, {"format": "port-watch-art", "version": 1, "art": {}, "misses": {}})
    art, misses = data.setdefault("art", {}), data.setdefault("misses", {})
    if not key:
        log("  SGDB_API_KEY isn't set; skipping art")
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    todo, seen = [], set()
    for p in projects:
        ck = p.get("k") or p["id"]
        fix = overrides.get(ck) or overrides.get(p["id"]) or {}
        if fix.get("hide") or ck in seen:
            continue
        seen.add(ck)
        title = cover_title(fix["title"]) if fix.get("title") else cover_title(p.get("g", ""))
        if not title:
            continue
        if ck in art and art[ck].get("title") == title:
            continue
        miss = misses.get(ck) or {}
        if miss.get("title") == title and miss.get("at") and (now - datetime.datetime.fromisoformat(miss["at"].replace("Z", "+00:00"))).days < 30:
            continue
        todo.append((ck, title, fix.get("platform") or p.get("p") or ""))
    log(f"  {len(todo)} games need hero, logo and icon art (max {MAX_ART} this run)")
    for ck, title, plat in todo[:MAX_ART]:
        try:
            res = http_get(SGDB_BASE + "/search/autocomplete/" + urllib.parse.quote(bare_title(title), safe=""), {"Authorization": "Bearer " + key})
            hits = (json.loads(res).get("data") if res else None) or []
            best = pick_match(title, hits, lambda h: h.get("name"), lambda h: ts_year(h.get("release_date")), plat)
            time.sleep(0.2)
            if not best:
                art.pop(ck, None)
                misses[ck] = {"at": NOW, "title": title}
                continue
            gid = best[1]["id"]
            found = {"hero": sgdb_first("heroes", gid, key), "logo": sgdb_first("logos", gid, key), "icon": sgdb_first("icons", gid, key),
                     "wide": sgdb_first("grids", gid, key, "&dimensions=460x215,920x430"),
                     "capsule": sgdb_first("grids", gid, key, "&dimensions=600x900")}
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log("  SteamGridDB rejected the API key (401); stopping art lookups")
                break
            log(f"  {title}: SteamGridDB error {e.code}")
            continue
        except Exception as e:
            log(f"  {title}: {e}")
            continue
        art[ck] = {"sgdb": gid, "name": best[1].get("name"), "match": round(best[0], 3), "title": title, "added": NOW, **{k: v for k, v in found.items() if v}}
        misses.pop(ck, None)
    data["generated"] = NOW
    changed = write_json_if_changed(path, data)
    log(f"  art.json: {len(art)} games with art, {len(misses)} not on SteamGridDB")
    return changed


def refresh_covers(projects, overrides):
    key = os.environ.get("SGDB_API_KEY", "").strip()
    path = os.path.join(DATA, "covers.json")
    data = load_json(path, {"format": "port-watch-covers", "version": 1, "covers": {}, "misses": {}})
    covers, misses = data.setdefault("covers", {}), data.setdefault("misses", {})
    if not key:
        log("  SGDB_API_KEY isn't set; skipping covers")
        return False
    todo, seen = [], set()
    for p in projects:
        ck = p.get("k") or p["id"]
        fix = overrides.get(ck) or overrides.get(p["id"]) or {}
        if fix.get("hide") or fix.get("cover"):
            covers.pop(ck, None)          # hidden, or the maintainer pinned a cover: nothing to look up
            continue
        fixed_title = cover_title(fix["title"]) if fix.get("title") else ""
        if p.get("cv") and not fixed_title:
            continue                      # already has libretro box art
        if ck in seen:
            continue
        seen.add(ck)
        plat = fix.get("platform") or p.get("p") or ""
        if ck in covers:
            if fixed_title and covers[ck].get("title") != fixed_title:
                covers.pop(ck, None)      # the title was corrected: look the cover up again
                misses.pop(ck, None)
            elif covers[ck].get("rev") == 2:
                continue
            else:
                todo.append((ck, covers[ck].get("title") or cover_title(p.get("g", "")), plat))   # matched by the older rules: check once more
                continue
        title = fixed_title or cover_title(p.get("g", ""))
        miss = misses.get(ck)                # {"at", "title"} (older runs kept only the date)
        miss_at, miss_title = (miss.get("at"), miss.get("title")) if isinstance(miss, dict) else (miss, None)
        if miss_at and (datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(miss_at.replace("Z", "+00:00"))).days < RETRY_MISSES_DAYS \
                and not (fixed_title and miss_title != fixed_title):   # a corrected title is looked up again straight away
            continue
        if title:
            todo.append((ck, title, plat))
    log(f"  {len(todo)} games need a cover lookup (max {MAX_LOOKUPS} this run)")
    for ck, title, plat in todo[:MAX_LOOKUPS]:
        old = covers.get(ck)
        try:
            hit = sgdb_lookup(title, key, plat)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log("  SteamGridDB rejected the API key (401); stopping cover lookups")
                break
            log(f"  {title}: SteamGridDB error {e.code}")
            continue
        except Exception as e:
            log(f"  {title}: {e}")
            continue
        if hit and hit.get("url"):
            covers[ck] = {**hit, "title": title, "added": NOW}
            misses.pop(ck, None)
            if not old or old.get("url") != hit["url"]:
                log(f"  + {title} -> {hit['name']} ({hit['match']})")
        elif old and old.get("match", 0) >= 0.95 and not EXTRA_WORDS.search(old.get("name") or ""):
            covers[ck] = {**old, "rev": 2}  # the new rules found nothing better: keep a confident older match
        else:
            covers.pop(ck, None)
            misses[ck] = {"at": NOW, "title": title}
        time.sleep(0.25)
    data["generated"] = NOW
    return write_json_if_changed(path, data)

# ---------------------------------------------------------------- itch.io devlogs
def refresh_itch(projects):
    path = os.path.join(DATA, "itch.json")
    data = load_json(path, {"format": "port-watch-itch", "version": 1, "feeds": {}})
    feeds = data.setdefault("feeds", {})
    for p in projects:
        k = p.get("k") or ""
        if not k.startswith("itch.io/"):
            continue
        _, user, game = k.split("/", 2)
        url = ITCH_BASE.format(user=user) + f"/{game}/devlog.rss"
        try:
            raw = http_get(url)
            if not raw:
                raise ValueError("no feed")
            root = ET.fromstring(raw)
            items = []
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                try:
                    pub = datetime.datetime.strptime(pub, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                except ValueError:
                    pass
                items.append({"t": title, "d": pub, "u": (it.findtext("link") or "").strip()})
            items = items[:10]
            if items != (feeds.get(k) or {}).get("items"):
                feeds[k] = {"items": items, "fetched": NOW}
                log(f"  {k}: {len(items)} posts, newest: {items[0]['t'] if items else '-'}")
            else:
                log(f"  {k}: no new posts")
        except Exception as e:
            log(f"  {k}: couldn't read the devlog ({e}); keeping the previous copy")
    data["generated"] = NOW
    return write_json_if_changed(path, data)

# ---------------------------------------------------------------- shared update checks
GQL_URL = os.environ.get("PW_GQL_URL", "https://api.github.com/graphql")
GITLAB_API = os.environ.get("PW_GITLAB_API", "https://gitlab.com/api/v4")
# READMEs read per run, and the time (seconds since the run started) after which no more are started. A backlog
# (after a change to the README analysis, or many new projects at once) then clears over a few runs instead of
# pushing the job past its time limit, which used to lose the whole run's work.
README_MAX = 150
README_DEADLINE = 26 * 60
RUN_START = time.time()
README_NAMES = ["README.md", "readme.md", "Readme.md", "README.MD", "README", "README.markdown", "README.rst", "README.txt"]
RELEASE_FIELDS = "tagName publishedAt createdAt isPrerelease url releaseAssets(first: 40) { nodes { name } }"


def gql(query, token):
    body = json.dumps({"query": query}).encode()
    req = urllib.request.Request(GQL_URL, data=body, headers={"Authorization": "bearer " + token, "Content-Type": "application/json", "User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise


def not_found_aliases(resp):
    return {e["path"][0] for e in (resp.get("errors") or []) if e.get("type") == "NOT_FOUND" and e.get("path")}


def repo_ref(k):
    owner, name = k.split("/", 1)
    return "repository(owner: %s, name: %s)" % (json.dumps(owner), json.dumps(name))


def meta_batch(keys, token):
    parts = ["r%d: %s { nameWithOwner pushedAt stargazerCount isArchived description diskUsage createdAt primaryLanguage { name } "
             "firstRel: releases(first: 1, orderBy: {field: CREATED_AT, direction: ASC}) { nodes { publishedAt createdAt } } "
             "releases(first: 1, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { %s } } }" % (i, repo_ref(k), RELEASE_FIELDS)
             for i, k in enumerate(keys)]
    resp = gql("query {\n" + "\n".join(parts) + "\n}", token)
    data, missing = resp.get("data") or {}, not_found_aliases(resp)
    out = {}
    for i, k in enumerate(keys):
        a = "r%d" % i
        if a in missing:
            out[k] = {"notFound": True}
            continue
        r = data.get(a)
        if not r:
            continue                      # some other error: keep the previous entry
        rel = ((r.get("releases") or {}).get("nodes") or [None])[0]
        e = {"repo": {"pushed": r.get("pushedAt"), "stars": r.get("stargazerCount"), "archived": bool(r.get("isArchived")),
                      "full": r.get("nameWithOwner"), "desc": r.get("description") or "", "size": r.get("diskUsage"),
                      "lang": (r.get("primaryLanguage") or {}).get("name"), "created": r.get("createdAt"),
                      "firstRelease": ((((r.get("firstRel") or {}).get("nodes") or [None])[0]) or {}).get("publishedAt")
                                      or ((((r.get("firstRel") or {}).get("nodes") or [None])[0]) or {}).get("createdAt")}}
        if rel:
            e["release"] = {"tag": rel.get("tagName"), "date": rel.get("publishedAt") or rel.get("createdAt"),
                            "pre": bool(rel.get("isPrerelease")), "url": rel.get("url")}
            e["assetOs"] = A.os_from_assets([n["name"] for n in ((rel.get("releaseAssets") or {}).get("nodes") or [])])
        else:
            e["noRelease"] = True
        out[k] = e
    return out


class _Slow(Exception):
    pass

def _alarm(*_):
    raise _Slow()

def guarded(fn, text, *args, default=None, secs=10):
    """Run one README check with a size cap and a time limit, so one odd README can't stall the whole run."""
    import signal
    text = text[:300000]
    old = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(secs)
    try:
        return fn(text, *args)
    except _Slow:
        log("    a README took over %ds for %s; skipped" % (secs, fn.__name__))
        return default
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)

def readme_batch(keys, token, full_names=None):
    full_names = full_names or {}
    parts = []
    for i, k in enumerate(keys):
        files = " ".join('f%d: object(expression: %s) { ... on Blob { text } }' % (j, json.dumps("HEAD:" + n)) for j, n in enumerate(README_NAMES))
        man = ('m0: object(expression: "HEAD:.recomp.json") { ... on Blob { text } } '
               'm1: object(expression: "HEAD:.recomp-board.json") { ... on Blob { text } }')
        parts.append("r%d: %s { %s %s }" % (i, repo_ref(k), files, man))
    resp = gql("query {\n" + "\n".join(parts) + "\n}", token)
    data = resp.get("data") or {}
    out = {}
    for i, k in enumerate(keys):
        r = data.get("r%d" % i)
        if not r:
            continue
        text = next(((r.get("f%d" % j) or {}).get("text") for j in range(len(README_NAMES)) if (r.get("f%d" % j) or {}).get("text")), None)
        man = None
        for m in ("m0", "m1"):
            t = (r.get(m) or {}).get("text")
            if t:
                try:
                    man = A.manifest(json.loads(t))
                    break
                except ValueError:
                    pass
        none = {"features": {}, "os": {}, "none": True}
        out[k] = {"readme": guarded(A.analyze, text, default=none) if text else none, "manifest": man,
                  "readmeLure": guarded(A.lure_signals, text, default=[]) if text else [],
                  "shots": guarded(A.readme_shots, text, full_names.get(k) or k, default=[]) if text else []}
    return out


SF_BASE = os.environ.get("PW_SF_BASE", "https://sourceforge.net")
SF_OS = {"windows": "Windows", "linux": "Linux", "mac": "macOS", "macos": "macOS", "osx": "macOS", "android": "Android"}

def sourceforge_status(k, prev):
    """A SourceForge project: details from its REST API, the latest release from best_release.json."""
    name = k.split("/", 1)[1]
    raw = http_get(f"{SF_BASE}/rest/p/{urllib.parse.quote(name)}", {"Accept": "application/json"})
    if raw is None:
        return {"notFound": True}
    d = json.loads(raw)
    text = "\n".join(x for x in (d.get("summary"), d.get("short_description")) if x)
    cats = d.get("categories") or {}
    langs = [c.get("fullname") for c in cats.get("language") or [] if isinstance(c, dict) and c.get("fullname")]
    os_cat = {SF_OS.get((c.get("shortname") or c.get("fullname") or "").lower()) for c in cats.get("os") or [] if isinstance(c, dict)}
    e = {"repo": {"pushed": None, "stars": 0, "archived": (d.get("status") or "").lower() in ("abandoned", "deleted", "moved"),
                  "full": "sourceforge.net/" + (d.get("shortname") or name), "desc": d.get("summary") or "", "created": d.get("creation_date"),
                  "lang": langs[0] if langs else None, "size": None}}
    rel = None
    try:
        br = json.loads(http_get(f"{SF_BASE}/projects/{urllib.parse.quote(name)}/best_release.json") or b"{}")
        rel = br.get("release") or None
        plats = br.get("platform_releases") or {}
    except (ValueError, OSError):
        plats = {}
    if rel and rel.get("filename"):
        fn = rel["filename"].strip("/").split("/")[-1]
        stem = re.sub(r"\.(7z|zip|rar|tar\.(?:gz|xz|bz2)|tgz|exe|msi|dmg|appimage|apk|ipa|deb|rpm)$", "", fn, flags=re.I)   # "COGBox-0.4.8.7z" -> "COGBox-0.4.8"
        ver = re.search(r"(\d+(?:\.\d+)+)", stem)
        when = (rel.get("date") or "").replace(" ", "T")
        when = when + "Z" if when and not when.endswith("Z") and "+" not in when else when
        e["release"] = {"tag": ("v" + ver.group(1)) if ver else fn, "date": when or None, "pre": False,
                        "url": f"https://sourceforge.net/projects/{name}/files/latest/download", "file": fn}
        e["repo"]["pushed"] = when or None
        assets = A.os_from_assets([fn])
        for key in list(plats.keys()) + list(rel.get("sf_platform_default") or []):
            o = SF_OS.get(str(key).lower())
            if o:
                assets[o] = True
        e["assetOs"] = assets
    else:
        e["noRelease"] = True
    e["readme"] = A.analyze(text) if text else {"features": {}, "os": {}, "none": True}
    for o in os_cat:
        if o:
            e["readme"].setdefault("os", {})[o] = True
    e["readmeLure"] = A.lure_signals(text) if text else []
    e["shots"] = [x.get("url") for x in d.get("screenshots") or [] if isinstance(x, dict) and x.get("url")][:6]
    e["manifest"] = None
    return e

def gitlab_status(k, prev):
    path = k[len("gitlab.com/"):]
    base = "%s/projects/%s" % (GITLAB_API, urllib.parse.quote(path, safe=""))
    raw = http_get(base)
    if raw is None:
        return {"notFound": True}
    d = json.loads(raw)
    e = {"repo": {"pushed": d.get("last_activity_at"), "stars": d.get("star_count"), "archived": bool(d.get("archived")),
                  "full": d.get("path_with_namespace"), "desc": d.get("description") or ""}}
    rel = json.loads(http_get(base + "/releases?per_page=1") or b"[]")
    if rel:
        r = rel[0]
        e["release"] = {"tag": r.get("tag_name"), "date": r.get("released_at") or r.get("created_at"),
                        "pre": bool(r.get("upcoming_release")), "url": (d.get("web_url") or "") + "/-/releases"}
        e["assetOs"] = A.os_from_assets([l.get("name") or l.get("url") or "" for l in ((r.get("assets") or {}).get("links") or [])])
    else:
        e["noRelease"] = True
    if (prev.get("repo") or {}).get("pushed") == e["repo"]["pushed"] and "readme" in prev:
        e["readme"], e["manifest"] = prev.get("readme"), prev.get("manifest")
    else:
        text, branch = None, urllib.parse.quote(d.get("default_branch") or "main", safe="")
        for f in README_NAMES:
            t = http_get("%s/repository/files/%s/raw?ref=%s" % (base, urllib.parse.quote(f, safe=""), branch))
            if t:
                text = t.decode("utf-8", "replace")
                break
        e["readme"], e["manifest"] = (A.analyze(text) if text else {"features": {}, "os": {}, "none": True}), None
    return e


def refresh_status(projects):
    token = (os.environ.get("PW_GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    path = os.path.join(DATA, "status.json")
    data = load_json(path, {"format": "port-watch-status", "version": 1, "repos": {}})
    repos = data.setdefault("repos", {})
    keys = sorted({p["k"] for p in projects if p.get("k") and "/" in p["k"] and not p["k"].startswith("itch.io/")})
    gh_keys = [k for k in keys if not k.startswith(("gitlab.com/", "sourceforge.net/"))]
    sf_keys = [k for k in keys if k.startswith("sourceforge.net/")]
    gl_keys = [k for k in keys if k.startswith("gitlab.com/")]
    if not token:
        log("  No GitHub token available; skipping GitHub projects")
        gh_keys = []
    fresh, changed = {}, []
    for i in range(0, len(gh_keys), 40):
        batch = gh_keys[i:i + 40]
        try:
            res = meta_batch(batch, token)
        except Exception as e:
            log("  GitHub batch %d failed (%s); keeping previous results for it" % (i // 40 + 1, e))
            continue
        for k, e in res.items():
            prev = repos.get(k) or {}
            fresh[k] = e
            if e.get("notFound"):
                continue
            if (prev.get("repo") or {}).get("pushed") != e["repo"]["pushed"] or "readme" not in prev or "readmeLure" not in prev or "shots" not in prev or (prev.get("readme") or {}).get("v") not in (4, None) and not (prev.get("readme") or {}).get("none"):
                changed.append(k)             # new, pushed since last run, or read before lure signals/screenshots existed
            else:
                e["readme"], e["manifest"], e["readmeLure"], e["shots"] = prev.get("readme"), prev.get("manifest"), prev.get("readmeLure"), prev.get("shots")
        time.sleep(0.5)
    log("  GitHub: %d of %d repos read, %d need their README read" % (len(fresh), len(gh_keys), len(changed)))
    # new projects (never read) first, then the rest; whatever doesn't fit keeps its previous results until a later run
    changed.sort(key=lambda k: "readme" in (repos.get(k) or {}))
    later = changed[README_MAX:]
    for k in later:
        prev = repos.get(k) or {}
        for f in ("readme", "manifest", "readmeLure", "shots"):
            if f in prev:
                fresh[k][f] = prev[f]
    changed = changed[:README_MAX]
    if later:
        log("  reading %d READMEs this run; %d more wait for later runs" % (len(changed), len(later)))
    for i in range(0, len(changed), 15):
        if time.time() - RUN_START > README_DEADLINE:
            rest = changed[i:]
            log("  time's up for READMEs: %d more wait for later runs" % len(rest))
            for k in rest:
                prev = repos.get(k) or {}
                for f in ("readme", "manifest", "readmeLure", "shots"):
                    if f in prev:
                        fresh[k][f] = prev[f]
            break
        batch = changed[i:i + 15]
        if i and i % 60 == 0:
            log("    READMEs: %d of %d read (%ds into the run)" % (i, len(changed), time.time() - RUN_START))
        try:
            res = readme_batch(batch, token, {k: (fresh.get(k, {}).get("repo") or {}).get("full") or k for k in batch})
        except Exception as e:
            log("  README batch failed (%s); keeping previous README results" % e)
            res = {}
        for k in batch:
            if k in res:
                fresh[k].update(res[k])
            else:
                prev = repos.get(k) or {}
                if "readme" in prev:
                    fresh[k]["readme"], fresh[k]["manifest"] = prev.get("readme"), prev.get("manifest")
                    if "readmeLure" in prev:
                        fresh[k]["readmeLure"] = prev["readmeLure"]
                    if "shots" in prev:
                        fresh[k]["shots"] = prev["shots"]
        time.sleep(0.5)
    OTHER_DEADLINE = README_DEADLINE + 6 * 60
    log("  SourceForge and GitLab: %d projects" % (len(sf_keys) + len(gl_keys)))
    for k in sf_keys:
        if time.time() - RUN_START > OTHER_DEADLINE:
            if k in repos: fresh[k] = repos[k]
            continue
        try:
            fresh[k] = sourceforge_status(k, repos.get(k) or {})
            time.sleep(0.5)
        except Exception as e:
            log("  %s: SourceForge couldn't be read (%s); keeping the previous result" % (k, e))
    skipped, limited = 0, 0
    for k in gl_keys:
        if time.time() - RUN_START > OTHER_DEADLINE or limited >= 2:   # GitLab is rate-limiting us: try again next run
            if k in repos: fresh[k] = repos[k]
            skipped += 1
            continue
        try:
            fresh[k] = gitlab_status(k, repos.get(k) or {})
        except Exception as e:
            log("  %s: GitLab couldn't be read (%s); keeping the previous result" % (k, e))
            if k in repos: fresh[k] = repos[k]
            limited = limited + 1 if "429" in str(e) else 0
    if skipped:
        log("  %d GitLab projects keep their previous results until a later run" % skipped)
    for k, e in fresh.items():
        repos[k] = {x: v for x, v in e.items() if v is not None}
    tracked = set(keys)
    for k in [k for k in repos if k not in tracked]:
        del repos[k]                      # no longer tracked
    log("  %d projects in status.json (%d not found)" % (len(repos), sum(1 for e in repos.values() if e.get("notFound"))))
    data["generated"] = NOW
    return write_json_if_changed(path, data)


# ---------------------------------------------------------------- IGDB screenshots
TWITCH_TOKEN_URL = os.environ.get("PW_TWITCH_TOKEN_URL", "https://id.twitch.tv/oauth2/token")
IGDB_URL = os.environ.get("PW_IGDB_URL", "https://api.igdb.com/v4")
IGDB_PLATFORMS = {"PC": 6, "Xbox One": 49, "Xbox 360": 12, "XBLA (Xbox 360)": 12, "Xbox (original)": 11, "PS1": 7, "PS2": 8, "PS3": 9, "PS4": 48, "PS5": 167, "PSP": 38,
                  "PS Vita": 46, "GameCube": 21, "Wii": 5, "Wii U": 41, "Switch": 130, "N64": 4, "SNES": 19, "NES": 18, "Mega Drive": 29, "32X": 30,
                  "Saturn": 32, "Dreamcast": 23, "Master System": 64, "Game Gear": 35, "GBA": 24, "Game Boy": 33, "Game Boy Color": 22, "DS": 20,
                  "3DS": 37, "Virtual Boy": 87, "Arcade": 52, "Sega CD": 78, "Mobile": "39,34", "Switch 2": "508,130", "PC Engine": "86,150"}
MAX_IGDB = int(os.environ.get("PW_MAX_IGDB", "700"))
IGDB_REV = 4             # matching rules version; misses from older versions get one more try
IGDB_EROTIC_THEME = 42   # IGDB's "Erotic" theme; such games are blurred by default on the page

def igdb_token(cid, secret):
    body = urllib.parse.urlencode({"client_id": cid, "client_secret": secret, "grant_type": "client_credentials"}).encode()
    with urllib.request.urlopen(urllib.request.Request(TWITCH_TOKEN_URL, data=body, headers={"User-Agent": UA}), timeout=30) as r:
        return json.loads(r.read())["access_token"]

def igdb_query(cid, token, body):
    req = urllib.request.Request(IGDB_URL + "/games", data=body.encode(), headers={"Client-ID": cid, "Authorization": "Bearer " + token,
                                 "Accept": "application/json", "User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(2 * (attempt + 1)); continue
            raise

GENRE_TAGS = {"Role-playing (RPG)": "RPG", "Platform": "Platformer", "Shooter": "Shooter", "Fighting": "Fighting", "Racing": "Racing", "Sport": "Sports",
              "Adventure": "Adventure", "Puzzle": "Puzzle", "Strategy": "Strategy", "Real Time Strategy (RTS)": "Strategy", "Turn-based strategy (TBS)": "Strategy",
              "Tactical": "Tactics", "Simulator": "Simulation", "Hack and slash/Beat 'em up": "Beat 'em up", "Music": "Music & rhythm", "Arcade": "Arcade",
              "Point-and-click": "Point-and-click", "Visual Novel": "Visual novel", "Card & Board Game": "Card & board", "Pinball": "Pinball", "Quiz/Trivia": "Quiz"}
THEME_TAGS = {"Horror": "Horror", "Survival": "Survival", "Stealth": "Stealth", "Open world": "Open world", "Sandbox": "Sandbox", "Party": "Party",
              "Science fiction": "Sci-fi", "Fantasy": "Fantasy", "Warfare": "War"}
KEYWORD_TAGS = {"jrpg": "JRPG", "japanese role-playing game": "JRPG", "metroidvania": "Metroidvania", "roguelike": "Roguelike", "roguelite": "Roguelike",
                "soulslike": "Soulslike", "souls-like": "Soulslike", "survival horror": "Survival horror", "bullet hell": "Shoot 'em up", "shoot 'em up": "Shoot 'em up",
                "shmup": "Shoot 'em up", "kart racing": "Kart racing", "3d platformer": "3D platformer", "mecha": "Mecha", "monster taming": "Monster taming"}
def igdb_tags(g):
    names = lambda f: [x.get("name") for x in (g.get(f) or []) if isinstance(x, dict) and x.get("name")]
    tags = {GENRE_TAGS[n] for n in names("genres") if n in GENRE_TAGS} | {THEME_TAGS[n] for n in names("themes") if n in THEME_TAGS}
    tags |= {KEYWORD_TAGS[k.lower()] for k in names("keywords") if k.lower() in KEYWORD_TAGS}
    persp = set(names("player_perspectives"))
    if "Shooter" in tags and "First person" in persp: tags.add("First-person shooter")
    if "Shooter" in tags and ("Third person" in persp or "Over the shoulder" in persp): tags.add("Third-person shooter")
    if "RPG" in tags and "Action" in names("themes"): tags.add("Action RPG")
    if "Horror" in tags and "Survival" in tags: tags.add("Survival horror")
    return sorted(tags)
def igdb_series(g):
    out = []
    for f in ("collections", "franchises"):
        for x in g.get(f) or []:
            n = (x.get("name") if isinstance(x, dict) else "") or ""
            if n and n not in out:
                out.append(n)
    return out[:3]
IGDB_FIELDS = ("name,first_release_date,screenshots.image_id,themes.name,cover.image_id,platforms,ports.platforms,remakes.platforms,remasters.platforms,"
               "artworks.image_id,videos.video_id,genres.name,player_perspectives.name,keywords.name,collections.name,franchises.name")

IGDB_PC = 6
def igdb_pc(g):
    """Whether a game reached PC, from IGDB's platforms: "yes" (it or a port), "remake" (only a remake or remaster), or "no"."""
    if IGDB_PC in (g.get("platforms") or []) or any(IGDB_PC in (x.get("platforms") or []) for x in g.get("ports") or [] if isinstance(x, dict)):
        return "yes"
    if any(IGDB_PC in (x.get("platforms") or []) for x in (g.get("remakes") or []) + (g.get("remasters") or []) if isinstance(x, dict)):
        return "remake"
    return "no"

def igdb_match(title, results):
    q, best = norm(title), None
    for g in results or []:
        n = norm(g.get("name", ""))
        score = 1.0 if n == q else difflib.SequenceMatcher(None, q, n).ratio()
        if numbers(q) != numbers(n):
            score -= 0.3
        if best is None or score > best[0]:
            best = (score, g)
    return best if best and best[0] >= 0.85 else None

def refresh_screens(projects, overrides):
    cid, secret = os.environ.get("IGDB_CLIENT_ID", "").strip(), os.environ.get("IGDB_CLIENT_SECRET", "").strip()
    path = os.path.join(DATA, "screens.json")
    data = load_json(path, {"format": "port-watch-screens", "version": 1, "games": {}, "map": {}})
    games, mapping = data.setdefault("games", {}), data.setdefault("map", {})
    if not cid or not secret:
        log("  IGDB_CLIENT_ID / IGDB_CLIENT_SECRET aren't set; skipping IGDB screenshots")
        return False
    try:
        token = igdb_token(cid, secret)
    except Exception as e:
        log(f"  Twitch sign-in failed ({e}); skipping IGDB screenshots")
        return False
    wanted = {}
    for p in projects:
        key = p.get("k") or p["id"]
        fix = overrides.get(key) or overrides.get(p["id"]) or {}
        if fix.get("hide"):
            continue
        # igdbTitle: the name IGDB lists the game under, when it differs ("Sakura Taisen" for the 1996 Saturn "Sakura Wars")
        title = cover_title(fix.get("igdbTitle") or fix.get("title") or p.get("g", ""))
        plat = fix.get("platform") or p.get("p") or ""
        pid = IGDB_PLATFORMS.get(plat)
        if not title or not pid:
            continue
        q = f"{norm(title)}|{pid}"
        mapping[key] = q
        wanted.setdefault(q, (title, pid, plat))
    for k in [k for k in mapping if k not in {p.get("k") or p["id"] for p in projects}]:
        del mapping[k]
    now = datetime.datetime.now(datetime.timezone.utc)
    queues = ([], [], [], [])   # 0 never looked up, 1 earlier misses, 2 thin results, 3 cover/theme re-checks
    for q, (title, pid, plat) in wanted.items():
        g = games.get(q)
        item = (q, title, pid, plat)
        if not g:
            queues[0].append(item); continue
        if not g.get("id") and g.get("rev", 0) < IGDB_REV:
            queues[1].append(item); continue        # missed under older matching rules: one more try
        if g.get("id") and g.get("rev", 0) < 2 and len(g.get("shots") or []) < 3:
            queues[2].append(item); continue        # thin results from before other versions were added
        if g.get("id") and g.get("other") and "year" not in g:
            queues[3].append(item); continue        # other-platform match from before the era check
        if g.get("id") and ("nsfw" not in g or "cover" not in g or "pc" not in g or "genres" not in g):
            queues[3].append(item); continue        # found before the theme check, covers or PC release existed
        if not g.get("id") and (now - datetime.datetime.fromisoformat(g.get("checked", "2000-01-01T00:00:00Z").replace("Z", "+00:00"))).days >= 30:
            queues[1].append(item)                  # missed more than 30 days ago: try again
    todo = [x for qu in queues for x in qu]
    log(f"  IGDB queue: {len(queues[0])} new, {len(queues[1])} retries, {len(queues[2])} thin, {len(queues[3])} re-checks")
    log(f"  {len(todo)} games to look up on IGDB (max {MAX_IGDB} this run)")
    found = topped = 0
    for q, title, pid, plat in todo[:MAX_IGDB]:
        safe = bare_title(title).replace('"', "").replace("\\", "")
        try:
            res = igdb_query(cid, token, f'search "{safe}"; fields {IGDB_FIELDS}; where platforms = ({pid}); limit 10;')
        except Exception as e:
            log(f"  {title}: IGDB error ({e})")
            time.sleep(0.3)
            continue
        time.sleep(0.3)                # IGDB allows 4 requests a second
        m = pick_match(title, res, lambda g: g.get("name"), lambda g: ts_year(g.get("first_release_date")), plat)
        other_platform = False
        if not m:
            # not listed on its own platform: take a confident match from any platform
            try:
                anyres = igdb_query(cid, token, f'search "{safe}"; fields {IGDB_FIELDS}; limit 10;')
                time.sleep(0.3)
                m = pick_match(title, anyres, lambda g: g.get("name"), lambda g: ts_year(g.get("first_release_date")), plat, 0.95)
                other_platform = bool(m)
                # a same-named game from another era is a different game (the 2019 "Sakura Wars" for the 1996 Saturn one)
                era = PLATFORM_ERA.get(plat)
                my = m and ts_year(m[1].get("first_release_date"))
                if m and era and my and not title_year(title) and not (era[0] - 2 <= my <= era[1] + 2):
                    log(f"  {title}: skipped {m[1].get('name')} ({my}) on another platform, outside the {plat} era")
                    m, other_platform = None, False
            except Exception as e:
                log(f"  {title}: IGDB error on the any-platform search ({e})")
        if m:
            score, g = m
            shots = [x["image_id"] for x in (g.get("screenshots") or []) if x.get("image_id")][:8]
            entry = {"name": g.get("name"), "id": g.get("id"), "shots": shots, "match": round(score, 3), "checked": NOW, "rev": IGDB_REV,
                     "nsfw": IGDB_EROTIC_THEME in [t.get("id") if isinstance(t, dict) else t for t in (g.get("themes") or [])],
                     "cover": (g.get("cover") or {}).get("image_id") or "", "pc": "" if other_platform else igdb_pc(g),
                     "genres": igdb_tags(g), "series": igdb_series(g),
                     "art": [x["image_id"] for x in (g.get("artworks") or []) if x.get("image_id")][:6],
                     "vids": [x["video_id"] for x in (g.get("videos") or []) if x.get("video_id")][:4]}
            if other_platform:
                entry["other"] = True
                entry["year"] = ts_year(g.get("first_release_date")) or 0
            if len(shots) < 3:
                # thin results: add screenshots from the same game's other platform versions
                n0 = len(shots)
                try:
                    more = igdb_query(cid, token, f'search "{safe}"; fields name,first_release_date,screenshots.image_id; limit 12;')
                    time.sleep(0.3)
                    year = ts_year(g.get("first_release_date"))
                    for o in more or []:
                        if o.get("id") == g.get("id") or not pick_match(title, [o], lambda x: x.get("name"), lambda x: None, "", 0.95):
                            continue
                        oy = ts_year(o.get("first_release_date"))
                        if year and oy and abs(oy - year) > 1:
                            continue      # a different game that shares the name
                        for x in o.get("screenshots") or []:
                            if x.get("image_id") and x["image_id"] not in shots and len(shots) < 8:
                                shots.append(x["image_id"])
                except Exception as e:
                    log(f"  {title}: IGDB error while adding other versions ({e})")
                entry["shots"] = shots
                if len(shots) > n0:
                    entry["more"] = len(shots) - n0
                    topped += 1
            games[q] = entry
            found += bool(entry["shots"])
        else:
            games[q] = {"shots": [], "checked": NOW, "rev": IGDB_REV}
    used = set(mapping.values())
    for q in [q for q in games if q not in used]:
        del games[q]
    log(f"  IGDB: screenshots found for {found} of {min(len(todo), MAX_IGDB)} looked up ({topped} topped up from other versions)")
    data["generated"] = NOW
    return write_json_if_changed(path, data)

# ---------------------------------------------------------------- libretro-thumbnails (box art, in-game shot, title screen)
LT_REPOS = {"N64": "Nintendo_-_Nintendo_64", "SNES": "Nintendo_-_Super_Nintendo_Entertainment_System", "NES": "Nintendo_-_Nintendo_Entertainment_System",
            "Game Boy": "Nintendo_-_Game_Boy", "Game Boy Color": "Nintendo_-_Game_Boy_Color", "GBA": "Nintendo_-_Game_Boy_Advance", "DS": "Nintendo_-_Nintendo_DS",
            "3DS": "Nintendo_-_Nintendo_3DS", "GameCube": "Nintendo_-_GameCube", "Wii": "Nintendo_-_Wii", "Wii U": "Nintendo_-_Wii_U", "Virtual Boy": "Nintendo_-_Virtual_Boy",
            "PS1": "Sony_-_PlayStation", "PS2": "Sony_-_PlayStation_2", "PS3": "Sony_-_PlayStation_3", "PSP": "Sony_-_PlayStation_Portable", "PS4": "Sony_-_PlayStation_4",
            "Xbox (original)": "Microsoft_-_Xbox", "Xbox 360": "Microsoft_-_Xbox_360", "XBLA (Xbox 360)": "Microsoft_-_Xbox_360", "Mega Drive": "Sega_-_Mega_Drive_-_Genesis",
            "32X": "Sega_-_32X", "Saturn": "Sega_-_Saturn", "Dreamcast": "Sega_-_Dreamcast", "Master System": "Sega_-_Master_System_-_Mark_III", "Game Gear": "Sega_-_Game_Gear"}
LT_BAD = re.compile(r"\((?:[^)]*\b(beta|proto|prototype|demo|sample|kiosk|promo|unl|pirate|hack|aftermarket|program|debug|competition|preview|trial)\b[^)]*)\)", re.I)
API = os.environ.get("PW_GH_API", "https://api.github.com")

def lt_region_rank(base):
    tags = " ".join(re.findall(r"\(([^)]*)\)", base))
    r = 0 if re.search(r"\bUSA\b", tags) else 1 if re.search(r"\bWorld\b", tags) else 2 if re.search(r"\bEurope\b", tags) else 3 if re.search(r"\bJapan\b", tags) else 4
    return r + (0.3 if re.search(r"\bRev\b", tags) else 0) + (0.5 if re.search(r"Disc [2-9]", tags) else 0)

def lt_index(names):
    out = []
    for n in names:
        if not n.lower().endswith(".png") or LT_BAD.search(n):
            continue
        base = n[:-4]; tp = base.split(" (")[0]
        segs = []
        for sg in tp.split(" - "):
            m = re.match(r"^(.*), (The|A|An)$", sg)
            segs.append(f"{m.group(2)} {m.group(1)}" if m else sg)
        out.append((n, vnorm(" ".join(segs)), vnorm(" ".join(segs[1:])) if len(segs) > 1 else "", lt_region_rank(base), len(base)))
    return out

def lt_match(idx, title, region=""):
    tries = [cover_title(bare_title(title))]
    if re.search(r"\s(64|1)$", tries[0]):
        tries.append(re.sub(r"\s(64|1)$", "", tries[0]))
    for t in tries:
        q = vnorm(t)
        if not q:
            continue
        best = None
        for n, full, alt, rr, ln in idx:
            for cand in (full, alt):
                if not cand:
                    continue
                if cand.replace(" ", "") == q.replace(" ", ""):
                    sc = 1.0
                else:
                    if abs(len(cand) - len(q)) > max(6, len(q) * 0.35):
                        continue
                    sc = difflib.SequenceMatcher(None, q, cand).ratio()
                    if sc < 0.9 or numbers(q) != numbers(cand):
                        continue
                pref = 0 if not region or re.search(r"\(" + re.escape(region) + r"[),]", n) else 1
                key = (-sc, pref, rr, ln)
                if best is None or key < best[0]:
                    best = (key, n)
        if best:
            return best[1]
    return None

def lt_lists(repo, token):
    br = "main" if repo == "Sega_-_Naomi_2" else "master"
    hdr = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
    top = json.loads(http_get(f"{API}/repos/libretro-thumbnails/{repo}/contents/?ref={br}", hdr) or b"[]")
    out = {}
    for d in top:
        if d.get("name") in ("Named_Boxarts", "Named_Snaps", "Named_Titles") and d.get("sha"):
            tree = json.loads(http_get(f"{API}/repos/libretro-thumbnails/{repo}/git/trees/{d['sha']}", hdr) or b"{}")
            # mode 120000 is a symlink: GitHub serves its target's name as text, not the image, so only real files count
            out[d["name"]] = {e["path"] for e in tree.get("tree", []) if e.get("type") == "blob" and e.get("mode") != "120000"}
    return out

LT_MATCH_V = 2   # 2: symlinked thumbnails are skipped; matches from before are made again

def refresh_libretro(projects, overrides):
    token = (os.environ.get("PW_GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    path = os.path.join(DATA, "libretro.json")
    data = load_json(path, {"format": "port-watch-libretro", "version": 1, "map": {}})
    mp = data.setdefault("map", {})
    if not token:
        log("  No GitHub token available; skipping libretro matching")
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    wanted = {}
    for p in projects:
        key = p.get("k") or p["id"]
        fix = overrides.get(key) or overrides.get(p.get("id", "")) or {}
        if fix.get("hide"):
            continue
        plat = fix.get("platform") or p.get("p") or ""
        repo = LT_REPOS.get(plat)
        if not repo:
            continue
        title = fix.get("title") or p.get("g", "")
        region = fix.get("region") or ""
        cv = p.get("cv") if not fix.get("title") and not region else ""
        wanted[key] = (repo, title, cv, region)
    for k in [k for k in mp if k not in wanted]:
        del mp[k]
    todo = {}
    for key, (repo, title, cv, region) in wanted.items():
        e = mp.get(key)
        if e and e.get("v") == LT_MATCH_V and e.get("q") == norm(title) + ("|" + region if region else "") and (e.get("file") or (now - datetime.datetime.fromisoformat(e.get("checked", "2000-01-01T00:00:00Z").replace("Z", "+00:00"))).days < 30):
            continue
        todo.setdefault(repo, []).append((key, title, cv, region))
    log(f"  {sum(len(v) for v in todo.values())} games to match on libretro-thumbnails, across {len(todo)} consoles")
    hits = 0
    for repo, items in todo.items():
        try:
            lists = lt_lists(repo, token)
        except Exception as e:
            log(f"  {repo}: couldn't list libretro-thumbnails ({e}); keeping previous matches")
            continue
        idx = lt_index(sorted(lists.get("Named_Boxarts", set())))
        for key, title, cv, region in items:
            f = cv.split("|", 1)[1] if cv and "|" in cv else None
            if not f or f not in lists.get("Named_Boxarts", set()):
                f = lt_match(idx, title, region)
            if f:
                mp[key] = {"repo": repo, "file": f, "snap": f in lists.get("Named_Snaps", set()), "title": f in lists.get("Named_Titles", set()),
                           "q": norm(title) + ("|" + region if region else ""), "checked": NOW, "v": LT_MATCH_V}
                hits += 1
            else:
                mp[key] = {"q": norm(title) + ("|" + region if region else ""), "checked": NOW, "v": LT_MATCH_V}
    log(f"  libretro-thumbnails: matched {hits}")
    data["generated"] = NOW
    return write_json_if_changed(path, data)

# ---------------------------------------------------------------- recomp.fyi (search data for the Find a game tab)
RECOMPFYI_URL = os.environ.get("PW_RECOMPFYI_URL", "https://recomp.fyi/")
from html.parser import HTMLParser

class _TableParser(HTMLParser):
    """Collects every table as rows of (text, first link) cells."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._t, self._row, self._cell = [], None, None, None
    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._t = []
        elif tag == "tr" and self._t is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = {"text": "", "href": ""}
        elif tag == "a" and self._cell is not None and not self._cell["href"]:
            self._cell["href"] = dict(attrs).get("href") or ""
        elif tag == "br" and self._cell is not None:
            self._cell["text"] += " "
    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = re.sub(r"\s+", " ", self._cell["text"]).strip()
            self._row.append(self._cell); self._cell = None
        elif tag == "tr" and self._row is not None and self._t is not None:
            if self._row:
                self._t.append(self._row)
            self._row = None
        elif tag == "table" and self._t is not None:
            self.tables.append(self._t); self._t = None
    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"] += data

def parse_recompfyi(html):
    p = _TableParser(); p.feed(html)
    for t in p.tables:
        head = [c["text"].lower() for c in t[0]] if t else []
        if any(h.startswith("game") for h in head) and any(h.startswith("project") for h in head):
            clean = [re.sub(r"[^a-z ]", "", h).strip() for h in head]   # headings may carry sort arrows or labels
            def find(name):
                return next((i for i, h in enumerate(clean) if h == name or h.startswith(name + " ") or h.startswith(name)), None)
            ix = {n: find(n) for n in ("game", "system", "runs on", "work", "toolchain", "project", "status", "version", "last commit", "added")}
            col = lambda r, name: r[ix[name]] if ix.get(name) is not None and ix[name] < len(r) else {"text": "", "href": ""}
            rows = []
            for r in t[1:]:
                game = col(r, "game")["text"]
                if not game:
                    continue
                proj = col(r, "project")
                url = proj["href"]
                if url.startswith("/"):
                    url = urllib.parse.urljoin(RECOMPFYI_URL, url)
                runs = [x.strip() for x in col(r, "runs on")["text"].split("/") if x.strip()]
                rows.append([game, col(r, "system")["text"], runs, col(r, "work")["text"].lower(), col(r, "toolchain")["text"],
                             proj["text"], url, col(r, "status")["text"], col(r, "version")["text"], col(r, "last commit")["text"],
                             col(r, "added")["text"]])
            return rows
    return []

def refresh_recompfyi():
    path = os.path.join(DATA, "recompfyi.json")
    old = load_json(path, {})
    try:
        last = datetime.datetime.fromisoformat((old.get("fetched") or "2000-01-01T00:00:00Z").replace("Z", "+00:00"))
        if (datetime.datetime.now(datetime.timezone.utc) - last).total_seconds() < 20 * 3600:
            log("  recomp.fyi: read less than a day ago; skipping")
            return False
    except ValueError:
        pass
    try:
        html = (http_get(RECOMPFYI_URL, {"Accept": "text/html"}) or b"").decode("utf-8", "replace")
        rows = parse_recompfyi(html)
    except Exception as e:
        log(f"  recomp.fyi couldn't be read ({e}); keeping the previous copy")
        return False
    if len(rows) < 100:
        log(f"  recomp.fyi: only {len(rows)} rows found (the page layout may have changed); keeping the previous copy")
        return False
    data = {"format": "port-watch-recompfyi", "version": 1, "source": RECOMPFYI_URL, "fetched": NOW,
            "columns": ["game", "system", "runs", "work", "toolchain", "project", "url", "status", "version", "last", "added"], "rows": rows}
    log(f"  recomp.fyi: {len(rows)} rows")
    return write_json_if_changed(path, data, compare_without=("generated", "fetched"))

# ---------------------------------------------------------------- Decomp Buddy (decompbuddy.com, by Tanooki Studios)
# Its public catalog merges portsdr.com, Alexbeav's PS1 list, community lists and projects its maintainer finds and checks
# by hand (Reddit, Bluesky, GitHub topics and search, recomphaven, unbaked.games, recomp.fyi). Games whose download a
# virus scan flagged are held out of catalog.json. If the catalog can't be read, the hand-found list in its GPL repo is used.
DBUDDY_URL = os.environ.get("PW_DBUDDY_URL", "https://tanookistudios.com/decomp-buddy/catalog.json")
DBUDDY_FALLBACK = os.environ.get("PW_DBUDDY_FALLBACK", "https://raw.githubusercontent.com/TanookiStudios/decomp-buddy/main/finds.json")
DB_PLAT = {"Nintendo 64": "N64", "PlayStation": "PS1", "Sony PlayStation": "PS1", "PlayStation 2": "PS2", "PlayStation 3": "PS3", "PlayStation 4": "PS4", "PlayStation 5": "PS5",
           "PlayStation Portable": "PSP", "PlayStation Vita": "PS Vita", "Xbox": "Xbox (original)", "Xbox 360": "Xbox 360", "Xbox One": "Xbox One",
           "GameCube": "GameCube", "Wii": "Wii", "Wii U": "Wii U", "Nintendo Switch": "Switch", "Nintendo Switch 2": "Switch 2", "SNES": "SNES", "NES": "NES",
           "Game Boy": "Game Boy", "Game Boy Color": "Game Boy Color", "Game Boy Advance": "GBA", "Nintendo DS": "DS", "Nintendo 3DS": "3DS", "Virtual Boy": "Virtual Boy",
           "Mega Drive": "Mega Drive", "Genesis": "Mega Drive", "Master System": "Master System", "Game Gear": "Game Gear", "Sega CD": "Sega CD", "32X": "32X",
           "Saturn": "Saturn", "Dreamcast": "Dreamcast", "Arcade": "Arcade", "PC Engine": "PC Engine", "TurboGrafx-16": "PC Engine"}
DB_PLAT["Java ME (J2ME) mobile phone"] = "Mobile"
# Decomp Buddy files some console projects under "Unknown" or "Others": the platform is read from the title and description
# (same rules as the page's Add form), or taken from a game Port Watch already lists that the description names.
GUESS_PLAT = [("XBLA (Xbox 360)", r"\bxbla\b|xbox live arcade"), ("Xbox 360", r"xbox ?360|\bx360\b|rexglue|xenon recomp"), ("PS Vita", r"ps ?vita\b"),
              ("Xbox One", r"xbox one"), ("Xbox (original)", r"original xbox|\bog xbox\b|\bxbox\b(?! ?(360|one|series|live|game ?pass))"),
              ("PS5", r"\bps5\b|playstation 5"), ("PS4", r"\bps4\b|playstation 4"), ("PS3", r"\bps3\b|playstation 3"), ("PS2", r"\bps2\b|playstation 2"), ("PSP", r"\bpsp\b|playstation portable"),
              ("PS1", r"\bps1\b|\bpsx\b|playstation 1|\bplaystation\b(?! ?([2-5]|portable|vita|plus|network))"), ("Wii U", r"wii ?u\b"), ("Wii", r"\bwii\b"),
              ("GameCube", r"gamecube|\bgcn\b|\bg[a-z0-9]{3}01\b"), ("Switch 2", r"switch ?2\b"), ("Switch", r"nintendo switch|\(switch\)|switch (?:game|version|title|release)"),
              ("3DS", r"\b3ds\b"), ("DS", r"\bnds\b|nintendo ds\b"), ("N64", r"\bn64\b|nintendo 64"), ("SNES", r"\bsnes\b|super nintendo"), ("NES", r"\bnes\b|famicom"),
              ("GBA", r"\bgba\b|game ?boy advance"), ("Game Boy Color", r"\bgbc\b|game ?boy colou?r"), ("Game Boy", r"game ?boy\b"), ("Dreamcast", r"dreamcast"),
              ("Saturn", r"sega saturn|\bsaturn\b"), ("32X", r"\b32x\b"), ("Sega CD", r"sega cd|mega cd"), ("Mega Drive", r"mega ?drive|sega genesis|\bgenesis\b"),
              ("PC Engine", r"pc[\s-]?engine|turbografx"), ("Arcade", r"\barcade\b"),
              ("Mobile", r"\b(?:ios|iphone|ipad|android|mobile|phone) (?:game|version|original|release|title)\b|\bapk\b|\bj2me\b|windows phone|\bipod\b|\bipa\b"),
              ("PC", r"\b(?:pc|windows|dos|ms-dos|mac|amiga|atari st|bbc micro|zx spectrum|c64|cd-i)\b")]

NOT_CONSOLE = re.compile(r"cd-i|\bamiga\b|atari st\b|bbc micro|zx spectrum|\bc64\b|commodore|ms-dos|\bdos game|pico-8|companion app|mod manager|launcher\b", re.I)
MOBILE = re.compile(r"\b(?:ios|iphone|ipad|android|mobile|phone) (?:game|version|original|release|title)\b|\((?:ios|iphone|ipad|android)\b|\bipad hd\b"
                    r"|\bapk\b|\bj2me\b|windows phone|\bipod\b|\bipa\b|apple arcade|\bmobile\s*$", re.I)

def db_guess_platform(title, desc, known_plat):
    text = f"{title or ''} {desc or ''}"
    if NOT_CONSOLE.search(text):
        return None
    if MOBILE.search(text) or MOBILE.search(str(title or "")):
        return "Mobile"
    for plat, rx in GUESS_PLAT[:-2]:
        for m in re.finditer(rx, text, re.I):
            # "port for 3DS and PC", "runs on Switch" name where it runs, not what it came from
            if not re.search(r"\b(?:for|to|on|onto|and|or)\s+(?:the\s+)?(?:new\s+)?$", text[max(0, m.start() - 14):m.start()], re.I):
                return plat
    # a game Port Watch already lists, named in the title or description ("Conker's Bad Fur Day Recompiled")
    t, best = f" {norm(text)} ", ""
    for name in known_plat:
        if len(name) >= 6 and len(name) > len(best) and f" {name} " in t:
            best = name
    return known_plat[best] if best else None

DB_OS = {"windows": "Windows", "linux": "Linux", "macos": "macOS", "mac": "macOS", "android": "Android", "ios": "iOS"}

def db_split_title(title, repo, project=""):
    """'Amped 3 (ReAmped 3)' -> ('Amped 3', 'ReAmped 3') when the brackets name the project rather than the game."""
    t = (title or "").strip()
    if project:
        return t, project
    m = re.match(r"^(.*\S)\s*\(([^()]+)\)$", t)
    if not m:
        return t, ""
    inner = m.group(2).strip()
    if re.fullmatch(r"(19|20)\d\d|usa|us|europe|eu|japan|jp|pal|ntsc|ntsc-[uj]|[a-z]{2}", inner, re.I):
        return t, ""
    squash = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
    rname = squash((repo or "").split("/")[-1])
    words = [w for w in re.findall(r"[a-z0-9]+", inner.lower()) if len(w) > 2]
    if (squash(inner) and squash(inner) in rname) or re.search(r"recomp|decomp|\bport\b|-port|reloaded|revamped|\bre[a-z]", inner, re.I) or (words and sum(w in rname for w in words) >= max(1, len(words) // 2)):
        return m.group(1).strip(), inner
    return t, ""

DB_TITLE_FIX = {"super mario bros. 2 (japan)": "Super Mario Bros.: The Lost Levels"}   # where the bracket is the only thing telling two games apart

def db_clean_title(title):
    """Drop every bracketed part of a game title except a year that tells releases apart:
    'Sonic the Hedgehog (2006) (Soleanna)' -> 'Sonic the Hedgehog (2006)', 'Star Wars (Atari, 1983)' -> 'Star Wars (1983)',
    'Halo: Combat Evolved (ChupathingyCE (OpenCE build))' -> 'Halo: Combat Evolved'."""
    t = str(title or "")
    if t.strip().lower() in DB_TITLE_FIX:
        return DB_TITLE_FIX[t.strip().lower()]
    inner = re.compile(r"\s*\(([^()]*)\)")
    def one(m):
        y = re.search(r"\b(19[5-9]\d|20[0-4]\d)\b", m.group(1))
        return f" \x00{y.group(1)}\x01" if y else ""
    while inner.search(t):
        t = inner.sub(one, t)
    t = t.replace("(", "").replace(")", "")            # stray unmatched brackets
    years = []
    for y in re.findall(r"\x00(\d{4})\x01", t):
        if y not in years:
            years.append(y)
    t = re.sub(r"\s*\x00\d{4}\x01", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -:\u2013\u2014")
    return (t + "".join(f" ({y})" for y in years[:1])).strip() if t else str(title or "").strip()

HACK_WORD = re.compile(r"\b(?:rom ?hack|romhack|hack|mod|mods|modded|patch|translation|edition|expanded|randomi[sz]er)\b", re.I)
HACK_DESC = re.compile(r"\b(?:rom ?hack|romhack|hack of|mod of|mod for|modded version|built-in mod|mod built in|with the [\w\s'-]{1,40} mod)\b", re.I)

def db_hack(title, desc, known):
    """(game title, hack or mod name). A hack is listed under the game it modifies, sharing its cover and screenshots:
    'Bloody Roar 4 [Analog Stick Mod]' -> ('Bloody Roar 4', 'Analog Stick Mod'); 'Super Mario 64: Star Road' with
    'ROM hack' in its description -> ('Super Mario 64', 'Star Road') when Super Mario 64 is a game Port Watch knows."""
    t, hack = str(title or ""), ""
    for inner in re.findall(r"\[([^\[\]]*)\]", t):
        if not hack and HACK_WORD.search(inner):
            hack = inner.strip()
    t = re.sub(r"\s*\[[^\[\]]*\]", "", t).strip()
    if not hack and HACK_DESC.search(str(desc or "")):
        for sep in (": ", " - ", " \u2013 "):
            if sep in t:
                base, rest = t.split(sep, 1)
                if norm(base) in known and norm(t) not in known and rest.strip():
                    return base.strip(), rest.strip()
    return t, hack

def db_type(text):
    t = text.lower()
    if re.search(r"recomp", t):
        return "Recompilation"
    if re.search(r"decomp", t):
        return "Decompilation"
    if re.search(r"re-?implement", t):
        return "Reimplementation"
    if re.search(r"source[ -]port", t):
        return "Source Port"
    return "Recompilation"

def decompbuddy_projects(known=None):
    known = known or {}                   # normalized title -> platform of the games Port Watch already lists
    """Console projects in Decomp Buddy's catalog: [{k, id, g, p, t, pr, ...}], other games of a repo folded into 'games'."""
    src, games = "catalog", []
    try:
        d = json.loads(http_get(DBUDDY_URL) or b"{}")
        games = d.get("games") or []
        if len(games) < 200:
            raise ValueError(f"only {len(games)} games listed")
    except Exception as e:
        log(f"  Decomp Buddy's catalog couldn't be read ({e}); using its hand-found list from GitHub")
        src = "finds"
        try:
            games = (json.loads(http_get(DBUDDY_FALLBACK) or b"{}") or {}).get("games") or []
        except Exception as e2:
            log(f"  Decomp Buddy's hand-found list couldn't be read either ({e2})")
            return None
    out, skipped, guessed = {}, 0, 0
    for g in games:
        repo, host = str(g.get("repo") or "").strip(), str(g.get("host") or "github").lower()
        if repo.startswith("gitlab:"):
            host, repo = "gitlab", repo[7:]
        if not repo or "/" not in repo or host not in ("github", "gitlab"):
            skipped += 1
            continue
        con = str(g.get("console") or "").strip()
        p = DB_PLAT.get(con)
        if not p and con in ("Unknown", "Others", ""):
            p = db_guess_platform(g.get("title"), g.get("description") or g.get("notes"), known)
            if p and is_emulator(g.get("title"), repo.lower(), str(g.get("description") or g.get("notes") or "")):
                p = None
            guessed += 1 if p else 0
        if not p:
            skipped += 1              # PC games, DOS, computers and unknown consoles aren't console ports
            continue
        k = ("gitlab.com/" if host == "gitlab" else "") + repo.lower()
        desc = str(g.get("description") or g.get("notes") or "")
        if is_emulator(g.get("title"), k, desc) or is_fan_game(g.get("title"), desc):
            skipped += 1
            continue
        title, proj = db_split_title(g.get("title"), repo, str(g.get("project") or ""))
        title, hack = db_hack(title, desc, known)
        title = db_clean_title(title)
        if not title:
            continue
        if k in out:                  # a collection: one entry per game in the catalog, one project here
            e = out[k]
            if norm(title) != norm(e["g"]) and all(norm(title) != norm(x["title"]) for x in e["games"]):
                e["games"].append({"title": title, "platform": p})
            continue
        facts = g.get("facts") or {}
        out[k] = {"k": k, "id": "db:" + k, "g": title, "p": p, "pr": proj or repo.split("/")[-1],
                  "t": db_type(" ".join([repo, proj])) if re.search(r"recomp|decomp|re-?implement|source[ -]port", repo + " " + proj, re.I) else db_type(desc), "d": desc[:400],
                  "po": [DB_OS[x.lower()] for x in (g.get("platforms") or []) if isinstance(x, str) and x.lower() in DB_OS],
                  "rel": "" if g.get("status") in ("none", "unknown", None) and not g.get("version") else str(g.get("latestVersion") or g.get("version") or ""),
                  "pre": g.get("status") == "prerelease", "lc": str(g.get("updatedAt") or ""),
                  "at": str(g.get("addedAt") or g.get("listedAt") or g.get("firstSeen") or ""), "ai": bool(facts.get("aiUse")) if facts.get("aiUse") not in (None, "none", "no") else False,
                  "games": []}
        if hack:
            out[k]["hack"] = hack
    log(f"  Decomp Buddy ({src}): {len(games)} listed, {len(out)} console projects kept, {skipped} left out (PC/computer games, emulators, fan games, other hosts), "
        f"{guessed} placed on a platform Decomp Buddy didn't record")
    return list(out.values())

def refresh_decompbuddy(projects, skip_keys):
    """data/decompbuddy.json: what the page adds to the list (projects no other source already has)."""
    path = os.path.join(DATA, "decompbuddy.json")
    if projects is None:
        log("  keeping the previous data/decompbuddy.json")
        return [p for p in (load_json(path, {}) or {}).get("projects") or [] if p.get("k") not in skip_keys]
    keep = [p for p in projects if p["k"] not in skip_keys]
    keep.sort(key=lambda p: (norm(p["g"]), p["k"]))
    for p in keep:
        if not p["games"]:
            del p["games"]
    write_json_if_changed(path, {"generated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                                 "source": "https://decompbuddy.com/", "projects": keep})
    log(f"  {len(keep)} not listed by Port Watch's other sources")
    return keep

# ---------------------------------------------------------------- first seen by Port Watch (for "New" badges)
def refresh_history(keys, first=None):
    path = os.path.join(DATA, "history.json")
    first_run = not os.path.exists(path)
    data = load_json(path, {"format": "port-watch-history", "version": 1, "seen": {}})
    seen = data.setdefault("seen", {})
    added = 0
    for k in keys:
        if k not in seen:
            seen[k] = "before" if first_run else (first or {}).get(k) or NOW   # the first run records what was already there
            added += 1
    log(f"  history: {added} newly seen" + (" (first run: all recorded as already there)" if first_run else ""))
    data["generated"] = NOW
    return write_json_if_changed(path, data)

# ---------------------------------------------------------------- main
def main():
    seed = seed_projects()
    known = {p.get("k") for p in seed if p.get("k")}
    extra = [p for p in awesome_projects() if p["k"] not in known]
    log(f"Port Watch list: {len(seed)} built-in projects, {len(extra)} newer ones from Awesome Decomp Games")
    log("Covers:")
    overrides = load_overrides()
    if overrides:
        log(f"Shared fixes: {len(overrides)} projects in overrides.json")
    taken = known | {p["k"] for p in extra}
    raw_added = (load_json(os.path.join(ROOT, "overrides.json"), {}) or {}).get("added") or {}
    for k, a in raw_added.items():              # listed by another source as well: the shared details act as fixes
        k = k.lower()
        if k in taken and isinstance(a, dict):
            base = {x: a[x] for x in ("title", "platform", "type", "pcRelease", "runsOn", "cover", "games", "region") if a.get(x) is not None}
            if base:
                overrides = {**overrides, k: {**base, **(overrides.get(k) or {})}}
    added = [p for p in load_added() if p["k"] not in taken]
    if added:
        log(f"Shared added projects: {len(added)}")
    for p in added:                       # an added project's own cover link works like a pinned cover
        if p["cover"] and not (overrides.get(p["k"]) or {}).get("cover"):
            overrides = {**overrides, p["k"]: {**(overrides.get(p["k"]) or {}), "cover": p["cover"]}}
    log("Decomp Buddy:")
    taken_all = taken | {p["k"] for p in added} | {w.lower() for a in raw_added.values() if isinstance(a, dict) for w in (a.get("was") or [])}
    known_titles = {}
    for p in seed + extra + added:
        f = overrides.get(p.get("k") or "") or {}
        t, pl = norm(str(f.get("title") or p.get("g") or "")), f.get("platform") or p.get("p")
        if t and pl and pl not in ("Unknown", "PC"):
            known_titles.setdefault(t, pl)
    dbuddy = refresh_decompbuddy(decompbuddy_projects(known_titles), taken_all)
    for p in dbuddy:
        p.setdefault("games", [])
    extra = extra + added + dbuddy
    refresh_covers(with_games(seed + extra, overrides), overrides)
    log("Art:")
    try:                                  # hero, logo and icon art for Port Launcher; never fails the refresh
        refresh_art(with_games(seed + extra, overrides), overrides)
    except Exception as e:
        log(f"  art.json couldn't be refreshed ({e})")
    log("itch.io devlogs:")
    refresh_itch(seed + added)
    log("libretro-thumbnails:")
    refresh_libretro(with_games(seed + extra, overrides), overrides)
    log("IGDB screenshots:")
    refresh_screens(with_games(seed + extra, overrides), overrides)
    log("recomp.fyi:")
    refresh_recompfyi()
    log("Shared update checks:")
    tracked = [p for p in seed + extra if not ((overrides.get(p.get("k") or "") or overrides.get(p["id"]) or {}).get("hide"))]
    refresh_status(tracked)
    log("History:")
    # Decomp Buddy's projects count as new from the day it listed them, so its back catalogue doesn't all show as new
    first = {p["k"]: (p.get("at") or "before") for p in dbuddy}
    refresh_history(sorted({p.get("k") or p["id"] for p in tracked}), first)
    log("Catalog:")
    try:                                  # data/catalog.json for Port Launcher; never fails the refresh
        import build_catalog
        build_catalog.build(seed + extra)
    except Exception as e:
        log(f"  catalog.json couldn't be built ({e}); keeping the previous one")

if __name__ == "__main__":
    main()
