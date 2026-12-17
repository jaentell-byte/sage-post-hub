#!/usr/bin/env python3
"""Sage Post Robot.

Runs on GitHub Actions every 15 minutes. Reads queue.json (written by the Hub app),
posts everything that is due to Facebook, Instagram and YouTube, adds the first
comment, and records the result in status.json (which the Hub reads).

TikTok posts are skipped here on purpose: they go out through Buffer.
"""
import datetime as dt
import json
import os
import re
import sys
import tempfile
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pinterest as pin  # noqa: E402

GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v26.0")
G = f"https://graph.facebook.com/{GRAPH_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE = os.path.join(ROOT, "queue.json")
STATUS = os.path.join(ROOT, "status.json")

# Post targets are account keys: "fb:<page id>", "ig:<instagram id>", "yt", "pin:<board id>".
# Anything else (e.g. "tiktok") is handled outside the robot (Buffer).
MAX_TRIES = 3           # attempts per platform before giving up
MAX_COMMENT_TRIES = 6   # first comment retries (video may still be processing)
LATE_LIMIT_H = 12       # posts more than this late are marked "missed", not posted
RUN_BUDGET_S = 22 * 60  # stop starting new posts after this, next run continues


class PostError(Exception):
    pass


def env(name):
    return os.environ.get(name, "").strip()


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp():
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_when(s):
    d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def scrub(text):
    """Keep secrets out of status.json (the repo can be public)."""
    text = str(text)
    for v in [env(k) for k in ("YT_CLIENT_SECRET", "YT_REFRESH_TOKEN", "YT_CLIENT_ID")] + \
            [a.get("token", "") for a in accounts().values()]:
        if v:
            text = text.replace(v, "***")
    for k in ("PIN_APP_SECRET", "PIN_KEY"):
        if env(k):
            text = text.replace(env(k), "***")
    text = re.sub(r"(access_token=)[^&\s\"']+", r"\1***", text)
    text = re.sub(r"pin[ar]_[A-Za-z0-9_.-]+", "***", text)
    return text[:400]


def call(method, url, **kw):
    timeout = kw.pop("timeout", 120)
    r = requests.request(method, url, timeout=timeout, **kw)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:300]}
    if r.status_code >= 400 or (isinstance(data, dict) and "error" in data):
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            err = err.get("error_user_msg") or err.get("message") or json.dumps(err)
        raise PostError(f"HTTP {r.status_code}: {err}")
    return data


def is_video(url):
    u = url.lower().split("?")[0]
    return "/video/upload/" in u or u.endswith((".mp4", ".mov", ".m4v", ".webm"))


def as_jpg(url):
    """Instagram only accepts JPEG images. Cloudinary converts on the fly."""
    if "res.cloudinary.com" in url and "/image/upload/" in url and "f_jpg" not in url:
        return url.replace("/image/upload/", "/image/upload/f_jpg,q_90/", 1)
    return url


def caption_of(p):
    cap = (p.get("caption") or "").strip()
    tags = (p.get("hashtags") or "").strip()
    return (cap + ("\n\n" + tags if tags else "")).strip()


# ---------------------------------------------------------------- Instagram

def ig_wait(container_id, tok, limit_s=900):
    t0 = time.time()
    while time.time() - t0 < limit_s:
        d = call("GET", f"{G}/{container_id}",
                 params={"fields": "status_code,status", "access_token": tok})
        code = d.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            raise PostError(f"Instagram could not process the media: {d.get('status', code)}")
        time.sleep(10)
    raise PostError("Instagram took too long to process the video")


def ig_container(uid, tok, **params):
    params["access_token"] = tok
    return call("POST", f"{G}/{uid}/media", data=params)["id"]


def post_instagram(p, uid, tok):
    media = p.get("media") or []
    if not media:
        raise PostError("No media attached")
    cap = caption_of(p)
    if len(media) == 1:
        url = media[0]
        if is_video(url):
            cid = ig_container(uid, tok, media_type="REELS", video_url=url,
                               caption=cap, share_to_feed="true")
        else:
            cid = ig_container(uid, tok, image_url=as_jpg(url), caption=cap)
        ig_wait(cid, tok)
    else:
        children = []
        for url in media[:10]:
            if is_video(url):
                c = ig_container(uid, tok, media_type="VIDEO", video_url=url, is_carousel_item="true")
            else:
                c = ig_container(uid, tok, image_url=as_jpg(url), is_carousel_item="true")
            children.append(c)
        for c in children:
            ig_wait(c, tok)
        cid = ig_container(uid, tok, media_type="CAROUSEL", children=",".join(children), caption=cap)
        ig_wait(cid, tok)
    media_id = call("POST", f"{G}/{uid}/media_publish",
                    data={"creation_id": cid, "access_token": tok})["id"]
    link = None
    try:
        link = call("GET", f"{G}/{media_id}",
                    params={"fields": "permalink", "access_token": tok}).get("permalink")
    except PostError:
        pass
    return {"id": media_id, "link": link}


