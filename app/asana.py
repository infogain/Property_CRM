"""Brings repair jobs in from an Asana project. Read only: nothing is ever written to Asana.

Set ASANA_TOKEN (a personal access token) and ASANA_PROJECT (the project's id) on the service to turn it on."""
import json
import os
import urllib.parse
import urllib.request

from . import services as sv

API = "https://app.asana.com/api/1.0"
FIELDS = "name,notes,completed,completed_at,created_at,due_on,assignee.name,memberships.project.gid,memberships.section.name,permalink_url"


def ready():
    return bool(os.environ.get("ASANA_TOKEN") and os.environ.get("ASANA_PROJECT"))


def _get(path, params):
    req = urllib.request.Request(f"{API}{path}?{urllib.parse.urlencode(params)}", headers={"Authorization": "Bearer " + os.environ["ASANA_TOKEN"], "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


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
            break
    return tasks


def to_job(task, project=None):
    """One Asana task as a job record, or None when it sits in a section that is not for jobs."""
    section = next((m["section"]["name"] for m in task.get("memberships", []) if m.get("section") and (not project or (m.get("project") or {}).get("gid", project) == project)), "")
    low = section.strip().lower()
    if low in sv.JOB_SKIP_SECTIONS or not (task.get("name") or "").strip():
        return None
    done = bool(task.get("completed"))
    return {"key": task["gid"], "title": task["name"].strip(), "detail": task.get("notes") or "", "priority": "emergency" if "emergency" in low else ("urgent" if "urgent" in low else "routine"),
            "status": "done" if done else "open", "reported": (task.get("created_at") or "")[:10], "due": task.get("due_on"), "completed": (task.get("completed_at") or "")[:10] if done else None,
            "assignee": (task.get("assignee") or {}).get("name"), "link": task.get("permalink_url")}


def sync():
    """Fetch the project's tasks and add or update the matching jobs. Returns the counts."""
    project = os.environ["ASANA_PROJECT"]
    jobs = [j for j in (to_job(t, project) for t in fetch_tasks()) if j]
    result = sv.import_jobs({"format": "gain-maintenance-1", "jobs": jobs}, source="Asana")
    sv.set_setting("last_job_sync", sv.now_text())
    return result
