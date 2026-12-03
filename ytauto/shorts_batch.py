"""Four Shorts a day, each pointing to one of that day's long videos.

  07:00 pov     - relatable hook          -> the day's Rainy Study video (else the 1-hour one)
  12:00 story   - the painting's story    -> the day's 1-hour video
  16:00 moment  - a piece's high point    -> the day's 2-hour video
  21:00 moment  - a second high point     -> the day's Deep Sleep video (else the 1-hour one)

Paintings and passages differ from each other and from the day's long videos. Painting facts
come only from the Art Institute of Chicago's catalogue (CC0).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from . import metadata, paintings, pipeline, shorts, thumbs, youtube
from .config import Config
from .music import classical_pd
from .shorts import Caption as C, ShortSpec
from .visuals import length_label

log = logging.getLogger(__name__)

SLOTS = [("pov", "07:00"), ("story", "12:00"), ("moment", "16:00"), ("moment", "21:00")]
NIGHT = "21:00"  # the 9 PM Short keeps pointing to the day's Deep Sleep video (R-0006)
HOOKS = {
    "Rainy Study": ["POV: it's raining and you still have to study", "POV: 2 AM, one more chapter to go",
                    "POV: library window, rain outside, deadline tomorrow", "POV: rainy Sunday, notes everywhere",
                    "POV: rain on the window, tea going cold", "POV: the cafe is empty and it's pouring outside",
                    "POV: finals week, but the rain makes it okay", "POV: grey afternoon, one page at a time"],
    "Deep Sleep": ["POV: you finally put your phone down", "POV: the house is quiet and the lights are off",
                   "POV: fresh sheets and nowhere to be tomorrow", "POV: the rain stopped and the room is dark",
                   "POV: you can't sleep, so you press play", "POV: the last light in the house goes out",
                   "POV: a long day is finally over", "POV: your eyes are getting heavy"],
    "Morning Light": ["POV: slow morning, coffee still warm", "POV: you woke up before the alarm",
                      "POV: sunlight on the kitchen table", "POV: Sunday morning, windows open",
                      "POV: the first quiet hour of the day", "POV: breakfast with no rush at all",
                      "POV: soft light and an empty schedule", "POV: the city hasn't woken up yet"],
    "Forest Wind": ["POV: reading by an open window", "POV: a long walk with nowhere to be",
                    "POV: a cabin porch and a cool breeze", "POV: the trees are moving and you're not",
                    "POV: an afternoon with no notifications", "POV: a bench in the park, a book in your lap",
                    "POV: leaves outside, a blanket inside", "POV: the trail is empty and the air is cool"],
    "Ocean Meditation": ["POV: waves outside, nowhere to be", "POV: the sea is calm and so are you"],
    "Starlight Focus": ["POV: late-night deep work session", "POV: everyone's asleep and you're finally focused"],
}
SLEEP_TITLES = ["Close your eyes: {last} and {painting} for sleep", "Fall asleep to {last} and {painting}",
                "{last} for sleep, with {painting}", "Drift off: {last} and {painting}",
                "Sleep music: {last}, with {painting}", "Rest now: {last} and {painting}",
                "Let {last} carry you to sleep ({painting})", "Quiet night: {last} and {painting}"]
AIC = "https://api.artic.edu/api/v1/artworks/{id}?fields=title,artist_title,date_display,short_description,medium_display,is_on_view"
HEADERS = {"AIC-User-Agent": "channel-uploader (automated-youtube)", "User-Agent": "Mozilla/5.0"}


def _path(cfg: Config) -> Path:
    return cfg.state_dir / "shorts.json"


def load(cfg: Config) -> dict:
    p = _path(cfg)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"items": []}


def save(cfg: Config, data: dict) -> None:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    _path(cfg).write_text(json.dumps(data, indent=2), encoding="utf-8")


def _unique(data: dict, candidates: list[str], painting: dict) -> str:
    """First candidate title (within YouTube's 100 characters) that no earlier Short has used."""
    used = {i.get("title") for i in data.get("items", [])}
    fits = [c for c in candidates if len(c) <= 100] or [candidates[0][:100]]
    for c in fits:
        if c not in used:
            return c
    base = fits[0].replace(" #shorts", "")
    for extra in (f" ({painting['title']})", f" ({painting['title']}, {painting['date']})"):
        c = (base[:100 - len(extra) - 8] + extra + " #shorts")
        if c not in used:
            return c
    n = 2
    while f"{base[:85]} ({n}) #shorts" in used:
        n += 1
    return f"{base[:85]} ({n}) #shorts"


def _sentences(text: str, max_len: int = 110, count: int = 3) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p for p in parts if 0 < len(p) <= max_len][:count]


