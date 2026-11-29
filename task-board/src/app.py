"""Task Board: one Lambda function behind a function URL.

GET  /                       the web page (static/index.html)
GET  /api/tickets            all tickets
POST /api/tickets            create tickets: {"tickets": [{title, description, ...}]}
PATCH /api/tickets/{id}      update fields of one ticket (status, title, ...)
DELETE /api/tickets/{id}     delete one ticket
POST /api/generate-stories   {"notes": "..."} -> proposed stories (not saved)
POST /api/agenda             {"meeting_date": "YYYY-MM-DD", "since": "YYYY-MM-DD"?}
GET  /api/agendas            saved agendas, newest first
DELETE /api/agendas/{id}     delete one agenda

Every /api call needs the shared password in the X-App-Password header.
"""

import base64
import hmac
import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import boto3

STATUSES = ["todo", "in_progress", "blocked", "done"]
STATUS_LABELS = {"todo": "To Do", "in_progress": "In Progress", "blocked": "Blocked", "done": "Done"}
TICKET_FIELDS = {"title", "description", "acceptance_criteria", "status", "assignee"}

TABLE_NAME = os.environ.get("TABLE_NAME", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
MODEL_ID = os.environ.get("MODEL_ID", "anthropic.claude-opus-5-5")
REGION = os.environ.get("AWS_REGION", "us-east-1")

INDEX_HTML = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

_table = None
_claude = None


class AppError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------- plumbing

def table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb", region_name=REGION).Table(TABLE_NAME)
    return _table


def claude():
    global _claude
    if _claude is None:
        from anthropic import AnthropicBedrockMantle  # imported lazily: only AI calls need it
        _claude = AnthropicBedrockMantle(aws_region=REGION, timeout=100.0, max_retries=1)
    return _claude


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def respond(status, body=None, content_type="application/json"):
    if content_type == "application/json":
        body = json.dumps(body if body is not None else {})
    return {
        "statusCode": status,
        "headers": {"Content-Type": content_type, "Cache-Control": "no-store"},
        "body": body,
    }


def read_body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise AppError(400, "Request body is not valid JSON.")
    if not isinstance(data, dict):
        raise AppError(400, "Request body must be a JSON object.")
    return data


def check_password(event):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    given = headers.get("x-app-password", "")
    if not APP_PASSWORD or not hmac.compare_digest(given.encode(), APP_PASSWORD.encode()):
        raise AppError(401, "Wrong password.")


def scan_all():
    items, kwargs = [], {}
    while True:
        page = table().scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def clean_text(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AppError(400, "Text fields must be strings.")
    return value.strip()[:limit]


def clean_criteria(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = [line for line in value.splitlines()]
    if not isinstance(value, list):
        raise AppError(400, "acceptance_criteria must be a list of strings.")
    out = [clean_text(v, 500) for v in value if isinstance(v, str)]
    return [v for v in out if v][:20]


# ---------------------------------------------------------------- tickets

def public_ticket(item):
    return {
        "id": item["pk"][2:],
        "title": item.get("title", ""),
        "description": item.get("description", ""),
        "acceptance_criteria": json.loads(item.get("acceptance_criteria", "[]")),
        "status": item.get("status", "todo"),
        "assignee": item.get("assignee", ""),
        "created_at": item.get("created_at", ""),
        "updated_at": item.get("updated_at", ""),
        "status_changed_at": item.get("status_changed_at", ""),
        "done_at": item.get("done_at", ""),
    }


def list_tickets():
    tickets = [public_ticket(i) for i in scan_all() if i.get("kind") == "ticket"]
    tickets.sort(key=lambda t: t["created_at"])
    return tickets


def create_tickets(body):
    incoming = body.get("tickets")
    if not isinstance(incoming, list) or not incoming:
        raise AppError(400, "Send {\"tickets\": [...]} with at least one ticket.")
    if len(incoming) > 50:
        raise AppError(400, "At most 50 tickets at a time.")
    created = []
    stamp = now_iso()
    with table().batch_writer() as batch:
        for t in incoming:
            if not isinstance(t, dict):
                raise AppError(400, "Each ticket must be an object.")
            title = clean_text(t.get("title"), 200)
            if not title:
                raise AppError(400, "Every ticket needs a title.")
            status = t.get("status") or "todo"
            if status not in STATUSES:
                raise AppError(400, f"Status must be one of {', '.join(STATUSES)}.")
            item = {
                "pk": "T#" + uuid.uuid4().hex[:12],
                "kind": "ticket",
                "title": title,
                "description": clean_text(t.get("description"), 4000),
                "acceptance_criteria": json.dumps(clean_criteria(t.get("acceptance_criteria"))),
                "status": status,
                "assignee": clean_text(t.get("assignee"), 60),
                "created_at": stamp,
                "updated_at": stamp,
                "status_changed_at": stamp,
                "done_at": stamp if status == "done" else "",
            }
            batch.put_item(Item=item)
            created.append(public_ticket(item))
    return created


def get_item(pk):
    item = table().get_item(Key={"pk": pk}).get("Item")
    if not item:
        raise AppError(404, "Not found.")
    return item


def update_ticket(ticket_id, body):
    item = get_item("T#" + ticket_id)
    changes = {k: v for k, v in body.items() if k in TICKET_FIELDS}
    if not changes:
        raise AppError(400, "Nothing to update.")
    stamp = now_iso()
    if "title" in changes:
        title = clean_text(changes["title"], 200)
        if not title:
            raise AppError(400, "Title cannot be empty.")
        item["title"] = title
    if "description" in changes:
        item["description"] = clean_text(changes["description"], 4000)
    if "acceptance_criteria" in changes:
        item["acceptance_criteria"] = json.dumps(clean_criteria(changes["acceptance_criteria"]))
    if "assignee" in changes:
        item["assignee"] = clean_text(changes["assignee"], 60)
    if "status" in changes:
        status = changes["status"]
        if status not in STATUSES:
            raise AppError(400, f"Status must be one of {', '.join(STATUSES)}.")
        if status != item.get("status"):
            item["status"] = status
            item["status_changed_at"] = stamp
            item["done_at"] = stamp if status == "done" else ""
    item["updated_at"] = stamp
    table().put_item(Item=item)
    return public_ticket(item)


def delete_item(pk):
    get_item(pk)
    table().delete_item(Key={"pk": pk})
    return {"deleted": pk[2:]}


# ---------------------------------------------------------------- AI

STORY_SCHEMA = {
    "type": "object",
    "properties": {
        "stories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "description", "acceptance_criteria"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["stories"],
    "additionalProperties": False,
}

AGENDA_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "heading": {"type": "string"},
                    "items": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["heading", "items"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["title", "sections"],
    "additionalProperties": False,
}

STORY_SYSTEM = (
    "You turn rough work notes into user stories for a small team's task board. "
    "Write one story per distinct piece of work; do not invent work the notes don't mention. "
    "Title: short and action-led, under 80 characters. "
    "Description: two or three plain sentences saying what and why. "
    "Acceptance criteria: two to five checkable statements. "
    "Write in the same language as the notes."
)

AGENDA_SYSTEM = (
    "You write short, practical agendas for a two-person team's progress meeting. "
    "Base every item only on the ticket data given; never invent tickets or progress. "
    "Use these sections in order, leaving out any that would be empty: "
    "'Completed since last meeting', 'Blocked - needs a decision', 'In progress', "
    "'Up next', 'Other topics'. Mention tickets by title. "
    "Each item is one line; for blocked items say what decision is needed if the ticket says so. "
    "Title: 'Team meeting - <meeting date>'."
)


def call_claude(system, user_text, schema):
    import anthropic

    try:
        resp = claude().messages.create(
            model=MODEL_ID,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user_text}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        )
    except anthropic.PermissionDeniedError:
        raise AppError(502, "Bedrock refused access. Check model access for " + MODEL_ID + " in the Bedrock console.")
    except anthropic.NotFoundError:
        raise AppError(502, "Model " + MODEL_ID + " is not available in region " + REGION + ".")
    except anthropic.RateLimitError:
        raise AppError(503, "Bedrock is busy. Try again in a minute.")
    except anthropic.APIStatusError as e:
        raise AppError(502, f"Bedrock error {e.status_code}.")
    except anthropic.APIConnectionError:
        raise AppError(504, "Could not reach Bedrock. Try again.")

    if resp.stop_reason == "refusal":
        raise AppError(422, "The model declined this request. Rephrase the notes and try again.")
    if resp.stop_reason == "max_tokens":
        raise AppError(422, "The answer was too long. Try shorter notes.")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise AppError(502, "The model returned an unreadable answer. Try again.")


def generate_stories(body):
    notes = clean_text(body.get("notes"), 20000)
    if len(notes) < 5:
        raise AppError(400, "Type some notes first.")
    result = call_claude(STORY_SYSTEM, "Notes:\n\n" + notes, STORY_SCHEMA)
    stories = []
    for s in result.get("stories", [])[:20]:
        title = clean_text(s.get("title"), 200)
        if title:
            stories.append({
                "title": title,
                "description": clean_text(s.get("description"), 4000),
                "acceptance_criteria": clean_criteria(s.get("acceptance_criteria")),
            })
    return {"stories": stories}


def parse_day(value, name):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise AppError(400, f"{name} must be a date like 2026-12-01.")


def public_agenda(item):
    return {
        "id": item["pk"][2:],
        "meeting_date": item.get("meeting_date", ""),
        "since": item.get("since", ""),
        "created_at": item.get("created_at", ""),
        "title": item.get("title", ""),
        "sections": json.loads(item.get("sections", "[]")),
    }


def list_agendas():
    agendas = [public_agenda(i) for i in scan_all() if i.get("kind") == "agenda"]
    agendas.sort(key=lambda a: (a["meeting_date"], a["created_at"]), reverse=True)
    return agendas


def create_agenda(body):
    meeting = parse_day(body.get("meeting_date"), "meeting_date")
    if body.get("since"):
        since = parse_day(body.get("since"), "since")
    else:
        earlier = [a for a in list_agendas() if a["meeting_date"] < meeting.isoformat()]
        since = date.fromisoformat(earlier[0]["meeting_date"]) if earlier else meeting - timedelta(days=14)

    tickets = list_tickets()
    if not tickets:
        raise AppError(400, "There are no tickets yet, so there is nothing to put on an agenda.")

    since_iso = since.isoformat()
    lines = []
    for t in tickets:
        if t["status"] == "done" and t["done_at"][:10] < since_iso:
            continue  # finished before the last meeting: already discussed
        lines.append(
            f"- [{STATUS_LABELS[t['status']]}] {t['title']}"
            f" | assignee: {t['assignee'] or 'unassigned'}"
            f" | status since: {t['status_changed_at'][:10]}"
            + (f" | finished: {t['done_at'][:10]}" if t["done_at"] else "")
            + (f"\n  notes: {t['description'][:400]}" if t["description"] else "")
        )
    prompt = (
        f"Meeting date: {meeting.isoformat()}\n"
        f"Last meeting (or start of period): {since_iso}\n\n"
        "Tickets (status, title, details):\n" + "\n".join(lines)
    )
    result = call_claude(AGENDA_SYSTEM, prompt, AGENDA_SCHEMA)
    sections = [
        {"heading": clean_text(s.get("heading"), 120),
         "items": [clean_text(i, 400) for i in s.get("items", []) if isinstance(i, str) and i.strip()][:30]}
        for s in result.get("sections", [])[:10]
    ]
    item = {
        "pk": "A#" + uuid.uuid4().hex[:12],
        "kind": "agenda",
        "meeting_date": meeting.isoformat(),
        "since": since_iso,
        "created_at": now_iso(),
        "title": clean_text(result.get("title"), 200) or f"Team meeting - {meeting.isoformat()}",
        "sections": json.dumps([s for s in sections if s["items"]]),
    }
    table().put_item(Item=item)
    return public_agenda(item)


# ---------------------------------------------------------------- router

def route(method, path, event):
    if method == "GET" and path in ("/", "/index.html"):
        return respond(200, INDEX_HTML, "text/html; charset=utf-8")
    if not path.startswith("/api/"):
        return respond(404, {"error": "Not found."})

    check_password(event)
    parts = path.strip("/").split("/")  # ["api", resource, id?]
    resource = parts[1] if len(parts) > 1 else ""
    ident = parts[2] if len(parts) > 2 else None
    if ident is not None and (len(ident) != 12 or not all(c in "0123456789abcdef" for c in ident)):
        raise AppError(404, "Not found.")

    if resource == "login" and method == "POST":
        return respond(200, {"ok": True})
    if resource == "tickets":
        if method == "GET" and ident is None:
            return respond(200, {"tickets": list_tickets()})
        if method == "POST" and ident is None:
            return respond(201, {"tickets": create_tickets(read_body(event))})
        if method == "PATCH" and ident:
            return respond(200, {"ticket": update_ticket(ident, read_body(event))})
        if method == "DELETE" and ident:
            return respond(200, delete_item("T#" + ident))
    if resource == "generate-stories" and method == "POST":
        return respond(200, generate_stories(read_body(event)))
    if resource == "agenda" and method == "POST":
        return respond(201, {"agenda": create_agenda(read_body(event))})
    if resource == "agendas":
        if method == "GET" and ident is None:
            return respond(200, {"agendas": list_agendas()})
        if method == "DELETE" and ident:
            return respond(200, delete_item("A#" + ident))
    return respond(404, {"error": "Not found."})


def handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    try:
        return route(method, path, event)
    except AppError as e:
        return respond(e.status, {"error": e.message})
    except Exception:  # keep internals out of the response; details go to CloudWatch
        import traceback
        traceback.print_exc()
        return respond(500, {"error": "Something went wrong. Check the Lambda logs."})
