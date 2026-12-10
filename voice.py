"""Understands what you said (as text): days, tasks, project fields and review points.
Rules only. Nothing is sent anywhere. Works for English and Hindi/Hinglish keywords."""
import re
from datetime import date, timedelta

NUMW = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
        "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "twenty": 20,
        "thirty": 30, "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6,
        "chhah": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "gyarah": 11, "barah": 12, "pandrah": 15, "bees": 20}
NUM = r"(\d{1,3}|" + "|".join(sorted(NUMW, key=len, reverse=True)) + r")"
WD = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
      "tues": 1, "thurs": 3, "somvar": 0, "somwar": 0, "mangalvar": 1, "mangalwar": 1, "budhvar": 2, "budhwar": 2,
      "guruvar": 3, "guruwar": 3, "brihaspativar": 3, "veervar": 3, "shukravar": 4, "shukrawar": 4,
      "shanivar": 5, "shaniwar": 5, "ravivar": 6, "raviwar": 6, "itwar": 6, "itvar": 6,
      "सोमवार": 0, "मंगलवार": 1, "बुधवार": 2, "गुरुवार": 3, "बृहस्पतिवार": 3, "शुक्रवार": 4, "शनिवार": 5, "रविवार": 6}
MON = {"january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5,
       "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9,
       "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12}


def to_n(s):
    s = s.lower()
    return int(s) if s.isdigit() else NUMW.get(s)


def _alt(words):
    return "|".join(sorted(words, key=len, reverse=True))


_LAT = [w for w in WD if w.isascii()]
_DEV = [w for w in WD if not w.isascii()]
_MON = _alt(MON)
R_DAFTER = re.compile(r"day after tomorrow|\bparso\b|\bparson\b|परसों", re.I)
R_IN = re.compile(rf"\bin\s+{NUM}\s+(?:days?|din)\b|\bafter\s+{NUM}\s+days?\b|\b{NUM}\s+(?:days?|din)\s+(?:later|baad|bad)\b"
                  rf"|{NUM}\s*दिन\s*(?:बाद|में)", re.I)
R_DMON = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:of\s+)?({_MON})\b\.?(?:\s*,?\s*(\d{{4}}))?", re.I)
R_MOND = re.compile(rf"\b({_MON})\b\.?\s*(\d{{1,2}})(?:st|nd|rd|th)?\b(?:\s*,?\s*(\d{{4}}))?", re.I)
R_NUMD = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b(?!\s*(?:days?|din|hours?|weeks?))", re.I)
R_ORD = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b|\b(\d{1,2})\s*(?:tarikh|tareekh)\b|(\d{1,2})\s*तारीख", re.I)
R_DAYN = re.compile(rf"\b(?:day|din)[\s\-]*(?:number\s*)?{NUM}\b|दिन\s*(\d{{1,3}})", re.I)
R_WD = re.compile(rf"\b(next\s+|agle\s+|coming\s+)?({_alt(_LAT)})\b", re.I)
R_WDD = re.compile(rf"(next\s+)?({_alt(_DEV)})", re.I)
R_TOM = re.compile(r"\btomorrow\b|\bkal\b|कल", re.I)
R_TODAY = re.compile(r"\btoday\b|\baaj\b|\baj\b|आज|\btonight\b", re.I)


def _mk(ref, m, d, y=None):
    try:
        if y:
            y = int(y)
            return date(y + 2000 if y < 100 else y, m, d)
        c = date(ref.year, m, d)
        return date(ref.year + 1, m, d) if c < ref - timedelta(days=60) else c
    except ValueError:
        return None


def _dom(ref, d):
    try:
        c = date(ref.year, ref.month, d)
        if c >= ref:
            return c
        y, m = (ref.year + 1, 1) if ref.month == 12 else (ref.year, ref.month + 1)
        return date(y, m, d)
    except ValueError:
        return None


def _weekday(ref, wd, nxt):
    delta = (wd - ref.weekday()) % 7
    return ref + timedelta(days=delta + (7 if nxt and delta == 0 else 0))


