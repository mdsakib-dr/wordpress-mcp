#!/usr/bin/env python3
'''
WordPress MCP server (self-hosted / WordPress.org) for deployment on Prefect Horizon.

Exposes tools to draft, publish, update, and search posts on a self-hosted
WordPress site via the built-in REST API (/wp-json/wp/v2), authenticating with an
Application Password over HTTP Basic Auth.

Horizon entrypoint:  main.py:mcp

Required environment variables (set them as secrets in the Horizon dashboard, or
export them locally):

    WORDPRESS_URL           Base URL, e.g. https://blog.example.com
    WORDPRESS_USERNAME      Your WordPress login name (not the email)
    WORDPRESS_APP_PASSWORD  An Application Password (Users -> Profile in wp-admin)
'''

import os
import json
import base64
import re
from enum import Enum
from typing import Optional, List, Dict, Any, Tuple, Annotated

import httpx
from pydantic import Field
from fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

mcp = FastMCP("wordpress_mcp")

API_PATH = "/wp-json/wp/v2"
REQUEST_TIMEOUT = 30.0


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class ResponseFormat(str, Enum):
    '''Output format for tool responses.'''
    MARKDOWN = "markdown"
    JSON = "json"


class PostStatus(str, Enum):
    '''Publication status of a WordPress post.'''
    DRAFT = "draft"
    PUBLISH = "publish"
    PENDING = "pending"     # awaiting review
    PRIVATE = "private"
    FUTURE = "future"       # scheduled


# ---------------------------------------------------------------------------
# Configuration & auth (read at call time so Horizon-injected secrets are picked up)
# ---------------------------------------------------------------------------

class ConfigError(Exception):
    '''Raised when required WordPress credentials are missing.'''


def _get_config() -> Tuple[str, str, str]:
    '''Read and validate WordPress credentials from the environment.

    Returns:
        (url, username, app_password) with the URL normalized (no trailing slash)
        and the app password de-spaced.

    Raises:
        ConfigError: if any required variable is missing.
    '''
    url = os.environ.get("WORDPRESS_URL", "").strip().rstrip("/")
    username = os.environ.get("WORDPRESS_USERNAME", "").strip()
    # Application passwords display with spaces (e.g. "abcd efgh"); strip them.
    password = os.environ.get("WORDPRESS_APP_PASSWORD", "").replace(" ", "")

    missing = [
        name for name, val in (
            ("WORDPRESS_URL", url),
            ("WORDPRESS_USERNAME", username),
            ("WORDPRESS_APP_PASSWORD", password),
        ) if not val
    ]
    if missing:
        raise ConfigError(
            "WordPress credentials are not configured. Missing environment "
            f"variable(s): {', '.join(missing)}. In Horizon, set these under the "
            "server's environment variables / secrets: WORDPRESS_URL (e.g. "
            "https://yoursite.com), WORDPRESS_USERNAME (your WP login), and "
            "WORDPRESS_APP_PASSWORD (create one under Users -> Profile -> "
            "Application Passwords in wp-admin)."
        )
    return url, username, password


def _auth_header(username: str, password: str) -> str:
    '''Build an HTTP Basic Auth header value.'''
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


async def _wp_request(
    endpoint: str,
    method: str = "GET",
    *,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
) -> httpx.Response:
    '''Make an authenticated request to the WordPress REST API.

    Raises ConfigError (missing creds), httpx.HTTPStatusError (non-2xx), or
    httpx.RequestError (network/timeout).
    '''
    url_base, username, password = _get_config()
    url = f"{url_base}{API_PATH}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": _auth_header(username, password),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    async with httpx.AsyncClient() as client:
        response = await client.request(
            method, url,
            params=params, json=json_body, headers=headers,
            timeout=REQUEST_TIMEOUT, follow_redirects=True,
        )
        response.raise_for_status()
        return response