def comment_instagram(target_id, text, tok):
    call("POST", f"{G}/{target_id}/comments", data={"message": text, "access_token": tok})


# ---------------------------------------------------------------- Facebook

def post_facebook(p, page, tok):
    media = p.get("media") or []
    cap = caption_of(p)
    if not media:
        d = call("POST", f"{G}/{page}/feed", data={"message": cap, "access_token": tok})
        return {"id": d["id"], "link": f"https://www.facebook.com/{d['id']}"}

    if is_video(media[0]):
        # Facebook Reel: start session, hand Meta the hosted file, publish.
        start = call("POST", f"{G}/{page}/video_reels",
                     json={"upload_phase": "start", "access_token": tok})
        vid = start["video_id"]
        call("POST", f"{RUPLOAD}/{vid}",
             headers={"Authorization": f"OAuth {tok}", "file_url": media[0]}, timeout=600)
        fin = call("POST", f"{G}/{page}/video_reels",
                   params={"access_token": tok, "video_id": vid, "upload_phase": "finish",
                           "video_state": "PUBLISHED", "description": cap})
        target = fin.get("post_id") or vid
        return {"id": target, "video_id": vid, "link": f"https://www.facebook.com/reel/{vid}"}

    images = [u for u in media if not is_video(u)]
    if len(images) == 1:
        d = call("POST", f"{G}/{page}/photos",
                 data={"url": images[0], "message": cap, "access_token": tok})
        pid = d.get("post_id") or d["id"]
        return {"id": pid, "link": f"https://www.facebook.com/{pid}"}

    # Several photos in one Facebook post.
    ids = []
    for u in images[:10]:
        d = call("POST", f"{G}/{page}/photos",
                 data={"url": u, "published": "false", "access_token": tok})
        ids.append(d["id"])
    data = {"message": cap, "access_token": tok}
    for i, fbid in enumerate(ids):
        data[f"attached_media[{i}]"] = json.dumps({"media_fbid": fbid})
    d = call("POST", f"{G}/{page}/feed", data=data)
    return {"id": d["id"], "link": f"https://www.facebook.com/{d['id']}"}


def comment_facebook(target_id, text, tok):
    call("POST", f"{G}/{target_id}/comments", data={"message": text, "access_token": tok})


# ---------------------------------------------------------------- YouTube

def yt_token():
    d = call("POST", "https://oauth2.googleapis.com/token", data={
        "client_id": env("YT_CLIENT_ID"), "client_secret": env("YT_CLIENT_SECRET"),
        "refresh_token": env("YT_REFRESH_TOKEN"), "grant_type": "refresh_token"})
    return d["access_token"]


def post_youtube(p, _id=None, _tok=None):
    video = next((u for u in (p.get("media") or []) if is_video(u)), None)
    if not video:
        raise PostError("YouTube needs a video")
    tok = yt_token()
    title = (p.get("title") or (p.get("caption") or "").strip().split("\n")[0] or p.get("id", "New video"))
    title = re.sub(r"[<>]", "", title)[:90].strip()
    if "#shorts" not in title.lower():
        title = (title[:90 - 8] + " #Shorts").strip()
    meta = {
        "snippet": {"title": title, "description": caption_of(p)[:4900], "categoryId": "22"},
        "status": {"privacyStatus": env("YT_PRIVACY") or "public", "selfDeclaredMadeForKids": False},
    }
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        with requests.get(video, stream=True, timeout=300) as r:
            r.raise_for_status()
            for chunk in r.iter_content(1 << 20):
                tmp.write(chunk)
        path = tmp.name
    size = os.path.getsize(path)
    init = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
        data=json.dumps(meta), timeout=60)
    if init.status_code >= 400 or "Location" not in init.headers:
        raise PostError(f"YouTube refused the upload: HTTP {init.status_code} {init.text[:200]}")
    with open(path, "rb") as f:
        up = requests.put(init.headers["Location"], data=f,
                          headers={"Content-Type": "video/mp4"}, timeout=900)
    os.unlink(path)
    if up.status_code >= 400:
        raise PostError(f"YouTube upload failed: HTTP {up.status_code} {up.text[:200]}")
    vid = up.json()["id"]
    return {"id": vid, "link": f"https://youtube.com/shorts/{vid}"}