def _facts(pid: int) -> dict:
    try:
        r = requests.get(AIC.format(id=pid), headers=HEADERS, timeout=30)
        r.raise_for_status()
        return r.json()["data"]
    except Exception as exc:
        log.warning("  could not fetch museum facts for %s (%s)", pid, exc)
        return {}


def _link_for(kind: str, longs: list[dict]) -> dict | None:
    by_slot = {i["slot"]: i for i in longs}
    by_theme = {i["theme"]: i for i in longs}
    by_len = {i["minutes"]: i for i in longs}
    longest = max(longs, key=lambda i: i["minutes"]) if longs else None
    pick = {"pov": by_theme.get("Rainy Study") or by_len.get(60) or by_slot.get(0),
            "story": by_len.get(60) or by_slot.get(1),
            "moment": by_len.get(120) or by_len.get(30) or by_slot.get(2),
            "sleep": by_len.get(180) or by_theme.get("Deep Sleep") or longest}[kind]
    return pick or (longs[0] if longs else None)


def _pick_painting(cfg, theme: str, avoid: set[int], used: list[int]) -> dict:
    options = paintings.load_catalog(cfg.root).get(theme) or []
    fresh = [p for p in options if p["id"] not in avoid]
    pool = fresh or options
    last = {pid: i for i, pid in enumerate(used)}
    return min(pool, key=lambda p: last.get(p["id"], -1))


def _pick_track(cfg, theme: str, avoid: set[str], used: list[str], min_seconds: int = 70) -> dict:
    options = [t for t in classical_pd.load_catalog(cfg.root).get(theme, []) if t["seconds"] >= min_seconds]
    pool = [t for t in options if t["file"] not in avoid] or options
    last = {f: i for i, f in enumerate(used)}
    return min(pool, key=lambda t: last.get(t["file"], -1))