def _handle_error(e: Exception) -> str:
    '''Consistent, actionable error formatting across all tools.'''
    if isinstance(e, ConfigError):
        return f"Error: {e}"
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        detail = ""
        try:
            body = e.response.json()
            if isinstance(body, dict) and body.get("message"):
                detail = f" WordPress says: {body['message']}"
        except Exception:
            pass
        if code == 400:
            return f"Error: Bad request (400). Check your parameters.{detail}"
        if code == 401:
            return (
                "Error: Authentication failed (401). Check WORDPRESS_USERNAME and "
                "WORDPRESS_APP_PASSWORD — the password must be an Application "
                f"Password, not your normal login password.{detail}"
            )
        if code == 403:
            return (
                "Error: Permission denied (403). This user role may not be allowed "
                f"to create/edit posts, or a security plugin blocks it.{detail}"
            )
        if code == 404:
            return (
                "Error: Not found (404). The post ID may not exist, or the REST API "
                "is disabled/blocked. Confirm WORDPRESS_URL is correct and that "
                f"/wp-json/ is reachable in a browser.{detail}"
            )
        if code == 429:
            return f"Error: Rate limited (429). Wait before retrying.{detail}"
        return f"Error: WordPress API request failed with status {code}.{detail}"
    if isinstance(e, httpx.TimeoutException):
        return "Error: Request timed out. The site may be slow or unreachable."
    if isinstance(e, httpx.RequestError):
        return (
            "Error: Could not reach the WordPress site. Check WORDPRESS_URL and "
            f"that the site is online. ({type(e).__name__})"
        )
    return f"Error: Unexpected error: {type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _summarize_post(post: Dict[str, Any]) -> Dict[str, Any]:
    '''Reduce a full WordPress post object to the fields agents care about.'''
    title = post.get("title", {})
    if isinstance(title, dict):
        title = title.get("rendered") or title.get("raw") or ""
    excerpt = post.get("excerpt", {})
    if isinstance(excerpt, dict):
        excerpt = excerpt.get("rendered") or excerpt.get("raw") or ""
    return {
        "id": post.get("id"),
        "title": _strip_html(title),
        "status": post.get("status"),
        "link": post.get("link"),
        "date": post.get("date"),
        "modified": post.get("modified"),
        "slug": post.get("slug"),
        "excerpt": _strip_html(excerpt),
    }


def _format_post_result(post: Dict[str, Any], header: str, fmt: ResponseFormat) -> str:
    summary = _summarize_post(post)
    if fmt == ResponseFormat.JSON:
        return json.dumps(summary, indent=2)
    lines = [
        f"# {header}", "",
        f"**Title:** {summary['title'] or '(no title)'}",
        f"**ID:** {summary['id']}",
        f"**Status:** {summary['status']}",
        f"**Link:** {summary['link']}",
    ]
    if summary.get("date"):
        lines.append(f"**Date:** {summary['date']}")
    return "\n".join(lines)


async def _create_post(
    *, title: str, content: str, status: PostStatus, header: str,
    excerpt: Optional[str], slug: Optional[str],
    categories: Optional[List[int]], tags: Optional[List[int]],
    response_format: ResponseFormat,
) -> str:
    '''Shared implementation for creating a post with a given status.'''
    body: Dict[str, Any] = {"title": title, "content": content, "status": status.value}
    if excerpt is not None:
        body["excerpt"] = excerpt
    if slug:
        body["slug"] = slug
    if categories:
        body["categories"] = categories
    if tags:
        body["tags"] = tags
    try:
        resp = await _wp_request("posts", method="POST", json_body=body)
        return _format_post_result(resp.json(), header, response_format)
    except Exception as e:  # noqa: BLE001 - normalized by handler
        return _handle_error(e)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool(
    name="wordpress_create_draft",
    annotations={
        "title": "Create WordPress Draft",
        "readOnlyHint": False, "destructiveHint": False,
        "idempotentHint": False, "openWorldHint": True,
    },
)
async def wordpress_create_draft(
    title: Annotated[str, Field(description="Post title, e.g. 'Our Q3 Product Update'.", min_length=1, max_length=300)],
    content: Annotated[str, Field(description="Post body. HTML supported, e.g. '<p>Hello</p>'. Plain text works too.", min_length=1)],
    excerpt: Annotated[Optional[str], Field(description="Optional short summary shown in listings.", max_length=1000)] = None,
    slug: Annotated[Optional[str], Field(description="Optional URL slug, e.g. 'q3-product-update'. Auto-generated from title if omitted.", max_length=200)] = None,
    categories: Annotated[Optional[List[int]], Field(description="Optional category IDs (numeric, not names).")] = None,
    tags: Annotated[Optional[List[int]], Field(description="Optional tag IDs (numeric, not names).")] = None,
    response_format: Annotated[ResponseFormat, Field(description="Output format: 'markdown' or 'json'.")] = ResponseFormat.MARKDOWN,
) -> str:
    '''Create a new WordPress post saved as a DRAFT (not publicly visible).

    Use this to stage content for review before it goes live. Publish it later
    with wordpress_publish_post or wordpress_update_post (status='publish').

    Returns:
        Markdown or JSON describing the created draft:
        {"id": int, "title": str, "status": "draft", "link": str, "date": str,
         "modified": str, "slug": str, "excerpt": str}
        On failure: "Error: <actionable message>".
    '''
    return await _create_post(
        title=title, content=content, status=PostStatus.DRAFT, header="Draft created",
        excerpt=excerpt, slug=slug, categories=categories, tags=tags,
        response_format=response_format,
    )