def comment_youtube(video_id, text, _tok=None):
    tok = yt_token()
    call("POST", "https://www.googleapis.com/youtube/v3/commentThreads?part=snippet",
         headers={"Authorization": f"Bearer {tok}"},
         json={"snippet": {"videoId": video_id,
                           "topLevelComment": {"snippet": {"textOriginal": text}}}})


# ---------------------------------------------------------------- Pinterest

_PIN = {"tokens": None, "loaded": False, "changed": False}


def pin_tokens():
    if not _PIN["loaded"]:
        _PIN["tokens"] = pin.load_tokens()
        _PIN["loaded"] = True
    return _PIN["tokens"]


def pin_access():
    tokens = pin_tokens()
    if not tokens:
        raise PostError("Pinterest is not connected. Connect it in the Hub's Accounts tab.")
    try:
        tok, changed = pin.access_token(tokens)
    except pin.PinError as e:
        raise PostError(str(e)) from e
    _PIN["changed"] |= changed
    return tok


def post_pinterest(p, board_id, _tok=None):
    try:
        return pin.post_pin(p, board_id, pin_access())
    except pin.PinError as e:
        raise PostError(str(e)) from e


def keep_pinterest_alive():
    """Refresh before the 60-day refresh token runs out, even on quiet weeks."""
    if pin_tokens():
        try:
            pin_access()
        except PostError as e:
            print("Pinterest token refresh failed:", scrub(e))


# ---------------------------------------------------------------- main loop

POSTERS = {"fb": post_facebook, "ig": post_instagram, "yt": post_youtube, "pin": post_pinterest}
COMMENTERS = {"fb": comment_facebook, "ig": comment_instagram, "yt": comment_youtube}
_ACCOUNTS = None


def accounts():
    """ACCOUNTS secret: {"fb:<page id>": {"token": ...}, "ig:<ig id>": {"token": ...}}."""
    global _ACCOUNTS
    if _ACCOUNTS is None:
        try:
            raw = json.loads(env("ACCOUNTS") or "{}")
            _ACCOUNTS = {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("token")}
        except json.JSONDecodeError:
            print("ACCOUNTS secret is not valid JSON - reconnect in the Hub")
            _ACCOUNTS = {}
    return _ACCOUNTS


def linked_via():
    """accounts.json entries with "via": an Instagram linked to a connected Facebook Page.
    Posts use that Page's token until the Instagram is ticked in the Hub itself."""
    out = {}
    for a in load(os.path.join(ROOT, "accounts.json"), []):
        if isinstance(a, dict) and a.get("via") and a.get("key"):
            out[a["key"]] = a["via"]
    return out


def token_for(key):
    tok = accounts().get(key, {}).get("token")
    if not tok and key in linked_via():
        tok = accounts().get(linked_via()[key], {}).get("token")
    return tok


def connected():
    live = set(accounts())
    for key, via in linked_via().items():
        if via in live:
            live.add(key)
    if env("YT_CLIENT_ID") and env("YT_CLIENT_SECRET") and env("YT_REFRESH_TOKEN"):
        live.add("yt")
    if pin_tokens():
        for a in load(os.path.join(ROOT, "accounts.json"), []):
            if str(a.get("key", "")).startswith("pin:"):
                live.add(a["key"])
    return live


def split_key(key):
    kind, _, ident = key.partition(":")
    return kind, ident


def try_comment(plat, s, text):
    kind, _ = split_key(plat)
    try:
        # Facebook reels take comments on the video, not on the reel post id.
        COMMENTERS[kind](s.get("video_id") or s["id"], text, token_for(plat))
        s["comment"] = "done"
        s.pop("comment_error", None)
    except Exception as e:  # noqa: BLE001 - any failure is retried next run
        s["comment_tries"] = s.get("comment_tries", 0) + 1
        s["comment"] = "failed" if s["comment_tries"] >= MAX_COMMENT_TRIES else "pending"
        s["comment_error"] = scrub(e)


