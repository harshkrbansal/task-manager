import csv
import io
import json
import os
import re
import subprocess
import tempfile
import socket
import sqlite3
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

import voice

FROZEN = getattr(sys, "frozen", False)
BASE = Path(sys._MEIPASS) if FROZEN else Path(__file__).parent  # bundled files
DATA = Path(sys.executable).parent if FROZEN else BASE  # tasks.db sits next to the exe
DB = DATA / "tasks.db"
EXPORT = DATA / "powerbi"  # CSV files for Power BI
URL = "http://127.0.0.1:8000"
MORNING_HOUR = 9  # daily summary time (24h)
EVENING_HOUR = 18  # evening check-in for the day plan (24h)
EXPORT_ENABLED = False  # True = keep CSV copies of your data in the powerbi folder (off for privacy)


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL, notes TEXT DEFAULT '', due TEXT,
            priority TEXT DEFAULT 'Medium', category TEXT DEFAULT '',
            done INTEGER DEFAULT 0, reminders TEXT DEFAULT '[60]',
            fired TEXT DEFAULT '[]', snooze_until TEXT,
            repeat TEXT DEFAULT '', created TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        c.execute("""CREATE TABLE IF NOT EXISTS points(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, section TEXT NOT NULL,
            day TEXT NOT NULL, text TEXT NOT NULL, done INTEGER DEFAULT 0, done_on TEXT, created TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS plan_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, day TEXT NOT NULL,
            text TEXT NOT NULL, done INTEGER DEFAULT 0, done_on TEXT, orig_day TEXT,
            carried INTEGER DEFAULT 0, created TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS projects(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, client TEXT DEFAULT '',
            status TEXT DEFAULT 'Active', due TEXT, notes TEXT DEFAULT '', created TEXT)""")
        have = [r["name"] for r in c.execute("PRAGMA table_info(tasks)")]
        for col, typ in (("project_id", "INTEGER"), ("completed_on", "TEXT"),
                         ("postponed", "INTEGER DEFAULT 0"), ("orig_due", "TEXT")):
            if col not in have:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {col} {typ}")  # keeps old tasks
        pcols = [r["name"] for r in c.execute("PRAGMA table_info(projects)")]
        for col, typ in (("start_date", "TEXT"), ("senior", "TEXT DEFAULT ''"), ("analyst", "TEXT DEFAULT ''"),
                         ("extra", "TEXT DEFAULT ''"), ("updates", "TEXT DEFAULT '[]'"),
                         ("calls", "TEXT DEFAULT '[]'"), ("reminders", "TEXT DEFAULT '[1440,120]'"),
                         ("pfired", "TEXT DEFAULT '[]'"), ("hold_log", "TEXT DEFAULT '[]'"), ("completed_on", "TEXT"), ("fb_next", "TEXT"),
                         ("feedback", "TEXT DEFAULT ''"), ("feedback_on", "TEXT")):
            if col not in pcols:
                c.execute(f"ALTER TABLE projects ADD COLUMN {col} {typ}")


def notify(title, msg):
    print(f"[ALERT] {title}: {msg}")
    try:
        from winotify import Notification, audio
        n = Notification(app_id="Task Manager", title=title, msg=msg, launch=URL)
        n.set_audio(audio.Default, loop=False)
        n.add_actions(label="Open tasks", launch=URL)
        n.show()
    except Exception as e:  # not on Windows or winotify missing
        print("  (desktop notification unavailable:", e, ")")


