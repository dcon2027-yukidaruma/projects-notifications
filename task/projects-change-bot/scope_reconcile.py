"""Reconcile the Project index with the approved repository's reverse memberships.

The repository literal is bound by the existing private deployment mapping.
Both the issue listing and every nested membership connection are exhausted.
Partial, changing or contradictory evidence invalidates the entire collection.
"""

import re

REPOSITORY = "example-repo"
CONNECTION = """totalCount pageInfo{hasNextPage endCursor}
 nodes{id isArchived project{id url}}"""
MEMBERSHIPS = (
    """query($owner:String!,$repo:String!,$cursor:String){
 repository(owner:$owner,name:$repo){nameWithOwner
 issues(first:100,after:$cursor,states:[OPEN,CLOSED]){totalCount pageInfo{hasNextPage endCursor}
 nodes{id url projectItems(first:100,includeArchived:true){"""
    + CONNECTION
    + "}}}}}"
)
MORE_MEMBERSHIPS = (
    """query($issue:ID!,$cursor:String){node(id:$issue){... on Issue{
 id url projectItems(first:100,after:$cursor,includeArchived:true){"""
    + CONNECTION
    + "}}}}"
)


def checked(request, query, variables):
    response = request({"query": query, "variables": variables})
    if (
        not isinstance(response, dict)
        or response.get("errors")
        or not isinstance(response.get("data"), dict)
    ):
        raise ValueError("Incomplete reverse Project membership")
    return response["data"]


def pages(first, following):
    """Validate a complete connection; reject repeated IDs/cursors and count drift."""
    connection = first
    expected = connection["totalCount"]
    if type(expected) is not int or expected < 0:
        raise ValueError("Invalid reverse connection count")
    seen, cursors = set(), set()
    while True:
        if connection["totalCount"] != expected:
            raise ValueError("Unstable reverse connection")
        for node in connection["nodes"]:
            ident = node.get("id") if isinstance(node, dict) else None
            if not isinstance(ident, str) or not ident or ident in seen:
                raise ValueError("Invalid or duplicate reverse identity")
            seen.add(ident)
            yield node
        page = connection["pageInfo"]
        if page["hasNextPage"] is False:
            break
        cursor = page.get("endCursor")
        if (
            page["hasNextPage"] is not True
            or not isinstance(cursor, str)
            or not cursor
            or cursor in cursors
        ):
            raise ValueError("Invalid reverse membership cursor")
        cursors.add(cursor)
        connection = following(cursor)
    if len(seen) != expected:
        raise ValueError("Incomplete reverse connection")


def item_selection(query):
    start = query.index("nodes{id") + len("nodes")
    depth = 0
    for index in range(start, len(query)):
        depth += (query[index] == "{") - (query[index] == "}")
        if depth == 0:
            return query[start : index + 1]
    raise ValueError("Invalid Project item selection")


def get_reverse_items(request, query, project_id, project_url, listed_ids):
    match = re.fullmatch(
        r"https://github\.com/orgs/([A-Za-z0-9_.-]+)/projects/[1-9][0-9]*", project_url
    )
    if not match:
        raise ValueError("Invalid approved Project URL")
    owner = match[1]
    issue_url = re.compile(
        r"https://github\.com/" + re.escape(owner + "/" + REPOSITORY) + r"/issues/[1-9][0-9]*\Z"
    )

    def repository_page(cursor):
        repo = checked(
            request, MEMBERSHIPS, {"owner": owner, "repo": REPOSITORY, "cursor": cursor}
        )["repository"]
        if (
            not isinstance(repo, dict)
            or repo.get("nameWithOwner", "").casefold() != (owner + "/" + REPOSITORY).casefold()
        ):
            raise ValueError("Wrong approved repository")
        return repo["issues"]

    missing, all_members = {}, set()
    for issue in pages(repository_page(None), repository_page):
        if not issue_url.fullmatch(issue.get("url", "")):
            raise ValueError("Wrong reverse Issue URL")

        def membership_page(cursor):
            node = checked(request, MORE_MEMBERSHIPS, {"issue": issue["id"], "cursor": cursor})[
                "node"
            ]
            if not node or (node.get("id"), node.get("url")) != (issue["id"], issue["url"]):
                raise ValueError("Wrong paginated Issue identity")
            return node["projectItems"]

        for item in pages(issue["projectItems"], membership_page):
            project = item["project"]
            if project["id"] != project_id:
                if project.get("url") == project_url:
                    raise ValueError("Contradictory reverse Project identity")
                continue
            if project != {"id": project_id, "url": project_url}:
                raise ValueError("Wrong reverse Project URL")
            if item["id"] in all_members or type(item["isArchived"]) is not bool:
                raise ValueError("Duplicate or invalid reverse Project item")
            all_members.add(item["id"])
            if item["id"] not in listed_ids:
                missing[item["id"]] = (issue["id"], issue["url"], item["isArchived"])

    selection = item_selection(query)
    direct_query = (
        "query($ids:[ID!]!){nodes(ids:$ids){... on ProjectV2Item "
        + selection[:-1]
        + " project{id url}}}}"
    )
    found = []
    ordered = list(missing)
    for start in range(0, len(ordered), 20):
        ids = ordered[start : start + 20]
        nodes = checked(request, direct_query, {"ids": ids})["nodes"]
        if not isinstance(nodes, list) or len(nodes) != len(ids):
            raise ValueError("Incomplete direct item lookup")
        verified = set()
        for node in nodes:
            if not isinstance(node, dict) or node.get("id") not in ids or node["id"] in verified:
                raise ValueError("Invalid direct item identity")
            if node.get("project") != {"id": project_id, "url": project_url}:
                raise ValueError("Wrong direct Project")
            expected = missing[node["id"]]
            content = node.get("content") or {}
            actual = (content.get("id"), content.get("url"), node.get("isArchived"))
            if content.get("__typename") != "Issue" or actual != expected:
                raise ValueError("Direct item disagrees with reverse membership")
            verified.add(node["id"])
            found.append(node)
    return found
