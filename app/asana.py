"""Keeps repair jobs in step with an Asana project, in both directions.

Set ASANA_TOKEN (a personal access token) and ASANA_PROJECT (the project's id) on the service to turn it on.
Set ASANA_READ_ONLY=1 to stop this app writing to Asana; jobs are then only read from it."""
import json
import os
import urllib.parse
import urllib.request

from . import services as sv
from .models import Job

API = "https://app.asana.com/api/1.0"
FIELDS = "name,notes,completed,completed_at,created_at,due_on,assignee.name,memberships.project.gid,memberships.section.name,permalink_url"


def ready():
    return bool(os.environ.get("ASANA_TOKEN") and os.environ.get("ASANA_PROJECT"))


def can_write():
    return ready() and os.environ.get("ASANA_READ_ONLY", "").strip().lower() not in ("1", "true", "yes", "on")


def _headers():
    return {"Authorization": "Bearer " + os.environ["ASANA_TOKEN"], "Accept": "application/json", "Content-Type": "application/json"}


def _get(path, params):
    req = urllib.request.Request(f"{API}{path}?{urllib.parse.urlencode(params)}", headers=_headers())
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def _send(method, path, data):
    req = urllib.request.Request(f"{API}{path}", data=json.dumps({"data": data}).encode(), headers=_headers(), method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return (json.load(resp) or {}).get("data") or {}


def section_kind(name):
    """What a section of the project stands for: a priority, 'done', 'skip' for notes that are not jobs, or None."""
    low = (name or "").strip().lower()
    if low in sv.JOB_SKIP_SECTIONS:
        return "skip"
    for word, kind in (("emergency", "emergency"), ("urgent", "urgent"), ("complet", "done"), ("remedial", "routine"), ("repair", "routine"), ("routine", "routine")):
        if word in low:
            return kind
    return None


def fetch_tasks():
    project, tasks, offset = os.environ["ASANA_PROJECT"], [], None
    for _ in range(20):  # at most 2,000 tasks
        params = {"project": project, "opt_fields": FIELDS, "limit": 100}
        if offset:
            params["offset"] = offset
        page = _get("/tasks", params)
        tasks += page.get("data", [])
        offset = (page.get("next_page") or {}).get("offset")
        if not offset:
            return tasks, True
    return tasks, False  # more than could be read: the list is not complete


def to_job(task, project=None):
    """One Asana task as a job record, or None when it sits in a section that is not for jobs."""
    section = next((m["section"]["name"] for m in task.get("memberships", []) if m.get("section") and (not project or (m.get("project") or {}).get("gid", project) == project)), "")
    kind = section_kind(section)
    if kind == "skip" or not (task.get("name") or "").strip():
        return None
    done = bool(task.get("completed"))
    return {"key": task["gid"], "title": task["name"].strip(), "detail": task.get("notes") or "", "priority": None if kind == "done" else (kind or "routine"),  # a completed section says nothing about priority
            "status": "done" if done else "open", "reported": (task.get("created_at") or "")[:10], "due": task.get("due_on"), "completed": (task.get("completed_at") or "")[:10] if done else None,
            "assignee": (task.get("assignee") or {}).get("name"), "link": task.get("permalink_url")}


def sync():
    """Fetch the project's tasks and add or update the matching jobs. Returns the counts."""
    project = os.environ["ASANA_PROJECT"]
    tasks, complete = fetch_tasks()
    jobs = [j for j in (to_job(t, project) for t in tasks) if j]
    result = sv.import_jobs({"format": "gain-maintenance-1", "jobs": jobs}, source="Asana")
    if complete:  # a linked job whose task has left the project is marked, never deleted
        seen = {t["gid"] for t in tasks}
        for job in Job.query.filter(Job.source_key.isnot(None)).all():
            job.gone = job.source_key not in seen
    sv.set_setting("last_job_sync", sv.now_text())
    return result


# ---------------------------------------------------------------- writing to Asana

def sections():
    found = {}
    for s in _get(f"/projects/{os.environ['ASANA_PROJECT']}/sections", {"opt_fields": "name", "limit": 100}).get("data", []):
        kind = section_kind(s.get("name"))
        if kind and kind not in found:
            found[kind] = s["gid"]
    return found


def _place(gid, priority, done):
    """Move the task to the section that matches: the completed section once done, otherwise the one for its priority."""
    section = sections().get("done" if done else priority)
    if section:
        _send("POST", f"/sections/{section}/addTask", {"task": gid})


def push_new(title, detail, priority, due, done):
    """Create the task in the project. Returns its id and its address."""
    data = {"name": title, "notes": detail or "", "projects": [os.environ["ASANA_PROJECT"]]}
    if due:
        data["due_on"] = due.isoformat()
    task = _send("POST", "/tasks?opt_fields=permalink_url", data)
    _place(task["gid"], priority, done)
    if done:
        _send("PUT", f"/tasks/{task['gid']}", {"completed": True})
    return task["gid"], task.get("permalink_url")


def push_changes(gid, changes, priority, done):
    """Send only what was changed here, so nothing changed in Asana in the meantime is overwritten."""
    data = {}
    if "title" in changes:
        data["name"] = changes["title"]
    if "detail" in changes:
        data["notes"] = changes["detail"] or ""
    if "due" in changes:
        data["due_on"] = changes["due"].isoformat() if changes["due"] else None
    if "status" in changes:
        data["completed"] = done
    if data:
        _send("PUT", f"/tasks/{gid}", data)
    if "status" in changes or ("priority" in changes and not done):
        _place(gid, priority, done)


def comment(gid, text):
    _send("POST", f"/tasks/{gid}/stories", {"text": text})