def human(delta):
    m = int(abs(delta.total_seconds()) // 60)
    if m < 60:
        return f"{m} min"
    if m < 1440:
        return f"{m // 60} hr {m % 60} min" if m % 60 else f"{m // 60} hr"
    d = m // 1440
    return f"{d} day{'s' if d > 1 else ''}"


def roll_plan():
    """Plan items left unchecked on an earlier day move to today (only for Active projects)."""
    today = datetime.now().date().isoformat()
    with db() as c:
        c.execute("""UPDATE plan_items SET carried=carried+CAST(julianday(?)-julianday(day) AS INTEGER), day=?
                     WHERE done=0 AND day<? AND project_id IN (SELECT id FROM projects WHERE status='Active')""",
                  (today, today, today))


def prow(r):
    d = dict(r)
    for k in ("updates", "calls", "reminders", "pfired", "hold_log"):
        d[k] = json.loads(d.get(k) or "[]")
    return d


def p_events(d):
    ev = []
    for kind, items in (("Update", d["updates"]), ("Call", d["calls"])):
        for i in items:
            if i.get("when") and i.get("status", "pending") == "pending":  # done / not needed: no alerts
                ev.append((kind, i.get("label") or f"Project {kind.lower()}", datetime.fromisoformat(i["when"])))
    if d.get("due"):  # a due date counts as end of day (17:00)
        ev.append(("Due", "Project due date", datetime.fromisoformat(d["due"][:10]).replace(hour=17)))
    return ev


def triggers(d):
    for kind, label, when in p_events(d):
        for off in d["reminders"]:
            key = f"{kind}|{when.isoformat(timespec='minutes')}|{off}"
            yield key, kind, label, when, when - timedelta(minutes=off)


def check():
    now = datetime.now()
    with db() as c:
        for t in c.execute("SELECT * FROM tasks WHERE done=0").fetchall():
            # snoozed reminder
            if t["snooze_until"] and now >= datetime.fromisoformat(t["snooze_until"]):
                due = f" (due {t['due'].replace('T', ' ')})" if t["due"] else ""
                notify("Snoozed reminder", t["title"] + due)
                c.execute("UPDATE tasks SET snooze_until=NULL WHERE id=?", (t["id"],))
            if not t["due"]:
                continue
            due = datetime.fromisoformat(t["due"])
            fired = json.loads(t["fired"])
            hit = [o for o in json.loads(t["reminders"])
                   if o not in fired and now >= due - timedelta(minutes=o)]
            if hit:
                fired += hit
                c.execute("UPDATE tasks SET fired=? WHERE id=?", (json.dumps(fired), t["id"]))
                when = (f"Due in {human(due - now)}" if due > now
                        else f"Overdue by {human(now - due)}")
                notify(t["title"], when)
        # project updates, calls and due dates
        for r in c.execute("SELECT * FROM projects WHERE status='Active'").fetchall():
            d = prow(r)
            fired, hit = set(d["pfired"]), {}
            for k, kind, label, when, trig in triggers(d):
                if k not in fired and now >= trig:
                    fired.add(k)
                    if now <= when + timedelta(hours=24):  # skip long-past events
                        hit[(kind, label, when)] = 1
            if len(fired) != len(d["pfired"]):
                c.execute("UPDATE projects SET pfired=? WHERE id=?", (json.dumps(sorted(fired)), d["id"]))
            for kind, label, when in hit:
                gap = f"in {human(when - now)}" if when > now else f"{human(now - when)} ago"
                notify(f"{kind}: {label}", f"{d['name']} ({gap})")
        # client feedback reminders: every 5 days after completion until feedback is added
        for r in c.execute("SELECT id,name,fb_next FROM projects WHERE status='Completed' "
                           "AND fb_next IS NOT NULL").fetchall():
            nxt = datetime.fromisoformat(r["fb_next"])
            if now >= nxt:
                while nxt <= now:
                    nxt += timedelta(days=5)
                c.execute("UPDATE projects SET fb_next=? WHERE id=?",
                          (nxt.isoformat(timespec="minutes"), r["id"]))
                notify("Get client feedback", f"{r['name']}: add the client's feedback to stop these reminders")
        # morning summary
        today = now.strftime("%Y-%m-%d")
        last = c.execute("SELECT v FROM meta WHERE k='summary'").fetchone()
        if now.hour >= MORNING_HOUR and (not last or last["v"] != today):
            c.execute("INSERT OR REPLACE INTO meta VALUES('summary',?)", (today,))
            rows = c.execute("SELECT due FROM tasks WHERE done=0 AND due IS NOT NULL").fetchall()
            n_today = sum(1 for r in rows if r["due"][:10] == today)
            n_over = sum(1 for r in rows if datetime.fromisoformat(r["due"]) < now
                         and r["due"][:10] != today)
            n_plan = c.execute("SELECT COUNT(*) FROM plan_items i JOIN projects p ON p.id=i.project_id "
                               "WHERE p.status='Active' AND i.done=0 AND i.day=?", (today,)).fetchone()[0]
            if n_today or n_over or n_plan:
                notify("Good morning", f"{n_today} due today, {n_over} overdue, "
                                       f"{n_plan} plan item{'s' if n_plan != 1 else ''} for today")
        # evening check-in: tick off the day plan, the rest moves to tomorrow
        last_e = c.execute("SELECT v FROM meta WHERE k='evening'").fetchone()
        if now.hour >= EVENING_HOUR and (not last_e or last_e["v"] != today):
            c.execute("INSERT OR REPLACE INTO meta VALUES('evening',?)", (today,))
            n_open = c.execute("SELECT COUNT(*) FROM plan_items i JOIN projects p ON p.id=i.project_id "
                               "WHERE p.status='Active' AND i.done=0 AND i.day=?", (today,)).fetchone()[0]
            if n_open:
                notify("Evening check-in", f"{n_open} plan item{'s' if n_open != 1 else ''} still unchecked. "
                                           "Tick what you finished; the rest moves to tomorrow.")


TASKS_SQL = """SELECT t.id, t.title, COALESCE(p.name,'') AS project, COALESCE(p.client,'') AS client,
    t.category, t.priority, CASE WHEN t.done=1 THEN 'Done' ELSE 'Open' END AS status,
    COALESCE(t.due,'') AS due, COALESCE(t.created,'') AS created,
    COALESCE(t.completed_on,'') AS completed_on, t.repeat, t.notes
    FROM tasks t LEFT JOIN projects p ON p.id=t.project_id ORDER BY t.id"""
PROJ_SQL = ("SELECT id, name, client, status, COALESCE(due,'') AS due, "
            "COALESCE(created,'') AS created, notes FROM projects ORDER BY id")
_last = {}


def export_csv():
    """Keep tasks.csv and projects.csv up to date for Power BI (rewritten only on change)."""
    try:
        EXPORT.mkdir(exist_ok=True)
        with db() as c:
            for name, sql in (("tasks.csv", TASKS_SQL), ("projects.csv", PROJ_SQL)):
                cur = c.execute(sql)
                buf = io.StringIO(newline="")
                w = csv.writer(buf)
                w.writerow([d[0] for d in cur.description])
                w.writerows(cur.fetchall())
                text = buf.getvalue()
                if _last.get(name) == text and (EXPORT / name).exists():
                    continue
                tmp = EXPORT / (name + ".tmp")
                tmp.write_text(text, encoding="utf-8-sig", newline="")
                tmp.replace(EXPORT / name)
                _last[name] = text
    except Exception as e:  # e.g. file open in Power BI at that moment; retry next cycle
        print("export error:", e)


def loop():
    while True:
        try:
            roll_plan()
            check()
        except Exception as e:
            print("checker error:", e)
        if EXPORT_ENABLED:
            export_csv()
        time.sleep(30)


@asynccontextmanager
async def lifespan(_):
    init()
    threading.Thread(target=loop, daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan)
# only answer requests addressed to this PC itself (blocks DNS-rebinding tricks from websites)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


class TaskIn(BaseModel):
    title: str
    notes: str = ""
    due: Optional[str] = None
    priority: str = "Medium"
    category: str = ""
    reminders: list[int] = [60]
    repeat: str = ""
    project_id: Optional[int] = None


def row(r):
    d = dict(r)
    d["reminders"] = json.loads(d["reminders"])
    d["done"] = bool(d["done"])
    d.pop("fired", None)
    return d


@app.get("/")
def index():
    return FileResponse(BASE / "index.html")


@app.get("/api/tasks")
def list_tasks():
    with db() as c:
        return [row(r) for r in c.execute("SELECT * FROM tasks ORDER BY id DESC")]


@app.post("/api/tasks")
def add(t: TaskIn):
    with db() as c:
        cur = c.execute(
            "INSERT INTO tasks(title,notes,due,priority,category,reminders,repeat,project_id,created)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (t.title.strip(), t.notes, t.due or None, t.priority, t.category,
             json.dumps(sorted(set(t.reminders))), t.repeat, t.project_id, datetime.now().isoformat()))
        return {"id": cur.lastrowid}