def run(queue, status, t, live=None):
    """Process due posts. Returns True if status changed."""
    live = connected() if live is None else live
    changed = False
    started = time.time()
    posts = [p for p in queue.get("posts", []) if isinstance(p, dict) and p.get("id") and p.get("when")]
    posts.sort(key=lambda p: str(p["when"]))
    for p in posts:
        if p.get("paused"):
            continue
        try:
            when = parse_when(p["when"])
        except ValueError:
            continue
        if when > t:
            continue
        st = status.setdefault(p["id"], {})
        first_comment = (p.get("first_comment") or "").strip()
        for plat in p.get("platforms", []):
            kind, ident = split_key(plat)
            if kind not in POSTERS:
                continue
            s = st.setdefault(plat, {"state": "waiting", "tries": 0})
            state = s.get("state")

            if state == "posted":
                if first_comment and s.get("comment") == "pending" and s.get("id"):
                    try_comment(plat, s, first_comment)
                    changed = True
                continue
            if state in ("failed", "missed"):
                continue
            if plat not in live:
                if state != "not_connected":
                    s["state"] = "not_connected"
                    changed = True
                continue
            if (t - when).total_seconds() > LATE_LIMIT_H * 3600 and s.get("tries", 0) == 0:
                s.update(state="missed", at=stamp(),
                         error=f"Robot was more than {LATE_LIMIT_H}h late. Reschedule it in the Hub.")
                changed = True
                continue
            if time.time() - started > RUN_BUDGET_S:
                return changed  # next run picks up the rest

            s["tries"] = s.get("tries", 0) + 1
            try:
                res = POSTERS[kind](p, ident, token_for(plat))
                s.update(state="posted", at=stamp(), id=res["id"], link=res.get("link"))
                if res.get("video_id"):
                    s["video_id"] = res["video_id"]
                s.pop("error", None)
                if first_comment and kind == "pin":
                    s["comment"] = "skipped"  # Pinterest's API has no comments
                elif first_comment:
                    s["comment"] = "pending"
                    if kind != "fb" or not res.get("video_id"):
                        try_comment(plat, s, first_comment)
                print(f"OK   {p['id']} -> {plat}: {res.get('link')}")
            except Exception as e:  # noqa: BLE001
                s["error"] = scrub(e)
                s["state"] = "failed" if s["tries"] >= MAX_TRIES else "retrying"
                s["at"] = stamp()
                print(f"FAIL {p['id']} -> {plat}: {s['error']}")
            changed = True
    return changed


def run_actions(queue, status):
    """One-off jobs from queue.json "actions": list_posts / page_info / delete_post on a Facebook Page.
    Each action runs once; its result is stored in status["_actions"][id]."""
    done = status.setdefault("_actions", {})
    changed = False
    for a in queue.get("actions", []):
        aid, acc = a.get("id"), a.get("account", "")
        if not aid or aid in done:
            continue
        tok = token_for(acc)
        kind, ident = split_key(acc)
        res = {"at": stamp()}
        try:
            if a.get("type") == "ig_info" and tok and kind == "ig":
                d = call("GET", f"{G}/{ident}", params={"fields": "id,username,media_count", "access_token": tok})
                res.update(state="done", info=d)
                done[aid] = res
                changed = True
                print(f"ACTION {aid}: {res['state']}")
                continue
            if not tok or kind != "fb":
                raise PostError("Account not connected or not a Facebook Page")
            if a.get("type") == "list_posts":
                items, url = [], f"{G}/{ident}/posts"
                params = {"fields": "id,message,created_time,permalink_url", "limit": 100, "access_token": tok}
                while url and len(items) < 300:
                    d = call("GET", url, params=params)
                    items += [{"id": x["id"], "when": x.get("created_time"), "link": x.get("permalink_url"),
                               "text": (x.get("message") or "")[:160]} for x in d.get("data", [])]
                    url, params = d.get("paging", {}).get("next"), None
                res.update(state="done", posts=items)
            elif a.get("type") == "page_info":
                d = call("GET", f"{G}/{ident}", params={
                    "fields": "name,instagram_business_account{id,username,name,media_count},"
                              "connected_instagram_account{id,username}",
                    "access_token": tok})
                res.update(state="done", info=d)
            elif a.get("type") == "delete_post":
                call("DELETE", f"{G}/{a['post_id']}", params={"access_token": tok})
                res.update(state="done", deleted=a["post_id"])
            else:
                raise PostError("Unknown action")
        except Exception as e:  # noqa: BLE001
            res.update(state="failed", error=scrub(e))
        done[aid] = res
        changed = True
        print(f"ACTION {aid}: {res['state']}")
    return changed


def main():
    queue = load(QUEUE, {"posts": []})
    status = load(STATUS, {})
    live = connected()
    print("Connected:", ", ".join(sorted(live)) or "nothing yet")
    acted = run_actions(queue, status)
    keep_pinterest_alive()
    if run(queue, status, now(), live) or acted:
        save(STATUS, status)
        print("status.json updated")
    else:
        print("Nothing due")
    return 0


if __name__ == "__main__":
    sys.exit(main())
