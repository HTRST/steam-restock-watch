#!/usr/bin/env python3
"""Steam Wallet MY restock watcher.

Read-only, standard-library only. Each run is a point-in-time snapshot;
the state file carries history across runs. An external scheduler provides
the cadence. No /api/, no /_next/data, no form submission, no login bypass.
"""

import json
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

UA = os.getenv("WATCH_UA", "Mozilla/5.0 (compatible; RestockWatch/1.0; read-only)")

CFG = {
    "url": os.getenv("WATCH_URL", "https://easygamingportal.com/en/cards/steam-wallet-my"),
    "denoms": [float(x.strip()) for x in os.getenv("WATCH_DENOMS", "8,24").split(",") if x.strip()],
    "confirmations": int(os.getenv("WATCH_CONFIRMATIONS", "2")),
    "cooldown_min": int(os.getenv("WATCH_COOLDOWN_MINUTES", "30")),
    "expected_tiles": int(os.getenv("WATCH_EXPECTED_TILES", "11")),
    "max_attempts": int(os.getenv("WATCH_MAX_ATTEMPTS", "2")),
    "timeout": int(os.getenv("WATCH_TIMEOUT_SEC", "10")),
    "backoff": int(os.getenv("WATCH_BACKOFF_SEC", "4")),
    "alert_soldout": os.getenv("WATCH_ALERT_ON_SOLDOUT", "0") == "1",
    "alert_system": os.getenv("WATCH_ALERT_ON_SYSTEM", "1") == "1",
    "channels": [c.strip() for c in os.getenv("WATCH_CHANNELS", "").split(",") if c.strip()],
}

STATE_PATH = os.getenv("WATCH_STATE_PATH", "state.json")
TILE_RE = re.compile(r"<button\b[^>]*\bdata-denom-tile\b[^>]*>.*?</button>", re.S | re.I)
NEG_WORDS = ("out of stock", "sold out", "unavailable", "coming soon", "not available", "缺货", "售罄", "补货中")


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log(msg):
    print("[%s] %s" % (now_iso(), msg), flush=True)


def load_state():
    if not os.path.exists(STATE_PATH):
        return {"version": 1, "denoms": {}, "fingerprint": {}}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log("state load failed (%s), starting fresh" % e)
        return {"version": 1, "denoms": {}, "fingerprint": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_PATH)


def fetch_html():
    last = None
    for attempt in range(CFG["max_attempts"]):
        try:
            req = urllib.request.Request(
                CFG["url"],
                headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"},
            )
            with urllib.request.urlopen(req, timeout=CFG["timeout"]) as r:
                return r.status, r.geturl(), r.read().decode("utf-8", "replace"), None
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
            if attempt + 1 < CFG["max_attempts"]:
                time.sleep(CFG["backoff"] * (attempt + 1))
    return None, None, None, last


def denom_of(tile):
    m = re.search(r"title=\"([^\"]+)\"", tile)
    text = m.group(1) if m else re.sub(r"<[^>]+>", " ", tile)
    text = text.replace("\xa0", " ")
    m = re.search(r"RM\s*(\d+(?:\.\d+)?)", text, re.I)
    return float(m.group(1)) if m else None


def attrs_of(tile):
    m = re.match(r"<button\b([^>]*)>", tile, re.S | re.I)
    return m.group(1) if m else ""


def classify(tile):
    attrs = attrs_of(tile)
    body = re.sub(r"<[^>]+>", " ", tile).replace("\xa0", " ").lower()
    hard = []
    if "data-denom-tile-sold-out" in attrs:
        hard.append("data-denom-tile-sold-out")
    if re.search(r"aria-disabled\s*=\s*\"true\"", attrs, re.I):
        hard.append("aria-disabled=true")
    if re.search(r"(?<![\w-])disabled(?=[\s=>/])", attrs, re.I):
        hard.append("disabled")
    if re.search(r"tabindex\s*=\s*\"-1\"", attrs):
        hard.append("tabindex=-1")
    if "data-sold-out-fade" in tile:
        hard.append("data-sold-out-fade")
    neg = [w for w in NEG_WORDS if w in body]
    if hard or neg:
        return "sold_out", {"hard": hard, "neg": neg}
    return "available", {"hard": [], "neg": []}


def parse_tiles(html):
    tiles = TILE_RE.findall(html)
    out = {}
    for t in tiles:
        d = denom_of(t)
        if d is None:
            continue
        st, ev = classify(t)
        out["%g" % d] = {"state": st, "evidence": ev}
    fingerprint = {
        "tile_count": len(tiles),
        "sold_out_count": sum(1 for t in tiles if "data-denom-tile-sold-out" in attrs_of(t)),
    }
    return out, fingerprint


def within_cooldown(rec):
    ts = rec.get("last_notified_at")
    if not ts:
        return False
    try:
        t = datetime.fromisoformat(ts)
        return datetime.now(t.tzinfo) - t < timedelta(minutes=CFG["cooldown_min"])
    except Exception:
        return False