@app.put("/api/tasks/{tid}")
def edit(tid: int, t: TaskIn):
    with db() as c:  # editing resets which reminders already fired
        c.execute(
            "UPDATE tasks SET title=?,notes=?,due=?,priority=?,category=?,reminders=?,"
            "repeat=?,project_id=?,fired='[]',snooze_until=NULL WHERE id=?",
            (t.title.strip(), t.notes, t.due or None, t.priority, t.category,
             json.dumps(sorted(set(t.reminders))), t.repeat, t.project_id, tid))
    return {"ok": True}


@app.delete("/api/tasks/{tid}")
def delete(tid: int):
    with db() as c:
        c.execute("DELETE FROM tasks WHERE id=?", (tid,))
    return {"ok": True}


@app.post("/api/tasks/{tid}/toggle")
def toggle(tid: int):
    with db() as c:
        t = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404)
        if not t["done"] and t["repeat"] and t["due"]:  # repeating: roll forward
            step = timedelta(days=1 if t["repeat"] == "daily" else 7)
            nxt = datetime.fromisoformat(t["due"])
            while nxt <= datetime.now():
                nxt += step
            c.execute("UPDATE tasks SET due=?,fired='[]',snooze_until=NULL WHERE id=?",
                      (nxt.isoformat(timespec="minutes"), tid))
        else:
            c.execute("UPDATE tasks SET done=1-done, completed_on=CASE WHEN done=0 THEN ? ELSE NULL END WHERE id=?",
                      (datetime.now().isoformat(timespec="minutes"), tid))
    return {"ok": True}


