"""Example Homebase mapper: Linear issues from an MCP `list_issues`-style tool.

Copy to <data dir>/mappers/linear_issues.py and set `mapper = "linear_issues"` on a
[[connectors.mcp]] entry. `map(record)` gets one result record (a dict) and returns
item fields, or None to skip it. Field names: external_id (required), title (required),
body, url, author, received_at (ISO string or epoch), thread_id, kind.
"""


def map(record: dict) -> dict | None:
    state = (record.get("state") or {}).get("type")
    if state in ("completed", "canceled"):
        return None  # only open work belongs on Homebase
    team = (record.get("team") or {}).get("key", "")
    return {
        "external_id": record["identifier"],                      # e.g. "ENG-142"
        "title": f"{record['identifier']} {record.get('title', '')}".strip(),
        "body": record.get("description") or "",
        "url": record.get("url"),
        "author": (record.get("creator") or {}).get("name"),
        "received_at": record.get("updatedAt"),
        "thread_id": f"linear:{team}:{record['identifier']}",
        "kind": "ticket",
    }
