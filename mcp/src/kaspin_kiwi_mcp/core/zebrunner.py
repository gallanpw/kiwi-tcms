"""Shared read-only MCP connection to Zebrunner's Streamable HTTP endpoint."""
import json
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import ImageContent

PAGE_SIZE = 100


class ZebrunnerError(RuntimeError):
    pass


class _Session:
    """One MCP session to Zebrunner, with paging helper."""

    def __init__(self, session):
        self.s = session

    async def _content(self, tool, **args):
        result = await self.s.call_tool(tool, args)
        if result.isError:
            text = getattr(result.content[0], "text", "") if result.content else ""
            raise ZebrunnerError(f"Zebrunner {tool}: {text[:300]}")
        return result.content

    async def call(self, tool, **args):
        content = await self._content(tool, **args)
        text = getattr(content[0], "text", "") if content else ""
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ZebrunnerError(f"Zebrunner {tool} returned non-JSON: {text[:200]}") from exc

    async def image(self, uuid):
        content = await self._content("get_image_file_content", fileUuid=uuid)
        if len(content) != 1 or not isinstance(content[0], ImageContent):
            raise ZebrunnerError("Zebrunner get_image_file_content did not return one image")
        return content[0]

    async def pages(self, tool, *, require_complete=False, **args):
        token = None
        seen = set()
        while True:
            extra = {"pageToken": token} if token else {}
            data = await self.call(tool, maxPageSize=PAGE_SIZE, **args, **extra)
            if require_complete and (not isinstance(data, dict) or not isinstance(data.get("items"), list)
                                     or any(not isinstance(item, dict) for item in data["items"])):
                raise ZebrunnerError(f"Zebrunner {tool} returned an invalid page")
            for item in data.get("items", []):
                yield item
            token = (data.get("_meta") or {}).get("nextPageToken")
            if require_complete and token is not None:
                if not isinstance(token, str) or token in seen:
                    raise ZebrunnerError(f"Zebrunner {tool} returned an invalid or repeated page token")
                seen.add(token)
            if not token:
                return


async def read_with_retry(connect, read, *args):
    for attempt in range(2):
        try:
            # Exit the cancelled task group before opening another MCP session.
            async with connect() as session:
                return await read(session, *args)
        except Exception:
            if attempt:
                raise


def _explain(exc, *, auth_hint=True):
    """Unwrap exception groups from the MCP client into one readable line."""
    while getattr(exc, "exceptions", None):
        exc = exc.exceptions[0]
    text = str(exc) or exc.__class__.__name__
    hint = " (check X-Zebrunner-Username / X-Zebrunner-Api-Token: an API token, not the password)"
    if auth_hint and ("401" in text or "403" in text) and hint not in text:
        text += hint
    return text


@asynccontextmanager
async def open_session(base_url, username, token):
    endpoint = base_url.rstrip("/") + "/api/mcp"
    headers = {"X-Zebrunner-Username": username, "X-Zebrunner-Api-Token": token}
    async with streamablehttp_client(endpoint, headers=headers) as (read, write, _), ClientSession(read, write) as s:
        await s.initialize()
        yield _Session(s)
