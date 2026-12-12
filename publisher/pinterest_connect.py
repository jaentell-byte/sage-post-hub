#!/usr/bin/env python3
"""Finish connecting Pinterest (run by the "Connect Pinterest" workflow).

Swaps the one-time sign-in code (PIN_CODE secret) for tokens, saves them encrypted
in pinterest.enc, and lists your boards in accounts.json so the Hub can show them.
The result goes to status.json under "_pinterest" for the Hub to read.
"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pinterest as pin  # noqa: E402

ROOT = pin.ROOT
ACCOUNTS = os.path.join(ROOT, "accounts.json")
STATUS = os.path.join(ROOT, "status.json")


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, data, **kw):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, **kw)
        f.write("\n")


def scrub(text):
    text = str(text)
    for k in ("PIN_CODE", "PIN_APP_SECRET", "PIN_KEY"):
        if pin.env(k):
            text = text.replace(pin.env(k), "***")
    return text[:300]


def main():
    status = load(STATUS, {})
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if not pin.configured() or not pin.env("PIN_CODE"):
            raise pin.PinError("Pinterest app details are missing. Start again from the Hub's Accounts tab.")
        redirect = os.environ.get("REDIRECT_URI", "").strip()
        tokens = pin.exchange_code(pin.env("PIN_CODE"), redirect)
        pin.save_tokens(tokens)
        tok = tokens["access_token"]
        boards = pin.list_boards(tok)
        if not boards and tokens["env"] != "production":
            # Sandbox starts empty: make one test board (visible only to you).
            b = pin._call("POST", "/boards", tok, json={"name": "Sage Post Hub test", "privacy": "PUBLIC"})
            boards = [{"id": b["id"], "name": b.get("name", "Sage Post Hub test")}]
        user = pin.username(tok)
        accounts = [a for a in load(ACCOUNTS, []) if a.get("platform") != "pinterest"]
        new = [{"key": f"pin:{b['id']}", "platform": "pinterest", "name": f"Pinterest: {b['name']}"} for b in boards]
        at = next((i for i, a in enumerate(accounts) if a.get("key") == "tiktok"), len(accounts))
        accounts[at:at] = new
        save(ACCOUNTS, accounts)
        status["_pinterest"] = {"state": "connected", "at": stamp, "env": tokens["env"],
                                "user": user, "boards": len(boards)}
        print(f"Pinterest connected ({tokens['env']}): {len(boards)} boards")
    except Exception as e:  # noqa: BLE001
        status["_pinterest"] = {"state": "failed", "at": stamp, "error": scrub(e)}
        print("Pinterest connect failed:", scrub(e))
    save(STATUS, status, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