@mcp.tool(
    name="wordpress_publish_post",
    annotations={
        "title": "Publish WordPress Post",
        "readOnlyHint": False, "destructiveHint": False,
        "idempotentHint": False, "openWorldHint": True,
    },
)
async def wordpress_publish_post(
    title: Annotated[str, Field(description="Post title.", min_length=1, max_length=300)],
    content: Annotated[str, Field(description="Post body. HTML supported. Plain text works too.", min_length=1)],
    excerpt: Annotated[Optional[str], Field(description="Optional short summary shown in listings.", max_length=1000)] = None,
    slug: Annotated[Optional[str], Field(description="Optional URL slug. Auto-generated from title if omitted.", max_length=200)] = None,
    categories: Annotated[Optional[List[int]], Field(description="Optional category IDs (numeric, not names).")] = None,
    tags: Annotated[Optional[List[int]], Field(description="Optional tag IDs (numeric, not names).")] = None,
    response_format: Annotated[ResponseFormat, Field(description="Output format: 'markdown' or 'json'.")] = ResponseFormat.MARKDOWN,
) -> str:
    '''Create a new WordPress post and PUBLISH it immediately (live on the site).

    Use when the content is ready to go public right away. To stage for review
    instead, use wordpress_create_draft.

    Returns:
        Markdown or JSON describing the published post (same schema as
        wordpress_create_draft, with "status": "publish"), or
        "Error: <actionable message>" on failure.
    '''
    return await _create_post(
        title=title, content=content, status=PostStatus.PUBLISH, header="Post published",
        excerpt=excerpt, slug=slug, categories=categories, tags=tags,
        response_format=response_format,
    )


@mcp.tool(
    name="wordpress_update_post",
    annotations={
        "title": "Update WordPress Post",
        "readOnlyHint": False, "destructiveHint": False,
        "idempotentHint": True, "openWorldHint": True,
    },
)
async def wordpress_update_post(
    post_id: Annotated[int, Field(description="ID of the post to update (from wordpress_list_posts).", ge=1)],
    title: Annotated[Optional[str], Field(description="New title. Omit to leave unchanged.", max_length=300)] = None,
    content: Annotated[Optional[str], Field(description="New body (HTML supported). Omit to leave unchanged.")] = None,
    excerpt: Annotated[Optional[str], Field(description="New excerpt. Omit to leave unchanged.", max_length=1000)] = None,
    slug: Annotated[Optional[str], Field(description="New URL slug. Omit to leave unchanged.", max_length=200)] = None,
    status: Annotated[Optional[PostStatus], Field(description="New status: 'draft', 'publish', 'pending', 'private', 'future'. Use 'publish' to make a draft live. Omit to leave unchanged.")] = None,
    categories: Annotated[Optional[List[int]], Field(description="Replace category assignments with these IDs. Omit to leave unchanged.")] = None,
    tags: Annotated[Optional[List[int]], Field(description="Replace tag assignments with these IDs. Omit to leave unchanged.")] = None,
    response_format: Annotated[ResponseFormat, Field(description="Output format: 'markdown' or 'json'.")] = ResponseFormat.MARKDOWN,
) -> str:
    '''Update an existing WordPress post by ID. Only the fields you provide change.

    Common uses: edit a post's title/body, or change its status (flip a draft to
    'publish', or unpublish with 'draft'/'private'). Find post_id with
    wordpress_list_posts first.

    Returns:
        Markdown or JSON describing the updated post (same schema as
        wordpress_create_draft), or "Error: <actionable message>" on failure.
    '''
    body: Dict[str, Any] = {}
    if title is not None:
        body["title"] = title
    if content is not None:
        body["content"] = content
    if excerpt is not None:
        body["excerpt"] = excerpt
    if slug is not None:
        body["slug"] = slug
    if status is not None:
        body["status"] = status.value
    if categories is not None:
        body["categories"] = categories
    if tags is not None:
        body["tags"] = tags

    if not body:
        return (
            "Error: No fields to update. Provide at least one of: title, content, "
            "excerpt, slug, status, categories, tags."
        )
    try:
        resp = await _wp_request(f"posts/{post_id}", method="POST", json_body=body)
        return _format_post_result(resp.json(), f"Post {post_id} updated", response_format)
    except Exception as e:  # noqa: BLE001
        return _handle_error(e)


