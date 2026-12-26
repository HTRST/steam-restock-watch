#!/usr/bin/env python3
"""Easy Gaming Portal watcher.

Two watch points, one run:
1. Steam Wallet MY (RM8 / RM24) restock on the public card page.
2. DuitNow QR maintenance status on the account reload page (uses the
   user's own shell-account session cookie, read-only page fetch).

Read-only, standard-library only. Each run is a point-in-time snapshot;
the state file carries history across runs. An external scheduler provides
the cadence. No /api/, no /_next/data, no form submission, no login bypass.
"""

import html as htmllib
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

UA = os.getenv("WATCH_UA", "Mozilla/5.0 (compatible; RestockWatch/1.0; read-only)")

CFG = {
    "url": os.getenv("WATCH_URL", "https://easygamingportal.com/en/cards/steam-wallet-my"),
    "denoms": [float(x.strip()) for x in os.getenv("WATCH_DENOMS", "8,24").split(",") if x.strip()],
    "confirmations": int(os.getenv("WATCH_CONFIRMATIONS", "1")),
    "cooldown_min": int(os.getenv("WATCH_COOLDOWN_MINUTES", "30")),
    "expected_tiles": int(os.getenv("WATCH_EXPECTED_TILES", "11")),
    "max_attempts": int(os.getenv("WATCH_MAX_ATTEMPTS", "2")),
    "timeout": int(os.getenv("WATCH_TIMEOUT_SEC", "10")),
    "backoff": int(os.getenv("WATCH_BACKOFF_SEC", "4")),
    "alert_soldout": os.getenv("WATCH_ALERT_ON_SOLDOUT", "0") == "1",
    "alert_system": os.getenv("WATCH_ALERT_ON_SYSTEM", "1") == "1",
    "channels": [c.strip() for c in os.getenv("WATCH_CHANNELS", "").split(",") if c.strip()],
    # --- DuitNow QR maintenance watch (account reload page, needs EGP_COOKIE) ---
    "duitnow": os.getenv("WATCH_DUITNOW", "1") == "1",
    "dn_url": os.getenv("WATCH_DUITNOW_URL", "https://easygamingportal.com/en/account/reload"),
    "dn_interval": int(os.getenv("WATCH_DUITNOW_INTERVAL_MIN", "15")),
    "dn_err_cooldown": int(os.getenv("WATCH_ERROR_COOLDOWN_MIN", "360")),
    "dn_alert_maint": os.getenv("WATCH_ALERT_ON_DUITNOW_MAINT", "0") == "1",
    "dn_timeout": int(os.getenv("WATCH_DUITNOW_TIMEOUT_SEC", "15")),
    "dn_ua": os.getenv(
        "WATCH_EGP_UA",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    ),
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
            if CFG["alert_system"] and not rec.get("tile_missing_alerted"):
                alerts.append(("system",
                    "面额 %s 的磁贴未找到，页面结构可能已变化；本次按“未取得”处理，不判缺货。" % key))
                rec["tile_missing_alerted"] = True
        elif obs["state"] == "available":
            rec["tile_missing_alerted"] = False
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
                        how = "单次命中即报" if CFG["confirmations"] <= 1 else "连续 %d 次确认" % rec["pending"]
                        alerts.append(("restock",
                            "补货：RM %s 面额磁贴已可点选（%s）。\n"
                            "证据：售罄标记 %s，缺货关键词 %s。\n"
                            "页面：%s\n"
                            "说明：这是时点快照，请点开页面复核后再下单。" % (
                                key, how, ev["hard"] or "无", ev["neg"] or "无", CFG["url"])))
                        rec["state"] = "available"
                        rec["last_notified_state"] = "available"
                        rec["last_notified_at"] = now_iso()
                        rec["pending"] = 0
                else:
                    rec["state"] = "pending"
        else:
            rec["pending"] = 0
            rec["state"] = "sold_out"
            rec["tile_missing_alerted"] = False
            if CFG["alert_soldout"] and rec.get("last_notified_state") != "sold_out":
                alerts.append(("soldout", "RM %s 重新售罄（此前已报补货）。" % key))
                rec["last_notified_at"] = now_iso()
            # 关键：售罄即重置“已通知状态”，这样下次补货会重新触发提醒
            rec["last_notified_state"] = "sold_out"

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
    title = {
        "restock": "补货提醒",
        "soldout": "售罄提醒",
        "duitnow_available": "DuitNow 可用提醒",
        "duitnow_maintenance": "DuitNow 维护提醒",
        "system": "盯守系统告警",
    }.get(kind, "盯守通知")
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


# ---------------------------------------------------------------------------
# DuitNow QR maintenance watch (account reload page)
# ---------------------------------------------------------------------------

DUITNOW_RE = re.compile(r"duitnow", re.I)
DN_MAINT_WORDS = (
    "under maintenance", "maintenance", "temporarily unavailable", "unavailable",
    "not available", "out of service", "suspended", "paused", "disabled",
    "维护", "暫停", "暂停", "不可用",
)
DN_DISABLED_RE = re.compile(
    r"aria-disabled\s*=\s*[\"']?true|(?<![\w-])disabled(?=[\s=>/])|data-disabled"
    r"|data-maintenance|pointer-events-none|cursor-not-allowed"
    r"|\"maintenance\"\s*:\s*true|\"status\"\s*:\s*\"maintenance\"",
    re.I,
)


def visible_text(html):
    s = re.sub(
        r"<script\b[\s\S]*?</script>|<style\b[\s\S]*?</style>|<noscript\b[\s\S]*?</noscript>",
        " ", html, flags=re.I,
    )
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s)