def nth_day(base, n, wk=False):
    """Day N of a plan that starts on `base` (optionally counting only Monday to Friday)."""
    d = base
    if not wk:
        return d + timedelta(days=n - 1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    for _ in range(n - 1):
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    return d


def find_dates(text, ref, base=None, wk=False):
    """All day phrases in text: [(start, end, date)] in reading order."""
    base, found = base or ref, []

    def add(m, d):
        if d is None:
            return
        s, e = m.span()
        if any(s < e2 and e > s2 for s2, e2, _ in found):
            return
        found.append((s, e, d))

    for m in R_DAFTER.finditer(text):
        add(m, ref + timedelta(days=2))
    for m in R_IN.finditer(text):
        n = to_n(next(g for g in m.groups() if g))
        add(m, ref + timedelta(days=n) if n else None)
    for m in R_DMON.finditer(text):
        add(m, _mk(ref, MON[m.group(2).lower()], int(m.group(1)), m.group(3)))
    for m in R_MOND.finditer(text):
        add(m, _mk(ref, MON[m.group(1).lower()], int(m.group(2)), m.group(3)))
    for m in R_NUMD.finditer(text):
        add(m, _mk(ref, int(m.group(2)), int(m.group(1)), m.group(3)))
    for m in R_ORD.finditer(text):
        add(m, _dom(ref, int(next(g for g in m.groups() if g))))
    for m in R_DAYN.finditer(text):
        n = to_n(next(g for g in m.groups() if g))
        add(m, nth_day(base, n, wk) if n else None)
    for rx in (R_WD, R_WDD):
        for m in rx.finditer(text):
            add(m, _weekday(ref, WD[m.group(2).lower()], bool(m.group(1))))
    for m in R_TOM.finditer(text):
        add(m, ref + timedelta(days=1))
    for m in R_TODAY.finditer(text):
        add(m, ref)
    return sorted(found)


R_T1 = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?(?![a-z])", re.I)
R_T2 = re.compile(r"\b(?:at|@|by|around)\s*(\d{1,2})(?::(\d{2}))?(?:\s*([ap])\.?m\.?(?![a-z]))?\b(?!\s*(?:days?|din))", re.I)
R_T3 = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(?:baje|बजे)", re.I)
R_T4 = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def find_time(text):
    """First clock time in text: (hour, minute, start, end) or None."""
    best = None
    for rx in (R_T1, R_T2, R_T3, R_T4):
        m = rx.search(text)
        if not m or (best and m.start() >= best[2]):
            continue
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if rx in (R_T1, R_T2) and m.group(3):
            h = h % 12 + (12 if m.group(3).lower() == "p" else 0)
        elif rx is not R_T4 and 1 <= h <= 7:
            h += 12
        if h < 24 and mi < 60:
            best = (h, mi, m.start(), m.end())
    return best


SPLIT = re.compile(r"[\n;!?।]+|(?<!\d)\.(?!\d)|,(?!\d)|\b(?:and then|then|after that|afterwards|phir|fir|"
                   r"uske baad|iske baad|aur phir)\b|फिर|उसके बाद|इसके बाद", re.I)
LEAD = re.compile(r"^(?:(?:and|also|then|so|ok|okay|now|to|on|by|for|at|pe|par|ko|me|mein|aur|phir|fir|toh)\b"
                  r"[\s,:.\-–]*)+", re.I)


def sentences(text):
    return [p.strip() for p in SPLIT.split(text or "") if p and p.strip()]


def clean(s):
    s = re.sub(r"\s+", " ", s or "").strip(" \t,:;.-–—")
    s = re.sub(r"^(?:(?:को|पर|में|से|और)\s+)+", "", LEAD.sub("", s))
    s = re.sub(r"^(?:i|we)\s+(?:will|shall|have to|need to|want to|should|must|can)\s+", "", s, flags=re.I)
    s = re.sub(r"[\s,:;.\-–]*\b(?:on|by|at|pe|par|ko)$", "", s, flags=re.I).strip(" ,:;.-–")
    return s[:1].upper() + s[1:] if len(s) > 1 else ""


def _chunks(sent, ms):
    """Split one sentence at its day phrases: [(date or None, text)]."""
    if not ms:
        return [(None, sent)]
    prefix = sent[:ms[0][0]]
    if len(ms) == 1:
        return [(ms[0][2], prefix + " " + sent[ms[0][1]:])]
    out = []
    for i, (s, e, d) in enumerate(ms):
        out.append((d, sent[e:ms[i + 1][0] if i + 1 < len(ms) else len(sent)]))
    if clean(prefix):
        if not clean(out[0][1]):
            out[0] = (out[0][0], prefix)
        else:
            out.insert(0, (None, prefix))
    return out


def working_days(start, end, wk):
    days, d = [], start
    while d <= end and len(days) < 120:
        if not (wk and d.weekday() >= 5):
            days.append(d)
        d += timedelta(days=1)
    return days


def parse_plan(text, today=None, day1=None, wk=False, spread=False, end=None):
    """Daily plan: tasks with the day they belong to. A task with no day goes to today
    (or is spread over the project days). Returns [{day, text, dated}]."""
    today = today or date.today()
    base, cur, dated, items = day1 or today, today, False, []
    for sent in sentences(text):
        for d, chunk in _chunks(sent, find_dates(sent, today, base, wk)):
            if d:
                cur, dated = d, True
            t = clean(chunk)
            if t:
                items.append({"day": cur.isoformat(), "text": t, "dated": dated})
    if spread and end and end >= base:
        days, und = working_days(max(base, today), end, wk), [i for i in items if not i["dated"]]
        for k, it in enumerate(und):
            if days:
                it["day"] = days[min(len(days) - 1, k * len(days) // len(und))].isoformat()
    return items


def names(s):
    s = re.sub(r"^(?:is|are|name|names|:|-|ka|ke|hai|will be|hoga)\b[\s:,\-]*", "", (s or "").strip(), flags=re.I)
    s = re.split(r"\b(?:will|ko|is|are|working|handle|handling|doing|hai|hain|karenge|karega)\b", s, maxsplit=1, flags=re.I)[0]
    out = []
    for p in re.split(r"\band\b|\baur\b|&|\+|,", s, flags=re.I):
        p = p.strip(" .:-")
        if p:
            out.append(" ".join(w[:1].upper() + w[1:] for w in p.split()[:3]))
    return ", ".join(out)


KEYS = r"client|start|starts|starting|started|due|deadline|senior|analysts?|mentees?|call|calls|update|updates"
R_NAME = re.compile(r"^(?:(?:and|so|ok|okay)\s+)?(?:(?:this\s+is\s+)?(?:a\s+|the\s+)?(?:new|naya|nayi)\s+)?project"
                    r"(?:\s+name)?(?:\s+(?:is|called|named))?\s*[:\-]?\s*(.+)$", re.I)
R_CLIENT = re.compile(r"^(?:and\s+)?(?:for\s+)?client(?:\s+name)?\s*(?:is|:|-)?\s*(.+)$", re.I)
R_START = re.compile(r"^(?:and\s+)?(?:it\s+|project\s+)?(?:starts?|started|starting|begins?|shuru)\b", re.I)
R_DUE = re.compile(r"^(?:and\s+)?(?:it\s+|project\s+)?(?:is\s+)?(?:due|deadline|submit\w*|deliver\w*|ends?|end\s+date)\b", re.I)
R_SENIOR = re.compile(r"^(?:and\s+)?(?:the\s+)?senior(?:\s+analyst)?\b\s*(.*)$", re.I)
R_ANALYST = re.compile(rf"^(?:and\s+)?(?:the\s+)?(?:analysts?|mentees?|junior|jr)\b\s*(.*)$", re.I)
R_CALL = re.compile(r"\bcalls?\b|\bmeeting\b", re.I)
R_UPD = re.compile(r"\bupdates?\b|\binterim\b|\bprogress report\b", re.I)
R_DUR = re.compile(rf"\b{NUM}[\s\-]*(?:days?|din)\b", re.I)


R_NEXTKEY = re.compile(r"(?<!senior )\b(?:client|senior|analysts?|mentees?|due|deadline|starts?|starting|started)\b", re.I)


def head_tail(seg):
    """Cut a field phrase where the next field starts (so 'starting today analyst Rahul' is two fields)."""
    m = R_NEXTKEY.search(seg, 1)
    return (seg[:m.start()], seg[m.start():]) if m else (seg, "")


def _event(seg, today, kind):
    ds = find_dates(seg, today)
    if not ds:
        return []
    tm, h = find_time(seg), 10
    mi = 0
    if tm:
        h, mi = tm[0], tm[1]
    label = seg
    for s, e, _ in sorted(ds + ([(tm[2], tm[3], None)] if tm else []), key=lambda x: -x[0]):
        label = label[:s] + " " + label[e:]
    label = re.sub(r"\b(?:calls?|updates?|on|and|at|the|a)\b", " ", label, flags=re.I)
    label = clean(label)
    return [{"when": f"{d.isoformat()}T{h:02d}:{mi:02d}", "label": label} for _, _, d in ds]


def parse_project(text, today=None):
    """New project by voice. Returns project fields, the fields that were understood,
    dated plan items, and anything else kept as notes."""
    today = today or date.today()
    P = {"name": "", "client": "", "start_date": None, "due": None, "senior": "", "analyst": "",
         "updates": [], "calls": []}
    found, rest, dur, last = [], [], None, None
    queue = sentences(text)
    while queue:
        seg = queue.pop(0)
        m = R_NAME.match(seg) if not P["name"] else None
        if m:
            parts = re.split(rf"\b(?:{KEYS})\b", m.group(1), maxsplit=1, flags=re.I)
            nm = parts[0]
            md = R_DUR.search(nm)
            if md:  # "10 day project" said inside the name
                dur, nm = to_n(md.group(1)), nm[:md.start()]
            P["name"] = clean(nm)
            if P["name"]:
                found.append("name")
            if len(parts) > 1:
                queue.insert(0, m.group(1)[len(parts[0]):])
            last = None
            continue
        head, tail = head_tail(seg)
        m = R_CLIENT.match(head)
        if m and not P["client"]:
            P["client"] = clean(m.group(1))
            found.append("client")
            last = None
            if tail:
                queue.insert(0, tail)
            continue
        if R_START.match(head) and find_dates(head, today):
            P["start_date"] = find_dates(head, today)[0][2].isoformat()
            found.append("start_date")
            last = None
            if tail:
                queue.insert(0, tail)
            continue
        if R_DUE.match(head) and find_dates(head, today):
            P["due"] = find_dates(head, today)[-1][2].isoformat()
            found.append("due")
            last = None
            if tail:
                queue.insert(0, tail)
            continue
        m = R_SENIOR.match(head)
        if m:
            P["senior"] = names(m.group(1))
            found.append("senior")
            last = "senior"
            if tail:
                queue.insert(0, tail)
            continue
        m = R_ANALYST.match(head)
        if m:
            P["analyst"] = names(m.group(1))
            found.append("analyst")
            last = "analyst"
            if tail:
                queue.insert(0, tail)
            continue
        if last and len(seg.split()) <= 3 and not re.search(r"\d|call|update", seg, re.I) and not find_dates(seg, today):
            P[last] = ", ".join(x for x in (P[last], names(seg)) if x)
            continue
        last = None
        if R_CALL.search(seg) and find_dates(seg, today):
            P["calls"] += _event(seg, today, "call")
            found.append("calls")
            continue
        if R_UPD.search(seg) and find_dates(seg, today):
            P["updates"] += _event(seg, today, "update")
            found.append("updates")
            continue
        md = R_DUR.search(seg)
        if md and not re.search(rf"\bin\s+{NUM}\b|\b(?:day|din)[\s\-]*{NUM}\b", seg, re.I) and dur is None:
            dur = to_n(md.group(1))
            continue
        rest.append(seg)
    start = date.fromisoformat(P["start_date"]) if P["start_date"] else today
    if dur and not P["due"]:
        P["due"] = (start + timedelta(days=dur - 1)).isoformat()
        found.append("due")
    items = parse_plan(". ".join(rest), today, day1=start)
    P["updates"].sort(key=lambda x: x["when"])
    P["calls"].sort(key=lambda x: x["when"])
    return {"project": P, "found": sorted(set(found)),
            "items": [i for i in items if i["dated"]], "notes": [i["text"] for i in items if not i["dated"]]}


SEC_WORDS = r"(?:pointers?|points?|review|reviews?|feedback|notes?|observations?|comments?|learnings?|issues|action items?)"
R_PMARK = re.compile(r"\b(?:next|another|new|one more|ek aur|agla)\s+(?:point|pointer)\b|\b(?:point|pointer)\s*(?:number\s*)?"
                     rf"{NUM}\b", re.I)
R_ORDW = re.compile(r"^(?:first(?:ly)?|second(?:ly)?|third(?:ly)?|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
                    r"last(?:ly)?|finally|number\s+\w+)\b[\s,:.\-]*", re.I)


def parse_points(text, known=(), default="Review pointers"):
    """Review pointers by voice: the section name (spoken first, or an existing one) and each point."""
    text = text or ""
    section = default
    for name in sorted(known, key=len, reverse=True):
        m = re.match(r"\s*(?:section\s*[:\-]?\s*)?" + re.escape(name) + r"\b[\s:,.\-]*", text, re.I)
        if m:
            section, text = name, text[m.end():]
            break
    else:
        m = re.match(r"\s*(?:(?:new\s+)?(?:section|heading|category)\s+(?:called\s+|named\s+|is\s+)?)?"
                     rf"([A-Za-z][\w &/-]{{1,38}}?{SEC_WORDS})(?:\s+(?:section|list))?\s*(?:[:.\-,]|\bare\b|\bhain\b|$)", text, re.I)
        if m and len(m.group(1).split()) <= 4:
            section, text = " ".join(w[:1].upper() + w[1:] for w in m.group(1).split()), text[m.end():]
    text = R_PMARK.sub("\n", text)
    if len(set(w.lower() for w in re.findall(r"\b(first|second|third|fourth|fifth|sixth)\b", text, re.I))) >= 2:
        text = re.sub(r"\b(?:first|second|third|fourth|fifth|sixth)\b[,:]?", "\n", text, flags=re.I)  # said without pauses
    pts = []
    for p in re.split(r"[\n;!?।]+|(?<!\d)\.(?!\d)", text):
        p = R_ORDW.sub("", re.sub(r"\s+", " ", p).strip(" \t,:;.-–—"))
        p = clean(p) if len(p.split()) > 1 else p[:1].upper() + p[1:]
        if len(p) > 1:
            pts.append(p)
    return {"section": section, "points": pts}