class PostponeIn(BaseModel):
    days: Optional[int] = None
    due: Optional[str] = None


@app.post("/api/tasks/{tid}/postpone")
def postpone(tid: int, h: PostponeIn):
    with db() as c:
        t = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404)
        now = datetime.now()
        if h.due:
            try:
                new = datetime.fromisoformat(h.due)
            except ValueError:
                raise HTTPException(400, "Please give a valid date and time.")
        elif h.days and 0 < h.days <= 365:
            new = (datetime.fromisoformat(t["due"]) if t["due"]
                   else now.replace(hour=9, minute=0, second=0, microsecond=0))
            new += timedelta(days=h.days)
            while new <= now:  # never land in the past
                new += timedelta(days=1)
        else:
            raise HTTPException(400, "Please give a number of days or a date.")
        c.execute("UPDATE tasks SET due=?, orig_due=COALESCE(orig_due,?), postponed=postponed+1, "
                  "fired='[]', snooze_until=NULL WHERE id=?",
                  (new.isoformat(timespec="minutes"), t["due"], tid))
    return {"due": new.isoformat(timespec="minutes")}


@app.post("/api/tasks/{tid}/snooze")
def snooze(tid: int, minutes: int = 60):
    until = (datetime.now() + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    with db() as c:
        c.execute("UPDATE tasks SET snooze_until=? WHERE id=?", (until, tid))
    return {"until": until}


class ProjectIn(BaseModel):
    name: str
    client: str = ""
    status: str = "Active"
    start_date: Optional[str] = None
    due: Optional[str] = None
    senior: str = ""
    analyst: str = ""
    extra: str = ""
    notes: str = ""
    updates: list[dict] = []
    calls: list[dict] = []
    reminders: list[int] = [1440, 120]  # 1 day and 2 hours before


def clean(items):
    return sorted(({"when": str(i["when"])[:16], "label": str(i.get("label", ""))[:200],
                    "status": i.get("status") if i.get("status") in ("done", "skipped") else "pending"}
                   for i in items if i.get("when")), key=lambda i: i["when"])


def passed_keys(d, now):
    """Reminder keys already in the past (not replayed), except one catch-up for an upcoming event."""
    passed = {}
    for k, kind, label, when, trig in triggers(d):
        if trig <= now:
            passed.setdefault((kind, when), []).append((trig, k))
    mark = []
    for (kind, when), lst in passed.items():
        lst.sort()
        mark += [k for _, k in (lst if when <= now else lst[:-1])]
    return mark


def fields(p, old_fired=()):
    d = {"updates": clean(p.updates), "calls": clean(p.calls), "due": p.due or None,
         "reminders": sorted(set(p.reminders))}
    mark = passed_keys(d, datetime.now())
    return (p.name.strip(), p.client, p.status, p.start_date or None, p.due or None,
            p.senior.strip(), p.analyst.strip(), p.extra, p.notes,
            json.dumps(d["updates"]), json.dumps(d["calls"]), json.dumps(d["reminders"]),
            json.dumps(sorted(set(old_fired) | set(mark))))


@app.get("/api/projects")
def list_projects():
    with db() as c:
        out = []
        for r in c.execute("SELECT * FROM projects ORDER BY id DESC"):
            d = prow(r)
            d.pop("pfired")
            out.append(d)
        return out


@app.post("/api/projects")
def add_project(p: ProjectIn):
    p.status = "Active"  # status only changes through the project buttons, so it is always logged
    with db() as c:
        cur = c.execute("""INSERT INTO projects(name,client,status,start_date,due,senior,analyst,extra,notes,
                           updates,calls,reminders,pfired,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        fields(p) + (datetime.now().isoformat(),))
        return {"id": cur.lastrowid}


@app.put("/api/projects/{pid}")
def edit_project(pid: int, p: ProjectIn):
    with db() as c:
        r = c.execute("SELECT pfired,status FROM projects WHERE id=?", (pid,)).fetchone()
        if not r:
            raise HTTPException(404)
        p.status = r["status"]  # status only changes through the project buttons (hold, done...)
        c.execute("""UPDATE projects SET name=?,client=?,status=?,start_date=?,due=?,senior=?,analyst=?,extra=?,
                     notes=?,updates=?,calls=?,reminders=?,pfired=? WHERE id=?""",
                  fields(p, json.loads(r["pfired"] or "[]")) + (pid,))
    return {"ok": True}


class ActionIn(BaseModel):
    action: str  # hold, resume, done, reopen, feedback
    date: str
    reason: str = ""


@app.post("/api/projects/{pid}/action")
def project_action(pid: int, h: ActionIn):
    note = h.reason.strip()
    if not note and h.action != "done":
        raise HTTPException(400, "Please fill in the reason / feedback.")
    try:
        day = datetime.fromisoformat(h.date[:10]).date()
    except ValueError:
        raise HTTPException(400, "Please give a valid date.")
    now = datetime.now()
    with db() as c:
        r = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not r:
            raise HTTPException(404)
        d = prow(r)
        st, a, sets = d["status"], h.action, {}
        if a == "hold" and st == "Active":
            sets["status"], label = "On Hold", "Hold"
        elif a == "resume" and st == "On Hold":
            sets["status"], label = "Active", "Resume"
        elif a == "done" and st == "Active":
            first = datetime(day.year, day.month, day.day, 9) + timedelta(days=5)  # feedback reminder
            sets.update(status="Completed", completed_on=day.isoformat(), feedback="", feedback_on=None,
                        fb_next=first.isoformat(timespec="minutes"))
            label = "Done"
        elif a == "reopen" and st == "Completed":
            sets.update(status="Active", completed_on=None, fb_next=None)
            label = "Reopen"
        elif a == "feedback" and st == "Completed":
            sets.update(feedback=note[:2000], feedback_on=day.isoformat(), fb_next=None)
            label = "Feedback"
        else:
            raise HTTPException(400, "That change isn't possible for this project right now.")
        fired = set(d["pfired"])
        if a in ("resume", "reopen"):  # don't replay alerts that fell due meanwhile
            fired |= set(passed_keys(d, now))
        sets["hold_log"] = json.dumps(d["hold_log"] + [{"action": label, "date": day.isoformat(),
                                      "reason": note[:500], "logged": now.isoformat(timespec="minutes")}])
        sets["pfired"] = json.dumps(sorted(fired))
        c.execute("UPDATE projects SET " + ",".join(f"{k}=?" for k in sets) + " WHERE id=?",
                  (*sets.values(), pid))  # column names above are fixed in code, never user input
    return {"status": sets.get("status", st)}


class PlanIn(BaseModel):
    items: list[dict]  # [{"day": "2026-10-20", "text": "Search CPC classes"}]


@app.get("/api/plan")
def list_plan():
    roll_plan()
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM plan_items ORDER BY day, id")]


@app.post("/api/projects/{pid}/plan")
def add_plan(pid: int, h: PlanIn):
    rows = []
    for i in h.items[:500]:
        text = str(i.get("text", "")).strip()[:300]
        try:
            day = datetime.fromisoformat(str(i.get("day", ""))[:10]).date().isoformat()
        except ValueError:
            continue
        if text:
            rows.append((pid, day, text, day, datetime.now().isoformat(timespec="minutes")))
    if not rows:
        raise HTTPException(400, "Add at least one task with a date.")
    with db() as c:
        if not c.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404)
        c.executemany("INSERT INTO plan_items(project_id,day,text,orig_day,created) VALUES(?,?,?,?,?)", rows)
    roll_plan()  # anything dated in the past starts today
    return {"added": len(rows)}


@app.post("/api/plan/{iid}/toggle")
def toggle_plan(iid: int):
    with db() as c:
        c.execute("UPDATE plan_items SET done=1-done, done_on=CASE WHEN done=0 THEN ? ELSE NULL END WHERE id=?",
                  (datetime.now().isoformat(timespec="minutes"), iid))
    return {"ok": True}


@app.delete("/api/plan/{iid}")
def delete_plan(iid: int):
    with db() as c:
        c.execute("DELETE FROM plan_items WHERE id=?", (iid,))
    return {"ok": True}


class PlanEdit(BaseModel):
    day: Optional[str] = None
    text: Optional[str] = None


@app.put("/api/plan/{iid}")
def edit_plan(iid: int, h: PlanEdit):
    with db() as c:
        r = c.execute("SELECT * FROM plan_items WHERE id=?", (iid,)).fetchone()
        if not r:
            raise HTTPException(404)
        text = (h.text if h.text is not None else r["text"]).strip()[:300]
        try:
            day = datetime.fromisoformat((h.day or r["day"])[:10]).date().isoformat()
        except ValueError:
            raise HTTPException(400, "Please give a valid date.")
        if not text:
            raise HTTPException(400, "The task can't be empty.")
        c.execute("UPDATE plan_items SET text=?, day=? WHERE id=?", (text, day, iid))
    return {"ok": True}


class PointsIn(BaseModel):
    section: str
    day: Optional[str] = None
    items: list[str]


@app.get("/api/points")
def list_points():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM points ORDER BY day, id")]


@app.post("/api/projects/{pid}/points")
def add_points(pid: int, h: PointsIn):
    section = h.section.strip()[:60] or "Notes"
    try:
        day = datetime.fromisoformat((h.day or "")[:10]).date().isoformat()
    except ValueError:
        day = datetime.now().date().isoformat()
    rows = [(pid, section, day, t.strip()[:500], datetime.now().isoformat(timespec="minutes"))
            for t in h.items[:300] if t.strip()]
    if not rows:
        raise HTTPException(400, "Add at least one point.")
    with db() as c:
        if not c.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404)
        c.executemany("INSERT INTO points(project_id,section,day,text,created) VALUES(?,?,?,?,?)", rows)
    return {"added": len(rows)}


@app.post("/api/points/{iid}/toggle")
def toggle_point(iid: int):
    with db() as c:
        c.execute("UPDATE points SET done=1-done, done_on=CASE WHEN done=0 THEN ? ELSE NULL END WHERE id=?",
                  (datetime.now().isoformat(timespec="minutes"), iid))
    return {"ok": True}


@app.delete("/api/points/{iid}")
def delete_point(iid: int):
    with db() as c:
        c.execute("DELETE FROM points WHERE id=?", (iid,))
    return {"ok": True}


class ParseIn(BaseModel):
    mode: str  # plan, project, points
    text: str
    project_id: Optional[int] = None
    day1: Optional[str] = None
    wk: bool = False
    spread: bool = False


@app.post("/api/parse")
def parse_text(h: ParseIn):
    """Turns what was said (as text) into a preview. Nothing is saved here."""
    today = datetime.now().date()
    with db() as c:
        projs = [dict(r) for r in c.execute("SELECT id,name,due,status FROM projects")]
        known = ([r[0] for r in c.execute("SELECT DISTINCT section FROM points WHERE project_id=?", (h.project_id,))]
                 if h.project_id else [])
    low = h.text.lower()
    guess = max((p for p in projs if len(p["name"]) >= 3 and p["name"].lower() in low),
                key=lambda p: len(p["name"]), default=None)
    if h.mode == "project":
        return voice.parse_project(h.text, today)
    if h.mode == "points":
        return {**voice.parse_points(h.text, known), "project_guess": guess["id"] if guess else None}
    try:
        day1 = datetime.fromisoformat(h.day1[:10]).date() if h.day1 else today
    except ValueError:
        day1 = today
    sel = next((p for p in projs if p["id"] == h.project_id), guess)
    end = datetime.fromisoformat(sel["due"][:10]).date() if sel and sel["due"] else None
    text = h.text
    if guess:  # "For Acme invalidity: today search..." -> the project name is not part of the task
        text = re.sub(r"^\s*(?:for\s+)?" + re.escape(guess["name"]) + r"\s*[:,\-]\s*", "", text, flags=re.I)
    return {"items": voice.parse_plan(text, today, day1, h.wk, h.spread, end),
            "project_guess": guess["id"] if guess else None}


def speech_files():
    """The offline speech engine (whisper-cli.exe) and model (ggml-*.bin), if you have put them in the speech folder."""
    d = DATA / "speech"
    if not d.exists():
        return None, None
    exe = next((p for n in ("whisper-cli.exe", "whisper-cli", "main.exe") for p in d.rglob(n)), None)
    models = sorted(d.rglob("ggml-*.bin"), key=lambda p: p.stat().st_size, reverse=True)
    return exe, (models[0] if models else None)


@app.get("/api/speech/status")
def speech_status():
    exe, model = speech_files()
    return {"ready": bool(exe and model), "engine": exe.name if exe else None, "model": model.name if model else None}


PROMPT = ("Daily work plan. Aaj search karna hai, kal review. Day 1, day 2. Project, client, senior analyst, "
          "analyst, update, call, review pointers.")


def run_whisper(exe, model, wav, lang):
    cmd = [str(exe), "-m", str(model), "-f", wav, "-nt", "-np", "-t", str(min(8, os.cpu_count() or 4)),
           "--prompt", PROMPT] + (["-l", lang] if lang in ("en", "hi") else ["-l", "auto"])
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
                       stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "")[-300:])
    text = re.sub(r"\[[A-Z_ ]+\]", " ", r.stdout or "")  # [BLANK_AUDIO] and similar
    return re.sub(r"\s+", " ", text).strip()


@app.post("/api/transcribe")
async def transcribe(request: Request, lang: str = "auto"):
    """Audio (16 kHz WAV) in, text out. The audio is processed on this PC and deleted straight away."""
    exe, model = speech_files()
    if not (exe and model):
        raise HTTPException(501, "The offline speech engine is not installed yet. Type or paste your text instead.")
    body = await request.body()
    if len(body) > 90_000_000 or len(body) < 1000:
        raise HTTPException(400, "The recording is empty or too long.")
    fd, path = tempfile.mkstemp(suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        text = await run_in_threadpool(run_whisper, exe, model, path, lang)
    except RuntimeError as e:
        raise HTTPException(500, f"The speech engine stopped: {e}")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return {"text": text}


class ItemIn(BaseModel):
    kind: str  # "update" or "call"
    index: int
    status: str  # pending, done, skipped


@app.post("/api/projects/{pid}/item")
def project_item(pid: int, h: ItemIn):
    if h.kind not in ("update", "call") or h.status not in ("pending", "done", "skipped"):
        raise HTTPException(400, "Invalid request.")
    col = "updates" if h.kind == "update" else "calls"
    with db() as c:
        r = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not r:
            raise HTTPException(404)
        d = prow(r)
        if not 0 <= h.index < len(d[col]):
            raise HTTPException(400, "Item not found.")
        d[col][h.index]["status"] = h.status
        fired = set(d["pfired"]) | set(passed_keys(d, datetime.now()))
        c.execute(f"UPDATE projects SET {col}=?, pfired=? WHERE id=?",
                  (json.dumps(d[col]), json.dumps(sorted(fired)), pid))
    return {"ok": True}


@app.delete("/api/projects/{pid}")
def delete_project(pid: int):
    with db() as c:  # tasks are kept, just unlinked
        c.execute("UPDATE tasks SET project_id=NULL WHERE project_id=?", (pid,))
        c.execute("DELETE FROM plan_items WHERE project_id=?", (pid,))
        c.execute("DELETE FROM points WHERE project_id=?", (pid,))
        c.execute("DELETE FROM projects WHERE id=?", (pid,))
    return {"ok": True}


if __name__ == "__main__":
    probe = socket.socket()
    running = probe.connect_ex(("127.0.0.1", 8000)) == 0
    probe.close()
    if "--silent" not in sys.argv:
        threading.Timer(1.5, lambda: webbrowser.open(URL)).start()
    if not running:  # already running? just open the page
        uvicorn.run(app, host="127.0.0.1", port=8000, log_config=None)