def cooldown_ok(ts, minutes):
    if not ts:
        return True
    try:
        t = datetime.fromisoformat(ts)
        return datetime.now(t.tzinfo) - t >= timedelta(minutes=minutes)
    except Exception:
        return True


def duitnow_due(state):
    ts = (state.get("duitnow") or {}).get("last_checked_at")
    if not ts:
        return True
    return cooldown_ok(ts, CFG["dn_interval"])


def fetch_duitnow(cookie):
    last = None
    for attempt in range(CFG["max_attempts"]):
        try:
            req = urllib.request.Request(
                CFG["dn_url"],
                headers={
                    "User-Agent": CFG["dn_ua"],
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-MY,en;q=0.9,zh-CN;q=0.8",
                    "Referer": "https://easygamingportal.com/en",
                    "Cookie": cookie,
                },
            )
            with urllib.request.urlopen(req, timeout=CFG["dn_timeout"]) as r:
                return r.status, r.geturl(), r.read().decode("utf-8", "replace"), None
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            if e.code in (401, 403):
                break
            if attempt + 1 < CFG["max_attempts"]:
                time.sleep(CFG["backoff"] * (attempt + 1))
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
            if attempt + 1 < CFG["max_attempts"]:
                time.sleep(CFG["backoff"] * (attempt + 1))
    return None, None, None, last


def analyze_duitnow(html):
    """Return (state, evidence).

    States: available / maintenance / session_expired / unknown.
    Text layer rules (visible first-screen words win over attributes).
    """
    vis = visible_text(html)
    vh = [m.start() for m in DUITNOW_RE.finditer(vis)]
    rh = [m.start() for m in DUITNOW_RE.finditer(html)]
    gate = ("data-account-sign-in-gate" in html) or ("AccountSignInGate" in html)
    info = {"vis_hits": len(vh), "raw_hits": len(rh), "gate": gate}

    if not rh:
        return ("session_expired" if gate else "unknown"), {"hard": [], "neg": [], **info}

    hard, neg = [], []
    for i in vh:
        w = vis[max(0, i - 140): i + 180].lower()
        for kw in DN_MAINT_WORDS:
            if kw in w and kw not in neg:
                neg.append(kw)
    for i in rh:
        w = html[max(0, i - 300): i + 300]
        for m in DN_DISABLED_RE.finditer(w):
            tok = re.sub(r"\s+", " ", m.group(0)).lower()
            if tok not in hard:
                hard.append(tok)
        if not vh:
            # 只有结构化载荷里出现 DuitNow 时，用原始窗口文字兜底
            wl = w.lower()
            for kw in DN_MAINT_WORDS:
                if kw in wl and kw not in neg:
                    neg.append(kw)

    st = "maintenance" if (neg or hard) else "available"
    return st, {"hard": hard[:5], "neg": neg[:5], **info}