def evaluate(observed, fingerprint, state):
    alerts = []
    changed = False
    prev_fp = state.get("fingerprint", {})
    fp_changed = bool(prev_fp) and prev_fp != fingerprint
    if fp_changed:
        log("page fingerprint changed: %s -> %s" % (prev_fp, fingerprint))

    for d in CFG["denoms"]:
        key = "%g" % d
        rec = state["denoms"].setdefault(key, {
            "state": None, "pending": 0, "last_notified_state": None, "last_notified_at": None,
        })
        old_state = rec["state"]
        old_pending = rec["pending"]
        obs = observed.get(key)

        if obs is None:
            rec["state"] = "unknown"
            rec["pending"] = 0
            if CFG["alert_system"] and rec.get("last_notified_state") != "structure_changed":
                alerts.append(("system",
                    "面额 %s 的磁贴未找到，页面结构可能已变化；本次按“未取得”处理，不判缺货。" % key))
                rec["last_notified_state"] = "structure_changed"
        elif obs["state"] == "available":
            if rec.get("last_notified_state") == "available":
                rec["pending"] = 0
                rec["state"] = "available"
            else:
                rec["pending"] += 1
                if rec["pending"] >= CFG["confirmations"]:
                    if within_cooldown(rec):
                        log("%s available but within cooldown, suppressed" % key)
                        rec["state"] = "available"
                    else:
                        ev = obs["evidence"]
                        alerts.append(("restock",
                            "补货：RM %s 面额磁贴已可点选（连续 %d 次确认）。\n"
                            "证据：售罄标记 %s，缺货关键词 %s。\n"
                            "页面：%s\n"
                            "说明：这是时点快照，请点开页面复核后再下单。" % (
                                key, rec["pending"], ev["hard"] or "无", ev["neg"] or "无", CFG["url"])))
                        rec["state"] = "available"
                        rec["last_notified_state"] = "available"
                        rec["last_notified_at"] = now_iso()
                        rec["pending"] = 0
                else:
                    rec["state"] = "pending"
        else:
            rec["pending"] = 0
            rec["state"] = "sold_out"
            if old_state == "available" and CFG["alert_soldout"] and rec.get("last_notified_state") != "sold_out":
                alerts.append(("soldout", "RM %s 重新售罄（此前已报补货）。" % key))
                rec["last_notified_state"] = "sold_out"
                rec["last_notified_at"] = now_iso()

        if rec["state"] != old_state or rec["pending"] != old_pending:
            changed = True

    if fp_changed and CFG["alert_system"]:
        alerts.append(("system",
            "页面结构指纹变化：%s -> %s。已按新结构解析，建议人工复核提取规则。" % (prev_fp, fingerprint)))

    state["fingerprint"] = fingerprint
    return alerts, changed


def post_json(url, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=CFG["timeout"]) as r:
        return r.status


def notify(kind, text):
    title = {"restock": "补货提醒", "soldout": "售罄提醒", "system": "盯守系统告警"}.get(kind, "盯守通知")
    message = "[%s] %s" % (title, text)
    for ch in CFG["channels"]:
        try:
            if ch == "telegram":
                token = os.environ["TELEGRAM_BOT_TOKEN"]
                cid = os.environ["TELEGRAM_CHAT_ID"]
                url = "https://api.telegram.org/bot%s/sendMessage" % token
                post_json(url, {"chat_id": cid, "text": message})
            elif ch == "discord":
                post_json(os.environ["DISCORD_WEBHOOK_URL"], {"content": message})
            elif ch == "email":
                msg = EmailMessage()
                msg["Subject"] = title
                msg["From"] = os.environ["MAIL_FROM"]
                msg["To"] = os.environ["MAIL_TO"]
                msg.set_content(message)
                host = os.environ["SMTP_HOST"]
                port = int(os.environ.get("SMTP_PORT", "465"))
                user = os.environ.get("SMTP_USER", "")
                pwd = os.environ.get("SMTP_PASS", "")
                if port == 465:
                    with smtplib.SMTP_SSL(host, port, timeout=CFG["timeout"]) as s:
                        if user:
                            s.login(user, pwd)
                        s.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=CFG["timeout"]) as s:
                        s.starttls()
                        if user:
                            s.login(user, pwd)
                        s.send_message(msg)
            else:
                log("unknown channel: %s" % ch)
                continue
            log("notified via %s" % ch)
        except Exception as e:
            log("notify failed (%s): %s" % (ch, e))


def main():
    if "--test-notify" in sys.argv:
        if not CFG["channels"]:
            log("no channel configured, set WATCH_CHANNELS=email")
        notify("system", "这是一条测试通知：邮件通道已连通，盯守程序可以正常告警。")
        return 0
    state = load_state()
    status, final_url, html, err = fetch_html()
    if err:
        log("fetch failed after %d attempts: %s" % (CFG["max_attempts"], err))
        for kind, text in evaluate({}, {}, state):
            notify(kind, text)
        save_state(state)
        return 1
    if status != 200:
        log("unexpected HTTP %s" % status)
        if CFG["alert_system"]:
            notify("system", "目标页返回 HTTP %s，本次未取得状态。" % status)
        save_state(state)
        return 1
    if final_url.rstrip("/") != CFG["url"].rstrip("/"):
        log("redirected to %s" % final_url)
        if CFG["alert_system"]:
            notify("system", "目标页跳转到 %s，请确认盯点是否仍有效。" % final_url)

    observed, fingerprint = parse_tiles(html)
    log("parsed %d tiles, target states: %s" % (
        fingerprint["tile_count"],
        {k: observed.get(k, {}).get("state", "missing") for k in ["%g" % d for d in CFG["denoms"]]},
    ))
    alerts, changed = evaluate(observed, fingerprint, state)
    for kind, text in alerts:
        notify(kind, text)
    if changed:
        save_state(state)
        log("state saved")
    else:
        log("no state change, state file untouched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