def plan_short(cfg, kind: str, day_index: int, link: dict, avoid_paintings: set[int], avoid_tracks: set[str],
               data: dict) -> tuple[ShortSpec, dict]:
    theme = "Deep Sleep" if kind == "sleep" else link["theme"]
    used_p = [i["painting"] for i in data["items"]]
    used_t = [i["track"] for i in data["items"]]
    painting = _pick_painting(cfg, theme, avoid_paintings, used_p)
    facts = {}
    if kind == "story":
        # Prefer a painting the museum has written a short story about.
        options = sorted(paintings.load_catalog(cfg.root).get(theme) or [],
                         key=lambda p: (p["id"] in avoid_paintings, -max([i for i, x in enumerate(used_p) if x == p["id"]] or [-1]) * -1))
        for cand in options[:8]:
            f = _facts(cand["id"])
            if f.get("short_description"):
                painting, facts = cand, f
                break
    track = _pick_track(cfg, theme, avoid_tracks, used_t)
    p_path = paintings.download(painting, cfg.root / "assets" / "painting_cache")
    a_path = classical_pd.download(track, cfg.root / "assets" / "music_cache")
    composer = track["composer"]
    last = composer.split()[-1]
    piece = track["title"]
    m = int(link["minutes"])
    span = f"{m // 60}-hour" if m % 60 == 0 else f"{m}-minute"
    cta = f"Full {span} {link['theme']} on the channel"
    credit = f"{painting['artist'].split(' (')[0]} · {painting['title']} ({painting['date']})"
    G = thumbs.GOLD
    if kind == "pov":
        hooks = HOOKS.get(theme, HOOKS["Rainy Study"])
        hook = hooks[day_index % len(hooks)]
        caps = [C(hook, 0.3, 15, 300, 78, "serif", "Bold"),
                C(f"{last} · {piece.split(':')[0]}", 2, 49.5, 1390, 42, "text", "SemiBold", G),
                C(cta, 36, 49.5, 1460, 44, "text", "Bold")]
        spec = ShortSpec("pov", p_path, a_path, 50, "start", caps)
        title = _unique(data, [f"{h} | {last} #shorts" for h in hooks[day_index % len(hooks):] + hooks[:day_index % len(hooks)]],
                        painting)
    elif kind == "story":
        f = facts or _facts(painting["id"])
        lines = _sentences(f.get("short_description") or "")
        if not lines and f.get("medium_display"):
            lines = [f"{f['medium_display']}."]
        if f.get("is_on_view"):
            lines.append("It hangs today in the Art Institute of Chicago.")
        else:
            lines.append("It belongs to the Art Institute of Chicago.")
        caps = [C(painting["title"], 0.3, 8.5, 300, 88, "display", "Bold"),
                C(f"{painting['artist'].split(' (')[0]}, {painting['date']}", 0.8, 8.5, 440, 50, "text", "SemiBold", G)]
        t, step = 8.5, (45 - 8.5) / max(len(lines), 1)
        for ln in lines:
            caps.append(C(ln, t, t + step, 300, 62, "serif", "Bold"))
            t += step
        caps += [C(f"Music: {last}, {piece.split(':')[0]}", 2, 54.5, 1390, 38, "text", "SemiBold", G),
                 C(cta, 45, 54.5, 1460, 44, "text", "Bold")]
        spec = ShortSpec("story", p_path, a_path, 55, "start", caps)
        title = _unique(data, [f"{painting['title']} by {painting['artist'].split(' (')[0]}, with {last} #shorts"], painting)
    elif kind == "moment":
        caps = [C(composer, 0.3, 11, 300, 78, "display", "Bold"),
                C(piece, 0.8, 11, 420, 50, "text", "SemiBold", G),
                C(credit, 2, 49.5, 1390, 38, "text", "SemiBold", G),
                C(cta, 38, 49.5, 1460, 44, "text", "Bold")]
        spec = ShortSpec("moment", p_path, a_path, 50, "climax", caps)
        title = _unique(data, [f"{last} – {piece.split(':')[0]} #shorts",
                               f"{last} – {piece.split(':')[0]}, with {painting['title']} #shorts"], painting)
    else:  # sleep
        caps = [C("Close your eyes.", 1, 13, 320, 88, "serif", "Bold Italic"),
                C(f"Let {last} carry you to sleep.", 13, 26, 320, 72, "serif", "Bold Italic"),
                C(f"{credit}  ·  {last}", 2, 57.5, 1390, 34, "text", "SemiBold", G),
                C(cta, 44, 57.5, 1450, 44, "text", "Bold")]
        spec = ShortSpec("sleep", p_path, a_path, 58, "start", caps, darken=0.12, reverse=True)
        n = len(SLEEP_TITLES)
        title = _unique(data, [SLEEP_TITLES[(day_index + k) % n].format(last=last, painting=painting["title"]) + " #shorts"
                               for k in range(n)], painting)
    url = f"https://youtu.be/{link['video_id']}"
    description = "\n\n".join([p for p in [
        f"Full version: {url}",
        metadata.subscribe_line(cfg.raw, youtube.channel_id(None, cfg.root)),
        f"Music: {composer} – {piece}. Recording by Musopen (musopen.org), public domain.",
        paintings.credit(painting),
        f"{cfg['channel']['name']}: timeless classical music and art, for sleep, study and calm.",
        "#shorts #classicalmusic #relaxingmusic",
    ] if p])
    meta = {"title": title[:100], "description": description,
            "tags": ["shorts", "classical music", last.lower(), link["theme"].lower(), "relaxing music"]}
    item = {"kind": kind, "painting": painting["id"], "track": track["file"], "links_to": link["video_id"],
            "theme": theme, "title": meta["title"]}
    return spec, {"item": item, "meta": meta}


