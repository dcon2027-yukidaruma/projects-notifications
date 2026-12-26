"""Project panel links from API identities, never decoded GraphQL node IDs."""

import re
from urllib.parse import urlsplit, urlencode

SLUG = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"


def integer_id(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        return None
    return value if int(value) <= 2**63 - 1 else None


def project_identity(url):
    if not isinstance(url, str):
        return None
    try:
        p = urlsplit(url)
    except (ValueError, TypeError):
        return None
    m = re.fullmatch(r"/orgs/(" + SLUG + r")/projects/([1-9][0-9]{0,9})", p.path)
    if p.scheme != "https" or p.netloc != "github.com" or p.query or p.fragment or not m:
        return None
    return m[1], int(m[2])


def issue_identity(url):
    if not isinstance(url, str):
        return None
    try:
        p = urlsplit(url)
    except (ValueError, TypeError):
        return None
    m = re.fullmatch(r"/(" + SLUG + r")/(" + SLUG + r")/(issues|pull)/([1-9][0-9]{0,9})", p.path)
    if (
        p.scheme != "https"
        or p.netloc != "github.com"
        or p.query
        or p.fragment
        or not m
        or len(url) > 500
    ):
        return None
    return m[1], m[2], int(m[4]), m[3]


def display_metadata(project, item, content):
    # Only supplied API fields are used. Old fixtures/snapshots lack these fields.
    if "fullDatabaseId" not in item:
        return None
    identity = project_identity(project.get("url"))
    if identity is None:
        return None
    owner, number = identity
    if project.get("number", number) != number:
        return None
    return {
        "project_url": project["url"],
        "project_owner": owner,
        "project_number": number,
        "item_database_id": integer_id(item.get("fullDatabaseId")),
        "repository": (content.get("repository") or {}).get("nameWithOwner"),
        "issue_number": content.get("number"),
    }


def links(item, project_url, *, removed=False):
    reference = issue_identity(item.get("url"))
    result = {
        "project": project_url,
        "primary": project_url,
        "label": None,
        "issue": None,
        "panel": False,
    }
    if reference is None:
        return result
    owner, repo, number, kind = reference
    project = project_identity(project_url)
    if project is None or owner != project[0] or item.get("kind") not in ("Issue", "PullRequest"):
        return result
    result.update(primary=item["url"], issue=item["url"], label=repo + "#" + str(number))
    meta = item.get("_display") or {}
    if (
        removed
        or item.get("kind") != "Issue"
        or kind != "issues"
        or not isinstance(meta, dict)
        or project is None
        or meta.get("project_url") != project_url
        or (meta.get("project_owner"), meta.get("project_number")) != project
        or meta.get("repository") != owner + "/" + repo
        or type(meta.get("issue_number")) is not int
        or meta["issue_number"] != number
        or owner != project[0]
    ):
        return result
    ident = integer_id(meta.get("item_database_id"))
    if ident is None:
        return result
    query = urlencode(
        {"pane": "issue", "itemId": ident, "issue": owner + "|" + repo + "|" + str(number)}
    )
    panel = project_url + "?" + query
    result.update(project=panel, primary=panel, panel=True)
    return result
