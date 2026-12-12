"""Pinterest support for the Sage Post Robot.

Secrets (set by the Hub, never stored in files):
  PIN_APP_ID, PIN_APP_SECRET  - the Pinterest developer app
  PIN_KEY                     - key that encrypts pinterest.enc
  PIN_ENV                     - "sandbox" (Trial access, pins visible only to you)
                                or "production" (Standard access, public pins)
  PIN_CODE                    - one-time sign-in code, used only by pinterest_connect.py

Pinterest replaces the refresh token on every refresh, so the current token pair
lives encrypted in pinterest.enc in the repo and is rewritten after each refresh.
Only the robot can read it (it needs PIN_KEY).
"""
import base64
import json
import os
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_FILE = os.path.join(ROOT, "pinterest.enc")
SCOPES = "boards:read,boards:write,pins:read,pins:write,user_accounts:read"

REFRESH_AFTER_S = 20 * 86400        # access token lasts 30 days; refresh at 20
REFRESH_TOKEN_MARGIN_S = 30 * 86400  # keep the 60-day refresh token alive


class PinError(Exception):
    pass


def env(name):
    return os.environ.get(name, "").strip()


def api_base():
    return "https://api-sandbox.pinterest.com/v5" if env("PIN_ENV") != "production" else "https://api.pinterest.com/v5"


def configured():
    return bool(env("PIN_APP_ID") and env("PIN_APP_SECRET") and env("PIN_KEY"))


def _fernet():
    from cryptography.fernet import Fernet  # installed by the workflow
    return Fernet(env("PIN_KEY").encode())


def load_tokens():
    if not configured() or not os.path.exists(TOKEN_FILE):
        return None
    try:
        with open(TOKEN_FILE, "rb") as f:
            return json.loads(_fernet().decrypt(f.read().strip()))
    except Exception:  # noqa: BLE001 - wrong key or damaged file: reconnect in the Hub
        return None


def save_tokens(tok):
    with open(TOKEN_FILE, "wb") as f:
        f.write(_fernet().encrypt(json.dumps(tok).encode()) + b"\n")


def _call(method, path, tok=None, **kw):
    url = path if path.startswith("http") else api_base() + path
    headers = kw.pop("headers", {})
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    r = requests.request(method, url, headers=headers, timeout=kw.pop("timeout", 120), **kw)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:300]}
    if r.status_code >= 400:
        msg = data.get("message") if isinstance(data, dict) else None
        code = data.get("code") if isinstance(data, dict) else None
        if code == 29:
            msg = ("Your Pinterest app only has Trial access, which can't make public pins. "
                   "Switch the Hub to Sandbox, or request Standard access.")
        raise PinError(f"Pinterest HTTP {r.status_code}: {msg or str(data)[:200]}")
    return data


def _token_request(form):
    basic = base64.b64encode(f"{env('PIN_APP_ID')}:{env('PIN_APP_SECRET')}".encode()).decode()
    d = _call("POST", "/oauth/token", headers={"Authorization": f"Basic {basic}"}, data=form)
    t = int(time.time())
    return {
        "access_token": d["access_token"],
        "access_at": t,
        "refresh_token": d.get("refresh_token"),
        "refresh_expires_at": d.get("refresh_token_expires_at") or (t + int(d.get("refresh_token_expires_in") or 0)),
        "env": env("PIN_ENV") or "sandbox",
    }


def exchange_code(code, redirect_uri):
    return _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})


def access_token(tokens):
    """Returns (access_token, changed). Refreshes and rotates when due."""
    now = int(time.time())
    due = now - tokens.get("access_at", 0) > REFRESH_AFTER_S or \
        tokens.get("refresh_expires_at", 0) - now < REFRESH_TOKEN_MARGIN_S
    if not due:
        return tokens["access_token"], False
    if not tokens.get("refresh_token"):
        raise PinError("Pinterest sign-in has run out. Reconnect Pinterest in the Hub.")
    new = _token_request({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})
    new["refresh_token"] = new["refresh_token"] or tokens["refresh_token"]
    tokens.clear()
    tokens.update(new)
    save_tokens(tokens)
    return tokens["access_token"], True


def list_boards(tok):
    out, bookmark = [], None
    for _ in range(40):
        params = {"page_size": 250}
        if bookmark:
            params["bookmark"] = bookmark
        d = _call("GET", "/boards", tok, params=params)
        out += [{"id": b["id"], "name": b.get("name", b["id"])} for b in d.get("items", [])]
        bookmark = d.get("bookmark")
        if not bookmark:
            break
    return out


def username(tok):
    try:
        return _call("GET", "/user_account", tok).get("username")
    except PinError:
        return None


# ---------------------------------------------------------------- posting

def _is_video(url):
    u = url.lower().split("?")[0]
    return "/video/upload/" in u or u.endswith((".mp4", ".mov", ".m4v", ".webm"))


def _cover_for(p, video):
    if p.get("pin_cover"):
        return p["pin_cover"]
    for u in (p.get("media") or [])[1:]:
        if not _is_video(u):
            return u
    if "res.cloudinary.com" in video and "/video/upload/" in video:
        return video.replace("/video/upload/", "/video/upload/so_1,f_jpg/", 1).rsplit(".", 1)[0] + ".jpg"
    raise PinError("A video pin needs a cover image. Add one in the Pinterest cover box, "
                   "or add an image after the video.")


def _upload_video(url, tok):
    reg = _call("POST", "/media", tok, json={"media_type": "video"})
    media_id = reg["media_id"]
    with requests.get(url, stream=True, timeout=300) as r:
        r.raise_for_status()
        content = r.content
    up = requests.post(reg["upload_url"], data=reg.get("upload_parameters") or {},
                       files={"file": ("video.mp4", content, "video/mp4")}, timeout=600)
    if up.status_code >= 300:
        raise PinError(f"Pinterest video upload failed: HTTP {up.status_code}")
    for _ in range(90):  # up to ~15 minutes
        st = _call("GET", f"/media/{media_id}", tok).get("status")
        if st == "succeeded":
            return media_id
        if st == "failed":
            raise PinError("Pinterest could not process the video")
        time.sleep(10)
    raise PinError("Pinterest took too long to process the video")


def post_pin(p, board_id, tok):
    media = p.get("media") or []
    if not media:
        raise PinError("Pinterest needs an image or a video")
    cap = (p.get("caption") or "").strip()
    tags = (p.get("hashtags") or "").strip()
    desc = (cap + ("\n\n" + tags if tags else "")).strip()[:800]
    title = (p.get("pin_title") or p.get("title") or cap.split("\n")[0] or p.get("id", ""))[:100]
    body = {"board_id": board_id, "title": title, "description": desc}
    if p.get("pin_link"):
        body["link"] = p["pin_link"][:2048]
    if p.get("pin_alt"):
        body["alt_text"] = p["pin_alt"][:500]

    if _is_video(media[0]):
        if env("PIN_ENV") != "production":
            raise PinError("Pinterest's sandbox can't make video pins. Use an image until Standard access comes through.")
        body["media_source"] = {"source_type": "video_id", "media_id": _upload_video(media[0], tok),
                                "cover_image_url": _cover_for(p, media[0])}
    else:
        images = [u for u in media if not _is_video(u)]
        if len(images) == 1:
            body["media_source"] = {"source_type": "image_url", "url": images[0]}
        else:
            body["media_source"] = {"source_type": "multiple_image_urls",
                                    "items": [{"url": u} for u in images[:5]]}
    d = _call("POST", "/pins", tok, json=body)
    return {"id": d["id"], "link": f"https://www.pinterest.com/pin/{d['id']}/"}