def run_shorts(cfg: Config, start: date, days: int, upload: bool = True, stop_at_limit: bool = False) -> bool:
    from .batch import _is_limit
    longs_all = json.loads((cfg.state_dir / "batch.json").read_text(encoding="utf-8"))["items"]
    data = load(cfg)
    done = {(i["publish_date"], i["slot"]) for i in data["items"] if i.get("video_id")}
    tz = ZoneInfo(cfg["channel"].get("timezone", "UTC"))
    now = datetime.now(timezone.utc)
    yt = youtube.client(cfg.root) if upload else None
    youtube.channel_id(yt, cfg.root)
    can_upload, ok = upload, True
    for d in range(days):
        day = start + timedelta(days=d)
        pd = day.isoformat()
        longs = [i for i in longs_all if i["publish_date"] == pd and i.get("video_id")]
        if not longs:
            log.info("%s: no long video to point to; skipping that day's Shorts", pd)
            continue
        avoid_p = {i.get("painting") for i in longs} | {i["painting"] for i in data["items"] if i["publish_date"] == pd}
        avoid_t = {i["track"] for i in data["items"] if i["publish_date"] == pd}
        for slot, (kind, hhmm) in enumerate(SLOTS):
            if (pd, slot) in done:
                continue
            when = pipeline.publish_time(cfg, day, hhmm)
            if when <= now + timedelta(minutes=20):
                log.info("%s %s %s: time already passed, skipping", pd, hhmm, kind)
                continue
            if stop_at_limit and upload and not can_upload:
                save(cfg, data)
                return ok
            link = _link_for("sleep" if hhmm == NIGHT else kind, longs)
            folder = cfg.output_dir / "shorts" / pd / f"{slot}-{kind}"
            log.info("[short] %s %s %s -> %s", pd, hhmm, kind, link["theme"])
            try:
                spec, plan = plan_short(cfg, kind, d, link, avoid_p, avoid_t, data)
                folder.mkdir(parents=True, exist_ok=True)
                video = shorts.render(spec, folder / "short.mp4", cfg.root, folder / "work",
                                      cfg["channel"]["name"], cfg["channel"].get("handle", ""))
                shutil.rmtree(folder / "work", ignore_errors=True)
                (folder / "metadata.json").write_text(json.dumps(plan["meta"], indent=2), encoding="utf-8")
            except Exception:
                ok = False
                log.exception("  FAILED making this Short; moving on")
                continue
            item = plan["item"] | {"publish_date": pd, "slot": slot, "publish_at": hhmm}
            avoid_p.add(item["painting"])
            avoid_t.add(item["track"])
            data["items"] = [i for i in data["items"] if (i["publish_date"], i["slot"]) != (pd, slot)] + [item]
            save(cfg, data)
            if not can_upload:
                continue
            try:
                vid = youtube.upload(yt, video, None, plan["meta"]["title"], plan["meta"]["description"],
                                     plan["meta"]["tags"], cfg["upload"] | {"contains_synthetic_media": False}, None)
                item["video_id"] = vid
                log.info("  uploaded: https://youtu.be/%s", vid)
                yt.videos().update(part="status", body={"id": vid, "status": {
                    "privacyStatus": "private", "publishAt": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "selfDeclaredMadeForKids": False, "containsSyntheticMedia": False}}).execute()
                item["scheduled_for"] = when.isoformat()
                log.info("  scheduled for %s UTC", when.strftime("%Y-%m-%d %H:%M"))
                video.unlink(missing_ok=True)
            except Exception as exc:
                if _is_limit(exc):
                    can_upload = False
                    log.warning("  YouTube's daily upload limit reached; the rest continue next run")
                else:
                    ok = False
                    log.exception("  upload failed for this Short; it will be retried next run")
            save(cfg, data)
    save(cfg, data)
    n = sum(1 for i in data["items"] if i.get("video_id"))
    log.info("Shorts: %d uploaded and scheduled in total", n)
    return ok


