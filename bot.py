import os
import json
import time
import requests
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
API = "https://data-api.binance.vision/api/v3"
TG = f"https://api.telegram.org/bot{TOKEN}"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

MIN_VOLUME = 10_000_000                              # أقل حجم تداول يومي بالدولار
TOP_N = int(os.environ.get("TOP_N", "100"))          # عدد العملات المفحوصة
MIN_SCORE = int(os.environ.get("MIN_SCORE", "6"))    # أقل درجة للإرسال
MAX_ALERTS = 1000                                    # بلا سقف عملياً
MAX_SCAN_CARDS = 30                                  # أقصى بطاقات لأمر /scan
FRESH_MS = 25 * 60 * 1000                            # الشمعة جديدة 25 دقيقة بعد إغلاقها
COOLDOWN_MS = 3 * 3_600_000                          # لا إشارة جديدة لنفس العملة قبل 3 ساعات
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "BUSD", "USDE", "XUSD", "AEUR"}

# أقصى مخاطرة مقبولة (نسبة الوقف) لكل فريم، وإلا تُرفض الإشارة
MAX_RISK = {"1h": 6.0, "4h": 10.0, "1d": 15.0}

TFS = {
    "1h": {"name": "ساعة", "ms": 3_600_000, "higher": "4h", "hname": "4 ساعات", "horizon": 48},
    "4h": {"name": "4 ساعات", "ms": 14_400_000, "higher": "1d", "hname": "اليومي", "horizon": 120},
    "1d": {"name": "يومي", "ms": 86_400_000, "higher": None, "hname": "اليومي (EMA50)", "horizon": 336},
}

FNG_AR = {"Extreme Fear": "خوف شديد", "Fear": "خوف", "Neutral": "محايد",
          "Greed": "طمع", "Extreme Greed": "طمع شديد"}

HZ = {"1h": "حتى 48 ساعة", "4h": "حتى 5 أيام", "1d": "حتى أسبوعين"}

HELP = (
    "🤖 <b>رادار الكريبتو</b>\n\n"
    "/scan — كل الفرص القوية الآن (1س، 4س، يومي)\n"
    "/coin BTC — تحليل أي عملة مع الدعم والمقاومة\n"
    "/top — أقوى 10 عملات\n"
    "/btc — حالة البيتكوين والسوق\n"
    "/open — الصفقات المفتوحة\n"
    "/stats — سجل أداء الإشارات\n"
    "/backtest — نتيجة الاختبار الرجعي\n"
    "/help — هذه القائمة\n\n"
    "⏱ الردود تصل خلال 15 دقيقة كحد أقصى.\n"
    "⚠️ إشارات فنية وليست نصيحة مالية."
)