@mcp.tool(
    name="wordpress_list_posts",
    annotations={
        "title": "List / Search WordPress Posts",
        "readOnlyHint": True, "destructiveHint": False,
        "idempotentHint": True, "openWorldHint": True,
    },
)
async def wordpress_list_posts(
    search: Annotated[Optional[str], Field(description="Optional keyword to match against title/content, e.g. 'product launch'.", max_length=200)] = None,
    status: Annotated[Optional[PostStatus], Field(description="Filter by status: 'draft', 'publish', 'pending', 'private', 'future'. Omit for default visibility.")] = None,
    per_page: Annotated[int, Field(description="Results per page (1-100).", ge=1, le=100)] = 10,
    page: Annotated[int, Field(description="Page number for pagination.", ge=1)] = 1,
    response_format: Annotated[ResponseFormat, Field(description="Output format: 'markdown' or 'json'.")] = ResponseFormat.MARKDOWN,
) -> str:
    '''List or search WordPress posts, returning IDs, titles, statuses, and links.

    Use to find a post's ID before updating it, review recent drafts, or search
    existing content by keyword. Read-only; never modifies anything.

    Returns (JSON schema):
        {"count": int, "page": int, "per_page": int, "total": int,
         "total_pages": int, "has_more": bool,
         "posts": [{"id": int, "title": str, "status": str, "link": str,
                    "date": str, "modified": str, "slug": str, "excerpt": str}]}
        On failure: "Error: <actionable message>".
    '''
    query: Dict[str, Any] = {"per_page": per_page, "page": page, "orderby": "date", "order": "desc"}
    if search:
        query["search"] = search
    if status:
        query["status"] = status.value
    try:
        resp = await _wp_request("posts", method="GET", params=query)
        posts = resp.json()
        total = int(resp.headers.get("X-WP-Total", -1))
        total_pages = int(resp.headers.get("X-WP-TotalPages", -1))
    except Exception as e:  # noqa: BLE001
        return _handle_error(e)

    summaries = [_summarize_post(p) for p in posts]
    has_more = total_pages > 0 and page < total_pages

    if response_format == ResponseFormat.JSON:
        return json.dumps({
            "count": len(summaries), "page": page, "per_page": per_page,
            "total": total, "total_pages": total_pages, "has_more": has_more,
            "posts": summaries,
        }, indent=2)

    if not summaries:
        note = f" matching '{search}'" if search else ""
        return f"No posts found{note}."

    header = "# WordPress Posts"
    if search:
        header += f" — search: '{search}'"
    lines = [header, ""]
    if total >= 0:
        lines.append(
            f"Showing {len(summaries)} of {total} total (page {page}"
            + (f" of {total_pages}" if total_pages >= 0 else "") + ")"
        )
        lines.append("")
    for p in summaries:
        lines.append(f"## {p['title'] or '(no title)'}  ")
        lines.append(f"- **ID:** {p['id']}")
        lines.append(f"- **Status:** {p['status']}")
        lines.append(f"- **Date:** {p['date']}")
        lines.append(f"- **Link:** {p['link']}")
        if p["excerpt"]:
            lines.append(f"- **Excerpt:** {p['excerpt'][:200]}")
        lines.append("")
    if has_more:
        lines.append(f"_More results available — request page {page + 1}._")
    return "\n".join(lines)


if __name__ == "__main__":
    # Local run. Horizon imports the `mcp` object directly (entrypoint main.py:mcp)
    # and serves HTTP for you, so this block is only used when running locally.
    mcp.run()