def evaluate_duitnow(obs_state, evidence, state):
    alerts = []
    rec = state.setdefault("duitnow", {})
    prev = rec.get("state")
    rec["last_checked_at"] = now_iso()

    if obs_state == "available":
        if prev != "available":
            if cooldown_ok(rec.get("last_available_alert_at"), CFG["cooldown_min"]):
                alerts.append(("duitnow_available",
                    "DuitNow QR 当前可用（不处于维护状态）：Top Up 页已可选到该支付方式。\n"
                    "证据：可见命中 %d 处 / 原始命中 %d 处；维护关键词 %s；禁用或维护标记 %s。\n"
                    "页面：%s\n"
                    "说明：这是时点快照，下单前请点开页面复核。" % (
                        evidence["vis_hits"], evidence["raw_hits"],
                        evidence["neg"] or "无", evidence["hard"] or "无", CFG["dn_url"])))
                rec["last_available_alert_at"] = now_iso()
            else:
                log("duitnow available but within cooldown, suppressed")
        rec["state"] = "available"

    elif obs_state == "maintenance":
        if prev != "maintenance" and CFG["dn_alert_maint"] and cooldown_ok(
            rec.get("last_maintenance_alert_at"), CFG["cooldown_min"]
        ):
            alerts.append(("duitnow_maintenance",
                "DuitNow QR 处于维护或不可用状态。\n"
                "证据：维护关键词 %s；禁用或维护标记 %s；可见命中 %d 处。\n"
                "页面：%s" % (
                    evidence["neg"] or "无", evidence["hard"] or "无",
                    evidence["vis_hits"], CFG["dn_url"])))
            rec["last_maintenance_alert_at"] = now_iso()
        rec["state"] = "maintenance"

    else:  # session_expired / unknown / fetch_failed
        if cooldown_ok(rec.get("last_error_alert_at"), CFG["dn_err_cooldown"]):
            if obs_state == "session_expired":
                text = ("盯守异常：DuitNow 盯守的登录态已失效（reload 页只返回登录门，未见 DuitNow 项）。\n"
                        "本次不判维护状态。请重新登录空壳账号，取新的 Cookie 更新 Secret：EGP_COOKIE。\n"
                        "页面：%s" % CFG["dn_url"])
            elif obs_state == "unknown":
                err = evidence.get("error") or ""
                hint = ""
                if "403" in err or "429" in err:
                    hint = "\n提示：HTTP %s 多为限流或人机校验，程序不会绕过；建议降频或暂停后人工确认。" % err.replace("HTTP ", "")
                text = ("盯守异常：reload 页未找到 DuitNow 项（可能为页面结构变化，或内容改为客户端渲染）。\n"
                        "本次不判维护状态。可见命中 %d 处 / 原始命中 %d 处；登录门标记 %s。%s\n"
                        "页面：%s" % (
                            evidence.get("vis_hits", 0), evidence.get("raw_hits", 0),
                            evidence.get("gate"), hint, CFG["dn_url"]))
            else:
                text = ("盯守异常：reload 页抓取失败（%s）。本次未取得状态，不判维护中。\n"
                        "页面：%s" % (evidence.get("error") or "未知原因", CFG["dn_url"]))
            alerts.append(("system", text))
            rec["last_error_alert_at"] = now_iso()
        rec["state"] = obs_state

    return alerts


def run_denoms(state):
    status, final_url, html, err = fetch_html()
    if err:
        log("fetch failed after %d attempts: %s" % (CFG["max_attempts"], err))
        for kind, text in evaluate({}, {}, state):
            notify(kind, text)
        return True, 1
    if status != 200:
        log("unexpected HTTP %s" % status)
        if CFG["alert_system"]:
            notify("system", "目标页返回 HTTP %s，本次未取得状态。" % status)
        return True, 1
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
    return changed, 0


def run_duitnow(state):
    if not CFG["duitnow"]:
        return False
    cookie = (os.getenv("EGP_COOKIE") or os.getenv("WATCH_EGP_COOKIE") or "").strip()
    if not cookie:
        log("duitnow: EGP_COOKIE not set, skipped")
        return False
    if not duitnow_due(state):
        log("duitnow: interval %d min not reached, skipped" % CFG["dn_interval"])
        return False

    status, final_url, html, err = fetch_duitnow(cookie)
    if err:
        log("duitnow: fetch failed: %s" % err)
        for kind, text in evaluate_duitnow(
            "fetch_failed",
            {"vis_hits": 0, "raw_hits": 0, "gate": False, "hard": [], "neg": [], "error": err},
            state,
        ):
            notify(kind, text)
        return True
    if status != 200:
        log("duitnow: HTTP %s" % status)
        for kind, text in evaluate_duitnow(
            "unknown",
            {"vis_hits": 0, "raw_hits": 0, "gate": False, "hard": [], "neg": [],
             "error": "HTTP %s" % status},
            state,
        ):
            notify(kind, text)
        return True

    obs_state, ev = analyze_duitnow(html)
    log("duitnow: size=%d gate=%s vis_hits=%d raw_hits=%d state=%s hard=%s neg=%s" % (
        len(html), ev["gate"], ev["vis_hits"], ev["raw_hits"], obs_state,
        ev["hard"] or "-", ev["neg"] or "-",
    ))
    for kind, text in evaluate_duitnow(obs_state, ev, state):
        notify(kind, text)
    return True


def main():
    if "--test-notify" in sys.argv:
        if not CFG["channels"]:
            log("no channel configured, set WATCH_CHANNELS=email")
        notify("system", "这是一条测试通知：邮件通道已连通，盯守程序可以正常告警。")
        return 0
    state = load_state()
    c1, rc = run_denoms(state)
    c2 = run_duitnow(state)
    if c1 or c2:
        save_state(state)
        log("state saved")
    else:
        log("no state change, state file untouched")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