def load_bt():
    try:
        with open(os.environ.get("BT_FILE", "backtest.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


BT = load_bt()


# ---------- الشبكة ----------
def get(path, **params):
    last = None
    for i in range(3):
        try:
            r = requests.get(f"{API}{path}", params=params, timeout=20)
        except requests.RequestException as e:
            last = e
            time.sleep(1 + i)
            continue
        if r.status_code in (418, 429) or r.status_code >= 500:
            last = RuntimeError(f"http {r.status_code}")
            time.sleep(2 * (i + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise last


def tg(method, **data):
    for i in range(2):
        r = requests.post(f"{TG}/{method}", data=data, timeout=25)
        if r.status_code == 429 and i == 0:
            try:
                wait = r.json().get("parameters", {}).get("retry_after", 3)
            except Exception:
                wait = 3
            time.sleep(min(wait, 30))
            continue
        r.raise_for_status()
        return r.json()


def send(text, chat=None):
    tg("sendMessage", chat_id=chat or CHAT_ID, text=text,
       parse_mode="HTML", disable_web_page_preview="true")


def fmt(x):
    if x >= 100:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:.4f}"
    return f"{x:.8f}".rstrip("0")


# ---------- الحالة (سجل الصفقات) ----------
def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("sent", {})
    st.setdefault("trades", [])
    st.setdefault("stats", {})
    st.setdefault("last", {})
    st.setdefault("err", 0)
    return st


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def prune_state(st, now_ms):
    st["sent"] = {k: v for k, v in st["sent"].items() if now_ms - v < 3 * 86_400_000}
    st["last"] = {k: v for k, v in st["last"].items() if now_ms - v < 2 * 86_400_000}
    st["trades"] = [
        t for t in st["trades"]
        if t["status"] == "open" or now_ms - t["t"] < 30 * 86_400_000
    ]


# ---------- المؤشرات ----------
def ema(values, n):
    k = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes, n=14):
    out = [None] * len(closes)
    g = l = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    g /= n
    l /= n
    out[n] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
        out[i] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def atr(h, l, c, n=14):
    trs = [
        max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        for i in range(1, len(c))
    ]
    return sum(trs[-n:]) / n


def macd_hist(c):
    e12, e26 = ema(c, 12), ema(c, 26)
    line = [a - b for a, b in zip(e12, e26)]
    sig = ema(line, 9)
    return [a - b for a, b in zip(line, sig)]


def stoch_rsi(c, n=14, k=3, d=3):
    r = [x for x in rsi(c, n) if x is not None]
    st = []
    for i in range(len(r)):
        w = r[max(0, i - n + 1):i + 1]
        lo_, hi_ = min(w), max(w)
        st.append(0.0 if hi_ == lo_ else (r[i] - lo_) / (hi_ - lo_) * 100)

    def sma(x, p):
        return [sum(x[max(0, i - p + 1):i + 1]) / len(x[max(0, i - p + 1):i + 1]) for i in range(len(x))]
    K = sma(st, k)
    return K, sma(K, d)


def adx(h, l, c, n=14):
    """يعيد (ADX, +DI, -DI) أو None."""
    tr, pdm, ndm = [], [], []
    for i in range(1, len(c)):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    if len(tr) < 2 * n:
        return None
    a, p, m = sum(tr[:n]), sum(pdm[:n]), sum(ndm[:n])
    dx, pdi, ndi = [], 0.0, 0.0
    for i in range(n, len(tr)):
        a = a - a / n + tr[i]
        p = p - p / n + pdm[i]
        m = m - m / n + ndm[i]
        pdi = 100 * p / a if a else 0.0
        ndi = 100 * m / a if a else 0.0
        s_ = pdi + ndi
        dx.append(100 * abs(pdi - ndi) / s_ if s_ else 0.0)
    if len(dx) < n:
        return None
    v = sum(dx[:n]) / n
    for x in dx[n:]:
        v = (v * (n - 1) + x) / n
    return v, pdi, ndi


def bollinger(c, n=20, k=2.0):
    """يعيد (الحزام العلوي، السفلي، الوسط، قائمة عرض الحزام)."""
    def ms(i):
        w = c[i - n + 1:i + 1]
        mu = sum(w) / n
        return mu, (sum((x - mu) ** 2 for x in w) / n) ** 0.5
    bw = []
    for i in range(n - 1, len(c)):
        mu, sd = ms(i)
        bw.append(4 * sd / mu if mu else 0.0)
    mu, sd = ms(len(c) - 1)
    return mu + k * sd, mu - k * sd, mu, bw


def obv_up(c, v):
    obv = [0.0]
    for i in range(1, len(c)):
        obv.append(obv[-1] + (v[i] if c[i] > c[i - 1] else -v[i] if c[i] < c[i - 1] else 0.0))
    return obv[-1] > ema(obv, 20)[-1] and obv[-1] > obv[-6]


def vwap_above(h, l, c, v, n=20):
    tp = [(h[i] + l[i] + c[i]) / 3 for i in range(len(c))][-n:]
    vv = v[-n:]
    tot = sum(vv)
    return bool(tot) and c[-1] > sum(a * b for a, b in zip(tp, vv)) / tot


def supertrend(h, l, c, n=10, mult=3.0):
    """يعيد قائمة الاتجاه: 1 صاعد، -1 هابط (تبدأ من الشمعة n)."""
    trs = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
                           for i in range(1, len(c))]
    a = sum(trs[:n]) / n
    hl2 = (h[n - 1] + l[n - 1]) / 2
    fu, fl = hl2 + mult * a, hl2 - mult * a
    trend = 1 if c[n - 1] > hl2 else -1
    out = [trend]
    for i in range(n, len(c)):
        a = (a * (n - 1) + trs[i]) / n
        hl2 = (h[i] + l[i]) / 2
        bu, bl = hl2 + mult * a, hl2 - mult * a
        fu_new = bu if (bu < fu or c[i - 1] > fu) else fu
        fl_new = bl if (bl > fl or c[i - 1] < fl) else fl
        if trend == 1 and c[i] < fl_new:
            trend = -1
        elif trend == -1 and c[i] > fu_new:
            trend = 1
        fu, fl = fu_new, fl_new
        out.append(trend)
    return out


def candles(sym, interval, limit):
    k = get("/klines", symbol=sym, interval=interval, limit=limit)[:-1]  # بدون الشمعة غير المكتملة
    return {
        "t": [int(x[0]) for x in k],
        "o": [float(x[1]) for x in k],
        "h": [float(x[2]) for x in k],
        "l": [float(x[3]) for x in k],
        "c": [float(x[4]) for x in k],
        "v": [float(x[5]) for x in k],
    }


# ---------- السوق العام ----------
def fear_greed():
    try:
        d = requests.get("https://api.alternative.me/fng/", timeout=10).json()["data"][0]
        return int(d["value"]), FNG_AR.get(d["value_classification"], d["value_classification"])
    except Exception:
        return None


def btc_info():
    t = get("/ticker/24hr", symbol="BTCUSDT")
    k = candles("BTCUSDT", "1h", 80)
    trends = {}
    for tf in TFS:
        cc = k["c"] if tf == "1h" else candles("BTCUSDT", tf, 80)["c"]
        trends[tf] = cc[-1] > ema(cc, 50)[-1]
    return {
        "price": float(t["lastPrice"]),
        "ch24": float(t["priceChangePercent"]),
        "rsi": rsi(k["c"])[-1],
        "up": trends["1h"],
        "ch1h": (k["c"][-1] / k["c"][-2] - 1) * 100,
        "trends": trends,
    }


def mood(b):
    if b["ch1h"] <= -2.5:
        return "🔴 هبوط حاد، الحذر واجب"
    if b["up"] and b["rsi"] < 70:
        return "🟢 اتجاه صاعد صحي"
    if b["up"]:
        return "🟡 صاعد لكن متضخم"
    return "🔴 اتجاه هابط"


# ---------- تحليل العملة على فريم واحد ----------
def evaluate(sym, tf, m, hc_src, btc_up=True):
    """تقييم نقي على شموع مغلقة. يُستخدم في التشغيل الحي وفي الاختبار الرجعي."""
    cfg = TFS[tf]
    o, h, lo, c, v = m["o"], m["h"], m["l"], m["c"], m["v"]
    r = rsi(c)
    if r[-1] is None or r[-1] > 75:
        return None                       # متضخمة
    a = atr(h, lo, c)
    if (c[-1] - o[-1]) > 2.5 * a:
        return None                       # الحركة بدأت قبل قليل، متأخرة

    e9, e21, e50 = ema(c, 9), ema(c, 21), ema(c, 50)
    hist = macd_hist(c)
    avg_v = sum(v[-21:-1]) / 20
    vr = v[-1] / avg_v if avg_v else 0
    rng = h[-1] - lo[-1]
    close_pos = (c[-1] - lo[-1]) / rng if rng > 0 else 0.5   # أين أغلقت الشمعة داخل مداها

    # ----- محفّزات (أحداث على آخر شمعة) -----
    reasons, trig = [], 0
    if vr >= 3 and c[-1] > o[-1] and close_pos >= 0.6:
        reasons.append(f"🔊 انفجار حجم {vr:.1f}x بإغلاق قوي")
        trig += 3 if vr >= 5 else 2
    if c[-1] > max(h[-21:-1]):
        if vr >= 1.3:
            reasons.append("🚀 كسر أعلى سعر لـ 20 شمعة بحجم داعم")
            trig += 2
        else:
            reasons.append("🚀 كسر أعلى سعر لـ 20 شمعة (حجم ضعيف)")
            trig += 1
    if r[-2] is not None and r[-2] < 30 <= r[-1]:
        reasons.append("📈 ارتداد من تشبع البيع (RSI)")
        trig += 2
    if e9[-2] <= e21[-2] and e9[-1] > e21[-1]:
        reasons.append("✂️ تقاطع EMA9 فوق EMA21")
        trig += 2
    if hist[-2] <= 0 < hist[-1]:
        reasons.append("⚡ تقاطع MACD صاعد")
        trig += 1
    if c[-2] < e50[-2] and c[-1] > e50[-1]:
        reasons.append("🔓 استعادة EMA50")
        trig += 1
    st = supertrend(h, lo, c)
    if len(st) >= 2 and st[-2] == -1 and st[-1] == 1:
        reasons.append("🟢 انقلاب Supertrend إلى صاعد")
        trig += 2
    up_b, lo_b, _, bw = bollinger(c)
    recent = bw[-51:-1]
    squeeze = len(recent) >= 20 and bw[-2] <= sorted(recent)[len(recent) // 4]
    if squeeze and c[-1] > up_b:
        reasons.append("💥 كسر بولينجر بعد انضغاط")
        trig += 2
    K, D = stoch_rsi(c)
    if len(K) >= 2 and K[-2] <= D[-2] and K[-1] > D[-1] and K[-2] < 25:
        reasons.append("🔄 StochRSI يتقاطع صعوداً من التشبع")
        trig += 1

    if trig < 2:
        return None

    # ----- تأكيدات (حالة المؤشرات الآن) -----
    stack = e9[-1] > e21[-1] > e50[-1]
    adx_v = adx(h, lo, c)
    adx_ok = bool(adx_v) and adx_v[0] >= 22 and adx_v[1] > adx_v[2]
    obv_ok = obv_up(c, v)
    vwap_ok = vwap_above(h, lo, c, v)
    macd_ok = hist[-1] > 0 and hist[-1] > hist[-2]
    conf = min(3, sum([stack, adx_ok, obv_ok, vwap_ok, macd_ok]))
    score = trig + conf

    # ----- تأكيد الاتجاه من الفريم الأكبر -----
    if cfg["higher"]:
        hc = hc_src() if callable(hc_src) else hc_src
    else:
        hc = c
    if hc[-1] > ema(hc, 50)[-1]:
        reasons.append(f"🧭 اتجاه {cfg['hname']} صاعد")
        score += 1
    else:
        reasons.append(f"⚠️ ضد اتجاه {cfg['hname']}")
        score -= 1

    # ----- حالة البيتكوين -----
    if sym != "BTCUSDT" and not btc_up:
        reasons.append("₿ البيتكوين هابط على هذا الفريم")
        score -= 1

    entry = c[-1]
    risk = 1.5 * a
    risk_pct = risk / entry * 100
    if risk_pct > MAX_RISK[tf]:
        return None                       # وقف بعيد جداً = مخاطرة مرتفعة

    tick = lambda ok: "✅" if ok else "❌"
    pb = (c[-1] - lo_b) / (up_b - lo_b) * 100 if up_b > lo_b else 50
    adx_txt = (f"ADX {adx_v[0]:.0f} {'(اتجاه قوي)' if adx_v[0] >= 25 else '(ضعيف)'} {tick(adx_ok)}"
               if adx_v else "ADX —")
    dash = [
        f"EMA 9/21/50: {'مرتبة صاعدة' if stack else 'غير مرتبة'} {tick(stack)}",
        f"MACD: {'إيجابي' if hist[-1] > 0 else 'سلبي'} {'↗' if hist[-1] > hist[-2] else '↘'}"
        f"  |  RSI {r[-1]:.0f}  |  StochRSI {K[-1]:.0f}",
        f"{adx_txt}  |  Supertrend {'صاعد' if st[-1] == 1 else 'هابط'} {tick(st[-1] == 1)}",
        f"بولينجر %B {pb:.0f}%{' (انضغاط)' if squeeze else ''}  |  OBV {tick(obv_ok)}  |  VWAP {tick(vwap_ok)}",
    ]

    return {
        "key": f"{sym}|{tf}|{m['t'][-1]}",
        "symbol": sym,
        "tf": tf,
        "score": max(min(score, 10), 0),
        "reasons": reasons,
        "dash": dash,
        "rsi": r[-1],
        "entry": entry,
        "stop": entry - risk,
        "t1": entry + 1.5 * risk,
        "t2": entry + 3 * risk,
        "risk_pct": risk_pct,
    }


def analyze(sym, tf, btc_up=True):
    m = candles(sym, tf, 120)
    higher = TFS[tf]["higher"]
    src = (lambda: candles(sym, higher, 80)["c"]) if higher else None
    return evaluate(sym, tf, m, src, btc_up)


def liquid(tickers):
    out = []
    for t in tickers:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if base in STABLES or base.endswith(("UP", "DOWN")):
            continue
        if float(t["quoteVolume"]) >= MIN_VOLUME:
            out.append(t)
    return out


def scan(tickers, tfs, now_ms, st=None, btc=None):
    """st مُمرَّر = وضع الإشارات الحية (يتجاهل ما أُرسل سابقاً). btc = اتجاه البيتكوين لكل فريم."""
    pairs = sorted(liquid(tickers), key=lambda t: float(t["quoteVolume"]), reverse=True)[:TOP_N]
    jobs = []
    for t in pairs:
        for tf in tfs:
            if st is not None:
                ms = TFS[tf]["ms"]
                last_open = now_ms - now_ms % ms - ms
                if f"{t['symbol']}|{tf}|{last_open}" in st["sent"]:
                    continue
            jobs.append((t["symbol"], tf))

    def run(job):
        sym, tf = job
        try:
            return analyze(sym, tf, (btc or {}).get(tf, True))
        except Exception as e:
            print("skip", sym, tf, type(e).__name__)
            return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        out = [r for r in ex.map(run, jobs) if r]
    return out, len(pairs)


def merge(results):
    """دمج فريمات العملة الواحدة: تظهر مرة واحدة بأقوى فريم، وتوافق الفريمات يرفع درجتها."""
    by = {}
    for x in results:
        by.setdefault(x["symbol"], []).append(x)
    merged = []
    for sym, L in by.items():
        L.sort(key=lambda x: (x["score"], TFS[x["tf"]]["ms"]), reverse=True)
        p = dict(L[0])
        others = [y for y in L[1:] if y["score"] >= 3]
        if others:
            p["score"] = min(10, p["score"] + min(2, len(others)))
            names = "، ".join(TFS[y["tf"]]["name"] for y in others)
            p["reasons"] = p["reasons"] + [f"✨ توافق مع فريم: {names}"]
        p["all_keys"] = [y["key"] for y in L]
        merged.append(p)
    merged.sort(key=lambda x: (x["score"], TFS[x["tf"]]["ms"]), reverse=True)
    return merged


# ---------- متابعة الصفقات ----------
def update_trades(st, now_ms):
    msgs = []
    for tr in st["trades"]:
        if tr["status"] != "open":
            continue
        base, tfn = tr["sym"][:-4], TFS[tr["tf"]]["name"]
        try:
            k = get("/klines", symbol=tr["sym"], interval="15m",
                    startTime=max(tr["t0"], tr.get("checked", 0) + 1), limit=1000)
        except Exception as e:
            print("track error", tr["sym"], type(e).__name__)
            continue

        res, last_closed = None, tr.get("checked", 0)
        for x in k:
            ot, hi, lo, ct = int(x[0]), float(x[2]), float(x[3]), int(x[6])
            stop = tr["entry"] if tr["t1hit"] else tr["stop"]
            if lo <= stop:
                res = "win1" if tr["t1hit"] else "loss"
                break
            if hi >= tr["t2"]:
                res = "win2"
                break
            if hi >= tr["t1"] and not tr["t1hit"]:
                tr["t1hit"] = True
                p = (tr["t1"] / tr["entry"] - 1) * 100
                msgs.append(
                    f"🎯 <b>{base}</b> ({tfn}): تحقق الهدف 1 (+{p:.1f}%)\n"
                    f"💡 انقل الوقف إلى نقطة الدخول <code>{fmt(tr['entry'])}</code> "
                    f"واغلق نصف الصفقة إن أردت تأمين الربح"
                )
            if ct < now_ms:
                last_closed = ot
        tr["checked"] = last_closed

        if res is None and now_ms - tr["t"] > TFS[tr["tf"]]["horizon"] * 3_600_000:
            res = "expired"

        if res:
            tr["status"], tr["result"] = "closed", res
            st["stats"].setdefault(tr["tf"], {"win2": 0, "win1": 0, "loss": 0, "expired": 0})
            st["stats"][tr["tf"]][res] += 1
            p1 = (tr["t1"] / tr["entry"] - 1) * 100
            p2 = (tr["t2"] / tr["entry"] - 1) * 100
            rp = (1 - tr["stop"] / tr["entry"]) * 100
            if res == "win2":
                msgs.append(f"🏆 <b>{base}</b> ({tfn}): تحقق الهدف 2 (+{p2:.1f}%) ✅")
            elif res == "win1":
                msgs.append(f"✅ <b>{base}</b> ({tfn}): بلغ الهدف 1 (+{p1:.1f}%) ثم عاد لنقطة الدخول، أُغلقت الصفقة")
            elif res == "loss":
                msgs.append(f"🛑 <b>{base}</b> ({tfn}): ضُرب الوقف (-{rp:.1f}%)")
            else:
                msgs.append(f"⌛ <b>{base}</b> ({tfn}): انتهت مدة المتابعة دون حسم، أُغلقت")
    return msgs


def totals(st):
    w2 = w1 = ls = ex = 0
    for s in st["stats"].values():
        w2 += s["win2"]
        w1 += s["win1"]
        ls += s["loss"]
        ex += s["expired"]
    return w2, w1, ls, ex


def r_total(w2, w1, ls):
    """العائد بوحدة المخاطرة R، بافتراض إغلاق نصف الصفقة عند الهدف 1."""
    return w2 * 2.25 + w1 * 0.75 - ls * 1.0


def msg_stats(st):
    w2, w1, ls, ex = totals(st)
    decided = w2 + w1 + ls
    open_n = sum(1 for t in st["trades"] if t["status"] == "open")
    if decided == 0:
        return f"📊 <b>سجل الأداء</b>\n\nلا توجد صفقات مغلقة بعد.\nالصفقات المفتوحة الآن: {open_n}"
    rate = (w2 + w1) / decided * 100
    exp = r_total(w2, w1, ls) / decided
    lines = [
        "📊 <b>سجل أداء الإشارات</b>\n",
        f"🏆 بلغت الهدف 2: {w2}",
        f"✅ بلغت الهدف 1: {w1}",
        f"🛑 ضُرب الوقف: {ls}",
        f"⌛ منتهية بلا حسم: {ex}",
        f"\n🎯 نسبة النجاح (بلوغ الهدف 1 على الأقل): <b>{rate:.0f}%</b> من {decided} صفقة",
        f"💰 متوسط العائد لكل صفقة: <b>{exp:+.2f}R</b>",
        "(R = مبلغ المخاطرة، بافتراض إغلاق نصف الصفقة عند الهدف 1)",
        f"📡 مفتوحة الآن: {open_n}",
    ]
    for tf, s in st["stats"].items():
        d = s["win2"] + s["win1"] + s["loss"]
        if d:
            lines.append(f"• فريم {TFS[tf]['name']}: {(s['win2'] + s['win1']) / d * 100:.0f}% من {d}")
    if decided < 20:
        lines.append("\n📌 العينة ما زالت صغيرة (أقل من 20 صفقة)، فلا تحكم عليها بعد.")
    lines.append("⚠️ الأداء السابق لا يضمن المستقبل.")
    return "\n".join(lines)


def msg_open(st, prices):
    op = [t for t in st["trades"] if t["status"] == "open"]
    if not op:
        return "📡 لا توجد صفقات مفتوحة حالياً."
    lines = ["📡 <b>الصفقات المفتوحة</b>\n"]
    for t in op[-20:]:
        now = prices.get(t["sym"])
        pnl = f"{(now / t['entry'] - 1) * 100:+.1f}%" if now else "؟"
        tag = " 🎯" if t["t1hit"] else ""
        lines.append(f"• <b>{t['sym'][:-4]}</b> ({TFS[t['tf']]['name']})  دخول {fmt(t['entry'])}  الآن {pnl}{tag}")
    return "\n".join(lines)


# ---------- الرسائل ----------
def tier(s):
    return "💎 ممتازة" if s >= 9 else "🔥 قوية جداً" if s >= 7 else "✅ قوية" if s >= 6 else "🟢 جيدة"


def msg_signal(x, b):
    s = x["score"]
    base = x["symbol"][:-4]
    p1 = (x["t1"] / x["entry"] - 1) * 100
    p2 = (x["t2"] / x["entry"] - 1) * 100
    pos = 100 / x["risk_pct"]   # حجم الصفقة % من المحفظة لمخاطرة 1%
    if pos > 100:
        size = "💼 الوقف ضيق جداً: لا تدخل بكامل محفظتك، اختر حجماً أصغر بكثير"
    else:
        size = f"💼 للمخاطرة بـ 1% من محفظتك: حجم الصفقة ≈ {pos:.0f}% من المحفظة"
    warn = "\n⚠️ البيتكوين يهبط الآن، خفّف المخاطرة" if b and b["ch1h"] <= -2.5 else ""
    hist = ""
    if BT and BT.get("cum"):
        st_ = BT["cum"].get(str(min(max(s, 4), 9)))
        if st_ and st_["n"] >= 20:
            hist = (f"\n📜 اختبار رجعي لدرجة {min(max(s, 4), 9)}+: نجاح {st_['win']:.0f}% | "
                    f"{st_['avgR']:+.2f}R من {st_['n']} صفقة")
    return (
        f"{tier(s)}  <b>{base}/USDT</b>\n"
        f"⏱ تحليل فريم: <b>{TFS[x['tf']]['name']}</b>   |   الدرجة: {s}/10\n\n"
        + "\n".join(x["reasons"])
        + "\n\n📐 <b>المؤشرات</b>\n" + "\n".join(x["dash"])
        + f"\n\n💵 الدخول: <code>{fmt(x['entry'])}</code>"
        f"\n🛑 الوقف: <code>{fmt(x['stop'])}</code>  (-{x['risk_pct']:.1f}%)"
        f"\n🎯 الهدف 1: <code>{fmt(x['t1'])}</code>  (+{p1:.1f}%)"
        f"\n🎯 الهدف 2: <code>{fmt(x['t2'])}</code>  (+{p2:.1f}%)"
        f"\n⏳ مدة المتابعة: {HZ[x['tf']]}\n{size}{hist}"
        f"{warn}\n\n📡 سأتابع الصفقة وأخبرك بالنتيجة.\n⚠️ إشارة فنية وليست نصيحة مالية."
    )


def msg_summary(alerts):
    lines = [f"📋 <b>{len(alerts)} فرصة قوية</b> (من {MIN_SCORE}/10 فأكثر)\n"]
    for i, x in enumerate(alerts[:60], 1):
        lines.append(f"{i}. {tier(x['score']).split()[0]} <b>{x['symbol'][:-4]}</b> "
                     f"({TFS[x['tf']]['name']})  {x['score']}/10")
    lines.append("\nالتفاصيل في الرسائل التالية 👇")
    return "\n".join(lines)


def msg_backtest():
    if not BT or not BT.get("cum"):
        return "🧪 لم يُجرَ اختبار رجعي بعد. شغّل Backtest من تبويب Actions في GitHub."
    lines = [f"🧪 <b>الاختبار الرجعي</b> ({BT.get('coins', '?')} عملة)\n"]
    for k in ("4", "5", "6", "7", "8", "9"):
        c = BT["cum"].get(k)
        if c and c["n"]:
            lines.append(f"درجة {k}+: {c['n']} صفقة | نجاح {c['win']:.0f}% | {c['avgR']:+.2f}R")
    rec = BT.get("rec")
    lines.append(f"\n✅ الأفضل تاريخياً: MIN_SCORE = {rec}" if rec else
                 "\n⚠️ لم يظهر حدّ ربحي واضح في بيانات الاختبار.")
    lines.append("⚠️ الماضي لا يضمن المستقبل.")
    return "\n".join(lines)


def msg_btc(b):
    fg = fear_greed()
    fgl = f"\nمؤشر الخوف والطمع: {fg[0]}/100 ({fg[1]})" if fg else ""
    tr = "  ".join(f"{TFS[tf]['name']} {'🟢' if up else '🔴'}" for tf, up in b["trends"].items())
    return (
        "₿ <b>حالة البيتكوين</b>\n\n"
        f"السعر: <code>{fmt(b['price'])}</code>\n"
        f"24 ساعة: {b['ch24']:+.2f}%\n"
        f"آخر ساعة: {b['ch1h']:+.2f}%\n"
        f"RSI (ساعة): {b['rsi']:.0f}\n"
        f"الاتجاه: {tr}\n"
        f"الحالة: {mood(b)}{fgl}"
    )


def rank_lines(tickers, reverse, n):
    L = sorted(liquid(tickers), key=lambda t: float(t["priceChangePercent"]), reverse=reverse)[:n]
    lines = []
    for i, t in enumerate(L, 1):
        lines.append(
            f"{i}. <b>{t['symbol'][:-4]}</b>  {float(t['priceChangePercent']):+.1f}%"
            f"  |  {fmt(float(t['lastPrice']))}  |  حجم {float(t['quoteVolume']) / 1e6:.0f}M"
        )
    return "\n".join(lines)


def msg_top(tickers):
    return "🏆 <b>أقوى 10 عملات (24 ساعة)</b>\n\n" + rank_lines(tickers, True, 10)


def msg_daily(tickers, b, st):
    fg = fear_greed()
    fgl = f"\n😱 الخوف والطمع: {fg[0]}/100 ({fg[1]})" if fg else ""
    extra = ""
    w2, w1, ls, _ = totals(st)
    if w2 + w1 + ls >= 5:
        d = w2 + w1 + ls
        extra = (f"\n\n📊 نسبة نجاح الإشارات: {(w2 + w1) / d * 100:.0f}%  |  "
                 f"{r_total(w2, w1, ls) / d:+.2f}R لكل صفقة  (/stats)")
    return (
        "🌅 <b>ملخص السوق اليومي</b>\n\n"
        f"₿ BTC: <code>{fmt(b['price'])}</code>  ({b['ch24']:+.1f}%)  {mood(b)}{fgl}\n\n"
        "📈 <b>الأكثر صعوداً</b>\n" + rank_lines(tickers, True, 5)
        + "\n\n📉 <b>الأكثر هبوطاً</b>\n" + rank_lines(tickers, False, 5)
        + extra
    )


def coin_report(arg, st=None):
    sym = arg.upper().replace("/", "")
    if not sym.endswith("USDT"):
        sym += "USDT"
    base = sym[:-4]
    try:
        price = float(get("/ticker/price", symbol=sym)["price"])
    except Exception:
        return f"❌ لم أجد العملة {base}. جرّب مثلاً: /coin SOL"

    lines = [f"🔎 <b>تحليل {base}/USDT</b>  |  <code>{fmt(price)}</code>\n"]
    ups, found, levels = 0, [], None
    for tf, cfg in TFS.items():
        m = candles(sym, tf, 120)
        c, v = m["c"], m["v"]
        up = c[-1] > ema(c, 50)[-1]
        ups += up
        r = rsi(c)[-1]
        mh = macd_hist(c)[-1]
        vr = v[-1] / (sum(v[-21:-1]) / 20) if sum(v[-21:-1]) else 0
        lines.append(
            f"⏱ <b>{cfg['name']}</b>: {'صاعد 🟢' if up else 'هابط 🔴'}  |  RSI {r:.0f}"
            f"  |  MACD {'+' if mh > 0 else '−'}  |  حجم {vr:.1f}x"
        )
        if tf == "4h":
            levels = (min(m["l"][-30:]), max(m["h"][-30:]))
        try:
            res = analyze(sym, tf)
            if res and res["score"] >= 3:
                found.append(f"{cfg['name']} ({res['score']}/10)")
        except Exception:
            pass
    if levels:
        lines.append(f"\n🧱 دعم (4س): <code>{fmt(levels[0])}</code>   |   مقاومة (4س): <code>{fmt(levels[1])}</code>")
    verdict = {3: "🟢 توافق صاعد على كل الفريمات", 0: "🔴 توافق هابط على كل الفريمات"}.get(ups, "🟡 الفريمات متضاربة")
    lines.append(f"\n{verdict}")
    if found:
        lines.append("🎯 إشارة دخول على: " + "، ".join(found))
    if st and any(t["sym"] == sym and t["status"] == "open" for t in st["trades"]):
        lines.append("📡 لديك صفقة مفتوحة على هذه العملة (/open)")
    lines.append("\n⚠️ تحليل فني وليس نصيحة مالية.")
    return "\n".join(lines)


# ---------- الأوامر ----------
def read_commands():
    updates = tg("getUpdates", timeout=0).get("result", [])
    if not updates:
        return []
    tg("getUpdates", offset=updates[-1]["update_id"] + 1, timeout=0)  # تأكيد الاستلام
    seen, cmds = set(), []
    for u in updates:
        m = u.get("message") or {}
        parts = (m.get("text") or "").strip().split()
        chat = (m.get("chat") or {}).get("id")
        if chat and parts and parts[0].startswith("/"):
            cmd = parts[0].lower().split("@")[0]
            arg = parts[1] if len(parts) > 1 else ""
            if (chat, cmd, arg) not in seen:
                seen.add((chat, cmd, arg))
                cmds.append((chat, cmd, arg))
    return cmds[:15]


def handle_commands(st, tickers, prices, b, now_ms):
    for chat, cmd, arg in read_commands():
        try:
            if cmd in ("/start", "/help"):
                send(HELP, chat)
            elif cmd == "/top":
                send(msg_top(tickers), chat)
            elif cmd == "/btc" and b:
                send(msg_btc(b), chat)
            elif cmd == "/stats":
                send(msg_stats(st), chat)
            elif cmd == "/backtest":
                send(msg_backtest(), chat)
            elif cmd == "/open":
                send(msg_open(st, prices), chat)
            elif cmd == "/coin":
                send(coin_report(arg, st) if arg else "اكتب اسم العملة، مثال: /coin SOL", chat)
            elif cmd == "/scan":
                res, n = scan(tickers, list(TFS), now_ms, None, b["trends"] if b else None)
                strong = [x for x in merge(res) if x["score"] >= MIN_SCORE]
                if strong:
                    send(f"🔍 فُحصت {n} عملة، ووُجدت {len(strong)} فرصة قوية ({MIN_SCORE}/10 فأكثر)، "
                         f"مرتبة من الأقوى:", chat)
                    for x in strong[:MAX_SCAN_CARDS]:
                        send(msg_signal(x, b), chat)
                        time.sleep(1)
                else:
                    send(f"🔍 فُحصت {n} عملة ولا توجد فرصة قوية الآن. الانتظار أفضل من صفقة ضعيفة.", chat)
        except Exception as e:
            print("cmd error", cmd, type(e).__name__)


# ---------- التشغيل ----------
def run(st, now_ms):
    event = os.environ.get("GITHUB_EVENT_NAME")
    daily = os.environ.get("SCHEDULE") == "7 7 * * *"
    manual = event == "workflow_dispatch"

    tickers = get("/ticker/24hr")
    prices = {t["symbol"]: float(t["lastPrice"]) for t in tickers}
    try:
        b = btc_info()
    except Exception as e:
        print("btc error", type(e).__name__)
        b = None

    handle_commands(st, tickers, prices, b, now_ms)

    for m in update_trades(st, now_ms):
        send(m)

    fresh = [tf for tf in TFS if now_ms % TFS[tf]["ms"] <= FRESH_MS]
    alerts = []
    if fresh:
        results, _ = scan(tickers, fresh, now_ms, st, b["trends"] if b else None)
        open_rank = {}
        for t in st["trades"]:
            if t["status"] == "open":
                open_rank[t["sym"]] = max(open_rank.get(t["sym"], 0), TFS[t["tf"]]["ms"])
        for x in merge(results):
            for k in x["all_keys"]:
                st["sent"][k] = now_ms
            if x["score"] < MIN_SCORE:
                continue
            if TFS[x["tf"]]["ms"] <= open_rank.get(x["symbol"], 0):
                continue                                   # لديك صفقة مفتوحة على العملة
            if now_ms - st["last"].get(x["symbol"], 0) < COOLDOWN_MS:
                continue                                   # أُرسلت إشارة لها قبل قليل
            alerts.append(x)

    if daily and b:
        send(msg_daily(tickers, b, st))

    if len(alerts) > 3:
        send(msg_summary(alerts))

    t0 = now_ms - now_ms % 900_000
    for x in alerts[:MAX_ALERTS]:
        send(msg_signal(x, b))
        st["last"][x["symbol"]] = now_ms
        st["trades"].append({
            "id": x["key"], "sym": x["symbol"], "tf": x["tf"], "score": x["score"],
            "entry": x["entry"], "stop": x["stop"], "t1": x["t1"], "t2": x["t2"],
            "t": now_ms, "t0": t0, "checked": 0, "t1hit": False, "status": "open",
        })
        time.sleep(1)

    if manual and not alerts:
        names = "، ".join(TFS[tf]["name"] for tf in fresh) or "لا فريم جديد الآن"
        open_n = sum(1 for t in st["trades"] if t["status"] == "open")
        extra = f"\n{mood(b)}" if b else ""
        send(f"✅ البوت يعمل.\nالفريمات المفحوصة: {names}\nصفقات مفتوحة: {open_n}{extra}\n"
             f"💡 جرّب /scan لأفضل الفرص الحالية.")


def main():
    now_ms = int(time.time() * 1000)
    st = load_state()
    prune_state(st, now_ms)
    try:
        run(st, now_ms)
    except Exception as e:
        print("fatal", type(e).__name__)
        if now_ms - st.get("err", 0) > 6 * 3_600_000:     # تنبيه خطأ مرة كل 6 ساعات كحد أقصى
            st["err"] = now_ms
            try:
                send(f"⚠️ خطأ مؤقت في البوت ({type(e).__name__}). سيعيد المحاولة تلقائياً.")
            except Exception:
                pass
    finally:
        save_state(st)


if __name__ == "__main__":
    main()