QUESTIONS_FROM = "2026-11-13"
QUESTIONS = {
    "Deep Sleep": ["How long does it take you to fall asleep with this on? 🌙",
                   "Which piece were you still awake for? Leave the timestamp below.",
                   "Where are you listening from tonight? Sleep well."],
    "Rainy Study": ["What are you studying or working on today? 📚",
                    "Which piece helped you focus most? Drop the timestamp.",
                    "Rain outside where you are right now, or just in here?"],
    "Morning Light": ["What's the first thing you do in the morning? ☀️",
                      "Coffee or tea with this one?",
                      "Which piece would you wake up to every day?"],
    "Forest Wind": ["What are you reading at the moment? 🍃",
                    "Which composer should we play more of?",
                    "Where would you rather be listening to this: forest, lake or garden?"],
    "*": ["Which piece was your favourite? Leave the timestamp below.",
          "Which composer should we play more of?"],
}


def post_link_comments(cfg: Config) -> bool:
    """Posts "Full version: <link>" under every Short that has gone public and has no comment yet.
    Kept in state/comments.json so it never clashes with a running Shorts batch."""
    if not youtube.can_comment(cfg.root):
        log.warning("This sign-in can't post comments. Run scripts\\reauth.bat on the PC "
                    "(python -m ytauto signin <client_secret.json>); it updates the YOUTUBE_TOKEN_JSON secret.")
        return False
    path = cfg.state_dir / "comments.json"
    posted = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    longs = {i["video_id"]: i for i in json.loads((cfg.state_dir / "batch.json").read_text(encoding="utf-8"))["items"]
             if i.get("video_id")}
    now = datetime.now(timezone.utc)
    yt = youtube.client(cfg.root)
    ok, n = True, 0
    for item in load(cfg)["items"]:
        vid, target = item.get("video_id"), item.get("links_to")
        if not vid or not target or vid in posted or not item.get("scheduled_for"):
            continue
        if datetime.fromisoformat(item["scheduled_for"]) > now:
            continue  # still private; comment once it's live
        long = longs.get(target, {})
        length = long.get("minutes")
        label = (f"{length // 60}-hour" if length and length % 60 == 0 else f"{length}-minute") if length else "full"
        text = (f"Full {label} {item.get('theme', '')} version: https://youtu.be/{target}").replace("  ", " ")
        try:
            r = yt.commentThreads().insert(part="snippet", body={"snippet": {"videoId": vid, "topLevelComment": {
                "snippet": {"textOriginal": text}}}}).execute()
            posted[vid] = {"comment_id": r.get("id"), "links_to": target, "at": now.isoformat(timespec="seconds")}
            n += 1
            log.info("  comment on %s -> %s", vid, target)
        except Exception as exc:
            msg = str(exc)
            if "commentsDisabled" in msg or "disabled comments" in msg:
                posted[vid] = {"skipped": "comments disabled"}
            else:
                ok = False
                log.warning("  couldn't comment on %s: %s", vid, msg[:200])
                if "insufficient" in msg.lower() or "quota" in msg.lower():
                    break
        path.write_text(json.dumps(posted, indent=1), encoding="utf-8")
    # A question under each long video once it is public (from the Nov 13 batch on), to get
    # people talking: comments help YouTube recommend a video.
    for item in longs.values():
        vid = item["video_id"]
        if vid in posted or item["publish_date"] < QUESTIONS_FROM or not item.get("scheduled_for"):
            continue
        if datetime.fromisoformat(item["scheduled_for"]) > now:
            continue
        qs = QUESTIONS.get(item["theme"], QUESTIONS["*"])
        text = qs[date.fromisoformat(item["publish_date"]).toordinal() % len(qs)]
        try:
            r = yt.commentThreads().insert(part="snippet", body={"snippet": {"videoId": vid, "topLevelComment": {
                "snippet": {"textOriginal": text}}}}).execute()
            posted[vid] = {"comment_id": r.get("id"), "question": True, "at": now.isoformat(timespec="seconds")}
            n += 1
            log.info("  question on %s (%s)", vid, item["theme"])
        except Exception as exc:
            msg = str(exc)
            if "commentsDisabled" in msg or "disabled comments" in msg:
                posted[vid] = {"skipped": "comments disabled"}
            else:
                ok = False
                log.warning("  couldn't comment on %s: %s", vid, msg[:200])
                if "quota" in msg.lower():
                    break
        path.write_text(json.dumps(posted, indent=1), encoding="utf-8")
    log.info("Link comments: %d posted now, %d in total", n, sum(1 for v in posted.values() if v.get("comment_id")))
    return ok
