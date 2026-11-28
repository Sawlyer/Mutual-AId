"""Central MCP client: stdio, SSE and Streamable HTTP, with a private call journal."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from agents import FunctionTool
from pydantic import BaseModel, Field

from app.config import Settings
from app.connectors.base import Connector, ConnectorPermission, ToolAccess, ToolDescriptor, UnavailableAuthProvider
from app.connectors.mcp_models import MAX_MCP_TOOL_OUTPUT_BYTES, MAX_MCP_TOOL_SCHEMA_BYTES, MAX_MCP_TOOLS_PER_SERVER
from app.connectors.mcp_runtime import (
    McpAuthorizationError,
    MCP_CONNECTOR_PREFIX,
    _read_only,
    _redact,
    safe_mcp_http_client,
)
from app.connectors.oauth import TokenVault
from app.db import Database
from app.connectors.mcp_models import validate_public_endpoint

logger = logging.getLogger("mutual_aid.mcp")

TransportName = Literal["stdio", "sse", "streamable-http"]
ServerSource = Literal["database", "file"]
_SERVER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UNSAFE_COMMAND = re.compile(r"[\x00\n\r;|&`$<>]")
_SECRET_KEYS = {
    "authorization", "auth_token", "token", "access_token", "api_key", "password", "secret", "cookie",
}
Opener = Callable[["ServerEndpoint"], AbstractAsyncContextManager["McpClientSession"]]
StateCallback = Callable[[str | None, str], Awaitable[None]]


class McpActiveTool(BaseModel):
    name: str
    description: str = ""


class McpActiveResource(BaseModel):
    name: str
    description: str = ""
    uri: str


class McpActiveServer(BaseModel):
    id: str
    name: str
    transport: TransportName
    status: Literal["not_checked", "ready", "error"]
    enabled: bool
    tools: list[McpActiveTool] = Field(default_factory=list)
    resources: list[McpActiveResource] = Field(default_factory=list)


@dataclass(frozen=True)
class CachedTool:
    name: str
    description: str
    input_schema: dict[str, object]
    read_only: bool


@dataclass(frozen=True)
class CachedResource:
    name: str
    description: str
    uri: str


@dataclass
class ServerEndpoint:
    id: str
    user_id: str | None
    name: str
    transport: TransportName
    source: ServerSource
    enabled: bool
    url: str | None = None
    command: str | None = field(default=None, repr=False)
    args: tuple[str, ...] = ()
    env: dict[str, str] | None = field(default=None, repr=False)
    headers: dict[str, str] | None = field(default=None, repr=False)


@dataclass
class ServerSnapshot:
    id: str
    user_id: str | None
    name: str
    transport: TransportName
    source: ServerSource
    status: Literal["not_checked", "ready", "error"]
    enabled: bool
    tools: list[CachedTool]
    resources: list[CachedResource]
    error: str | None = None


@dataclass(frozen=True)
class McpToolResult:
    ok: bool
    content: object
    error: str | None = None


class McpClientSession:
    async def list_tools(self) -> object:
        raise NotImplementedError

    async def list_resources(self) -> object:
        raise NotImplementedError

    async def call_tool(self, name: str, arguments: dict[str, object]) -> object:
        raise NotImplementedError


class _SdkSession(McpClientSession):
    def __init__(self, session: object) -> None:
        self._session = session

    async def list_tools(self) -> object:
        return await self._session.list_tools()

    async def list_resources(self) -> object:
        return await self._session.list_resources()

    async def call_tool(self, name: str, arguments: dict[str, object]) -> object:
        return await self._session.call_tool(name, arguments)


def transport_for_url(url: str) -> Literal["sse", "streamable-http"]:
    path = urlsplit(url).path.lower().rstrip("/")
    if path.endswith("/sse"):
        return "sse"
    return "streamable-http"


def function_name(server_id: str, tool_name: str) -> str:
    server = re.sub(r"[^A-Za-z0-9_]", "", server_id)[:12] or "server"
    tool = re.sub(r"[^A-Za-z0-9_]", "", tool_name)[:40] or "tool"
    return f"mcp_{server}_{tool}"[:64]


def object_schema(schema: dict[str, object] | None) -> dict[str, object]:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        properties = schema.get("properties") if isinstance(schema, dict) and isinstance(schema.get("properties"), dict) else {}
        return {"type": "object", "properties": properties, "additionalProperties": True}
    copied = dict(schema)
    if not isinstance(copied.get("properties"), dict):
        copied["properties"] = {}
    return copied


def openai_tool_schema(
    server_id: str, tool_name: str, description: str, input_schema: dict[str, object] | None,
) -> dict[str, object]:
    return {
        "name": function_name(server_id, tool_name),
        "description": (description or tool_name)[:2000],
        "parameters": object_schema(input_schema),
    }


def redact_value(value: object) -> object:
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                redacted[str(key)] = "[redacted]"
            else:
                redacted[str(key)] = redact_value(item)
        return redacted
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return _redact(value)
    return value


def _bounded_text(value: object) -> str:
    try:
        encoded = json.dumps(redact_value(value), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        encoded = json.dumps(str(value)[:500], ensure_ascii=False)
    raw = encoded.encode("utf-8")
    if len(raw) <= MAX_MCP_TOOL_OUTPUT_BYTES:
        return encoded
    return raw[:MAX_MCP_TOOL_OUTPUT_BYTES].decode("utf-8", errors="ignore")


def _items(result: object, attribute: str) -> list[object]:
    if isinstance(result, list):
        return result
    value = getattr(result, attribute, None)
    return value if isinstance(value, list) else []


def _parse_tools(result: object) -> list[CachedTool]:
    tools: list[CachedTool] = []
    for item in _items(result, "tools"):
        name = getattr(item, "name", None)
        if not isinstance(name, str) or not name:
            continue
        schema = getattr(item, "inputSchema", None)
        if not isinstance(schema, dict):
            schema = getattr(item, "input_schema", {}) if isinstance(getattr(item, "input_schema", None), dict) else {}
        encoded = json.dumps(schema, ensure_ascii=False).encode("utf-8")
        if len(encoded) > MAX_MCP_TOOL_SCHEMA_BYTES:
            continue
        description = getattr(item, "description", "") or ""
        tools.append(CachedTool(
            name=name[:128],
            description=str(description)[:2000],
            input_schema=schema,
            read_only=_read_only(item),
        ))
        if len(tools) >= MAX_MCP_TOOLS_PER_SERVER:
            break
    return tools


def _parse_resources(result: object) -> list[CachedResource]:
    resources: list[CachedResource] = []
    for item in _items(result, "resources"):
        uri = getattr(item, "uri", None)
        if uri is None:
            continue
        name = getattr(item, "name", None) or str(uri)
        description = getattr(item, "description", "") or ""
        resources.append(CachedResource(name=str(name)[:128], description=str(description)[:300], uri=str(uri)[:300]))
        if len(resources) >= MAX_MCP_TOOLS_PER_SERVER:
            break
    return resources


def _call_succeeded(result: object) -> tuple[bool, object]:
    if isinstance(result, dict):
        failed = bool(result.get("isError") or result.get("is_error"))
        return not failed, result.get("content", result)
    failed = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
    return not failed, getattr(result, "content", result)


def _public_uri(uri: str) -> str:
    parsed = urlsplit(uri)
    if parsed.scheme in {"http", "https"}:
        return parsed._replace(query="", fragment="").geturl()[:300]
    return uri[:300]


@asynccontextmanager
async def open_sdk_session(
    endpoint: ServerEndpoint, *, allow_loopback: bool, timeout: float,
) -> AsyncIterator[McpClientSession]:
    from contextlib import AsyncExitStack

    from mcp import ClientSession

    async with AsyncExitStack() as stack:
        if endpoint.transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            parameters = StdioServerParameters(
                command=endpoint.command or "",
                args=list(endpoint.args),
                env=endpoint.env,
            )
            streams = await stack.enter_async_context(stdio_client(parameters))
        elif endpoint.transport == "sse":
            from mcp.client.sse import sse_client

            streams = await stack.enter_async_context(sse_client(
                endpoint.url or "",
                headers=endpoint.headers,
                timeout=timeout,
                sse_read_timeout=timeout,
                httpx_client_factory=safe_mcp_http_client(allow_loopback=allow_loopback),
            ))
        else:
            from mcp.client.streamable_http import streamable_http_client

            client = safe_mcp_http_client(allow_loopback=allow_loopback)(
                headers=endpoint.headers, timeout=timeout,
            )
            await stack.enter_async_context(client)
            streams = await stack.enter_async_context(
                streamable_http_client(endpoint.url or "", http_client=client),
            )
        session = await stack.enter_async_context(ClientSession(streams[0], streams[1], read_timeout_seconds=timeout))
        await session.initialize()
        yield _SdkSession(session)


class MCPManager:
    """Loads MCP servers, lists their tools and resources, and routes tool calls."""

    def __init__(self, database: Database, settings: Settings, opener: Opener | None = None) -> None:
        self.database = database
        self.settings = settings
        self._opener = opener or self._open_sdk
        self._file_endpoints: list[ServerEndpoint] = []
        self._snapshots: dict[tuple[str, str], ServerSnapshot] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._closed = False
        self.on_state_change: StateCallback | None = None

    @property
    def _timeout(self) -> float:
        return float(self.settings.mcp_operation_timeout_seconds)

    @asynccontextmanager
    async def _open_sdk(self, endpoint: ServerEndpoint) -> AsyncIterator[McpClientSession]:
        async with open_sdk_session(
            endpoint, allow_loopback=self.settings.mcp_allow_loopback, timeout=self._timeout,
        ) as session:
            yield session

    async def start(self) -> None:
        self._closed = False
        self._load_file()
        await self._discover_enabled()
        for user_id in self.database.list_mcp_owner_ids():
            self.adopt_user(user_id)

    async def shutdown(self) -> None:
        self._closed = True
        self._snapshots.clear()

    async def refresh_user(self, user_id: str) -> list[McpActiveServer]:
        endpoints = [
            self._endpoint_from_row(row)
            for row in self.database.list_mcp_servers(user_id)
            if row["enabled"]
        ]
        endpoints.extend(endpoint for endpoint in self._file_endpoints if endpoint.enabled)
        await asyncio.gather(*(self._discover_one(endpoint) for endpoint in endpoints))
        self.adopt_user(user_id)
        return self.public_servers(user_id)

    def load_document(self, payload: object) -> None:
        self._file_endpoints = self._parse_document(payload)

    def adopt_user(self, user_id: str) -> None:
        for row in self.database.list_mcp_servers(user_id):
            key = (user_id, str(row["id"]))
            current = self._snapshots.get(key)
            resources = current.resources if current else []
            self._snapshots[key] = self._snapshot_from_row(row, resources)

    def public_servers(self, user_id: str) -> list[McpActiveServer]:
        servers = [self._public_from_row(row) for row in self.database.list_mcp_servers(user_id)]
        servers.extend(self._public_from_file(endpoint) for endpoint in self._file_endpoints)
        return servers

    def server_ids(self, user_id: str) -> list[str]:
        identifiers = [str(row["id"]) for row in self.database.list_mcp_servers(user_id)]
        identifiers.extend(endpoint.id for endpoint in self._file_endpoints)
        return identifiers

    def server_name(self, user_id: str, server_id: str) -> str | None:
        endpoint = self._endpoint_for(user_id, server_id)
        return endpoint.name if endpoint else None

    def readable_tool_names(self, user_id: str, server_id: str) -> list[str]:
        endpoint = self._endpoint_for(user_id, server_id)
        if endpoint is None or not endpoint.enabled:
            return []
        if endpoint.source == "database":
            row = self.database.get_mcp_server(user_id, server_id)
            if row is None or row["status"] != "ready":
                return []
            approved = set(json.loads(str(row["approved_tools_json"])))
            discovered = json.loads(str(row["discovered_tools_json"]))
            return [
                str(item["name"]) for item in discovered
                if isinstance(item, dict) and item.get("name") in approved and item.get("access") == "read"
            ]
        snapshot = self._snapshots.get(self._snapshot_key(endpoint))
        if snapshot is None or snapshot.status != "ready":
            return []
        return [tool.name for tool in snapshot.tools if tool.read_only]

    def resource_names(self, user_id: str, server_id: str) -> list[str]:
        endpoint = self._endpoint_for(user_id, server_id)
        if endpoint is None:
            return []
        snapshot = self._snapshots.get(self._snapshot_key(endpoint))
        if snapshot is None:
            return []
        return [resource.name for resource in snapshot.resources]

    def file_connectors(self) -> list[Connector]:
        connectors: list[Connector] = []
        for endpoint in self._file_endpoints:
            snapshot = self._snapshots.get(self._snapshot_key(endpoint))
            if snapshot is None or not snapshot.enabled or snapshot.status != "ready":
                continue
            tools = tuple(
                ToolDescriptor(name=tool.name, description=tool.description[:200], access=ToolAccess.READ)
                for tool in snapshot.tools if tool.read_only
            )
            if not tools:
                continue
            connectors.append(Connector(
                id=f"{MCP_CONNECTOR_PREFIX}{endpoint.id}",
                name=endpoint.name,
                description="Serveur MCP local",
                icon="mcp",
                capabilities=tuple(tool.name for tool in tools),
                available_tools=tools,
                required_scopes=tuple(
                    ConnectorPermission(
                        id=f"mcp.tool.{tool.name}", label=tool.name,
                        description=tool.description[:200], access=ToolAccess.READ,
                    )
                    for tool in tools
                ),
                availability="available",
                auth_provider=UnavailableAuthProvider(),
            ))
        return connectors

    def function_tools(
        self, user_id: str, connector_ids: list[str], *, conversation_id: str,
        agent_profile_id: str | None, execution_id: str, task_id: str, repository: object,
    ) -> list[FunctionTool]:
        built: list[FunctionTool] = []
        seen_names: set[str] = set()
        for connector_id in connector_ids:
            server_id = self._server_id(connector_id)
            endpoint = self._endpoint_for(user_id, server_id)
            if endpoint is None:
                raise McpAuthorizationError("MCP server is unavailable")
            for tool_name in self.readable_tool_names(user_id, server_id):
                if agent_profile_id and not self.database.agent_has_mcp_tool(
                    user_id, agent_profile_id, server_id, tool_name,
                ):
                    continue
                if not self._conversation_allows(user_id, conversation_id, endpoint):
                    raise McpAuthorizationError("MCP server is not assigned")
                schema = self._input_schema(user_id, endpoint, tool_name)
                spec = openai_tool_schema(server_id, tool_name, tool_name, schema)
                name = str(spec["name"])
                if name in seen_names:
                    continue
                seen_names.add(name)
                built.append(self._function_tool(
                    name=name,
                    description=str(spec["description"]),
                    parameters=spec["parameters"] if isinstance(spec["parameters"], dict) else {},
                    user_id=user_id,
                    server_id=server_id,
                    tool_name=tool_name,
                    conversation_id=conversation_id,
                    agent_profile_id=agent_profile_id,
                    execution_id=execution_id,
                    task_id=task_id,
                    repository=repository,
                ))
        if not built:
            raise McpAuthorizationError("MCP tool is not assigned")
        return built

    async def call_tool(
        self, user_id: str, server_id: str, tool_name: str, arguments: dict[str, object] | None, *,
        conversation_id: str | None, agent_profile_id: str | None, execution_id: str | None,
        task_id: str | None, repository: object | None, timeout: float | None = None,
    ) -> McpToolResult:
        if self._closed:
            result = McpToolResult(False, None, "L’outil MCP n’est pas disponible.")
            self._audit(user_id, server_id, tool_name, arguments or {}, "failed", None, "closed", execution_id, task_id, repository)
            return result
        endpoint = self._endpoint_for(user_id, server_id)
        if endpoint is None:
            result = McpToolResult(False, None, "L’outil MCP n’est pas autorisé.")
            self._audit(user_id, server_id, tool_name, arguments or {}, "failed", None, "unauthorized", execution_id, task_id, repository)
            return result
        lock = self._locks.setdefault(self._snapshot_key(endpoint), asyncio.Lock())
        down = False
        try:
            async with lock:
                result, down = await asyncio.wait_for(
                    self._invoke(
                        endpoint, user_id, tool_name, arguments or {}, conversation_id, agent_profile_id,
                        execution_id, task_id, repository,
                    ),
                    timeout or self._timeout,
                )
        except TimeoutError:
            result = McpToolResult(False, None, "L’outil MCP n’a pas répondu à temps.")
            self._audit(
                user_id, server_id, tool_name, arguments or {}, "failed", None, "timeout",
                execution_id, task_id, repository,
            )
        if down:
            await self._mark_error(endpoint, "Le serveur MCP n’a pas pu être contacté.")
        return result

    async def _discover_enabled(self) -> None:
        endpoints: list[ServerEndpoint] = []
        for owner_id in self.database.list_mcp_owner_ids():
            endpoints.extend(
                self._endpoint_from_row(row)
                for row in self.database.list_mcp_servers(owner_id)
                if row["enabled"]
            )
        endpoints.extend(endpoint for endpoint in self._file_endpoints if endpoint.enabled)
        if endpoints:
            await asyncio.gather(*(self._discover_one(endpoint) for endpoint in endpoints))

    async def _discover_one(self, endpoint: ServerEndpoint) -> None:
        try:
            tools, resources = await asyncio.wait_for(self._probe(endpoint), self._timeout)
        except TimeoutError:
            await self._mark_error(endpoint, "Le serveur MCP n’a pas répondu à temps.")
            return
        except Exception:
            logger.warning("MCP discovery failed for server %s", endpoint.id)
            await self._mark_error(endpoint, "Le serveur MCP n’a pas pu être inspecté.")
            return
        self._store_ready(endpoint, tools, resources)

    async def _probe(self, endpoint: ServerEndpoint) -> tuple[list[CachedTool], list[CachedResource]]:
        if endpoint.transport != "stdio":
            await asyncio.to_thread(
                validate_public_endpoint, endpoint.url or "", resolve=True,
                allow_loopback=self.settings.mcp_allow_loopback,
            )
        async with self._opener(endpoint) as session:
            tools = _parse_tools(await session.list_tools())
            try:
                resources = _parse_resources(await session.list_resources())
            except Exception:
                resources = []
        return tools, resources

    async def _invoke(
        self, endpoint: ServerEndpoint, user_id: str, tool_name: str, arguments: dict[str, object],
        conversation_id: str | None, agent_profile_id: str | None, execution_id: str | None,
        task_id: str | None, repository: object | None,
    ) -> tuple[McpToolResult, bool]:
        refusal = self._refusal(user_id, endpoint, tool_name, conversation_id, agent_profile_id)
        if refusal is not None:
            self._audit(user_id, endpoint.id, tool_name, arguments, "failed", None, "unauthorized", execution_id, task_id, repository)
            return McpToolResult(False, None, refusal), False
        try:
            async with self._opener(endpoint) as session:
                raw = await session.call_tool(tool_name, arguments)
        except Exception:
            logger.warning("MCP tool call failed for server %s", endpoint.id)
            self._audit(user_id, endpoint.id, tool_name, arguments, "failed", None, "connection", execution_id, task_id, repository)
            return McpToolResult(False, None, "L’outil MCP n’a pas pu être exécuté."), True
        ok, content = _call_succeeded(raw)
        stored = _bounded_text(content)
        self._audit(
            user_id, endpoint.id, tool_name, arguments, "done" if ok else "failed", stored,
            None if ok else "tool_error", execution_id, task_id, repository,
        )
        if ok:
            try:
                parsed: object = json.loads(stored)
            except json.JSONDecodeError:
                parsed = stored
            return McpToolResult(True, parsed, None), False
        return McpToolResult(False, None, "L’outil MCP a renvoyé une erreur."), False

    def _function_tool(
        self, *, name: str, description: str, parameters: dict[str, object], user_id: str, server_id: str,
        tool_name: str, conversation_id: str, agent_profile_id: str | None, execution_id: str, task_id: str,
        repository: object,
    ) -> FunctionTool:
        manager = self

        async def invoke(_context: object, raw_arguments: str) -> str:
            try:
                parsed = json.loads(raw_arguments) if raw_arguments else {}
            except json.JSONDecodeError:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            try:
                result = await manager.call_tool(
                    user_id, server_id, tool_name, parsed, conversation_id=conversation_id,
                    agent_profile_id=agent_profile_id, execution_id=execution_id, task_id=task_id,
                    repository=repository,
                )
            except Exception:
                logger.warning("MCP tool handler failed for server %s", server_id)
                result = McpToolResult(False, None, "L’outil MCP n’a pas pu être exécuté.")
            if result.ok:
                payload: dict[str, object] = {"ok": True, "content": result.content}
            else:
                payload = {"ok": False, "error": result.error or "L’outil MCP n’a pas pu être exécuté."}
            return json.dumps(payload, ensure_ascii=False, default=str)

        return FunctionTool(
            name=name,
            description=description,
            params_json_schema=parameters,
            on_invoke_tool=invoke,
            strict_json_schema=False,
        )

    def _store_ready(self, endpoint: ServerEndpoint, tools: list[CachedTool], resources: list[CachedResource]) -> None:
        self._snapshots[self._snapshot_key(endpoint)] = ServerSnapshot(
            id=endpoint.id, user_id=endpoint.user_id, name=endpoint.name, transport=endpoint.transport,
            source=endpoint.source, status="ready", enabled=endpoint.enabled, tools=tools, resources=resources,
        )
        if endpoint.source != "database" or endpoint.user_id is None:
            return
        payload = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
                "access": "read" if tool.read_only else "write",
                "requires_human_approval": not tool.read_only,
            }
            for tool in tools
        ]
        self.database.update_mcp_server_tools(endpoint.user_id, endpoint.id, payload, status="ready", error=None)
        if endpoint.enabled:
            self.database.set_mcp_server_approved_tools(
                endpoint.user_id, endpoint.id, [tool.name for tool in tools if tool.read_only],
            )

    async def _mark_error(self, endpoint: ServerEndpoint, message: str) -> None:
        current = self._snapshots.get(self._snapshot_key(endpoint))
        self._snapshots[self._snapshot_key(endpoint)] = ServerSnapshot(
            id=endpoint.id, user_id=endpoint.user_id, name=endpoint.name, transport=endpoint.transport,
            source=endpoint.source, status="error", enabled=endpoint.enabled,
            tools=current.tools if current else [], resources=current.resources if current else [], error=message,
        )
        if endpoint.source == "database" and endpoint.user_id is not None:
            self.database.set_mcp_server_status(endpoint.user_id, endpoint.id, "error", message)
        if self.on_state_change is not None:
            await self.on_state_change(endpoint.user_id, endpoint.id)

    def _audit(
        self, user_id: str, server_id: str, tool_name: str, arguments: dict[str, object], status: str,
        output: str | None, error: str | None, execution_id: str | None, task_id: str | None, repository: object | None,
    ) -> None:
        safe_arguments = redact_value(arguments)
        if not isinstance(safe_arguments, dict):
            safe_arguments = {}
        try:
            self.database.insert_mcp_invocation(
                str(uuid4()), user_id, execution_id, task_id, server_id, tool_name,
                safe_arguments, status, output, error,
            )
        except Exception:
            logger.warning("MCP invocation was not stored")
        if repository is None or not execution_id or not task_id:
            return
        server_name = self.server_name(user_id, server_id) or server_id
        record = getattr(repository, "record_mcp_tool", None)
        if record is None:
            return
        try:
            record(user_id, execution_id, task_id, server_name, tool_name, "done" if status == "done" else "failed")
        except Exception:
            logger.warning("MCP activity event was not stored")

    def _refusal(
        self, user_id: str, endpoint: ServerEndpoint, tool_name: str, conversation_id: str | None,
        agent_profile_id: str | None,
    ) -> str | None:
        if not endpoint.enabled or tool_name not in self.readable_tool_names(user_id, endpoint.id):
            return "L’outil MCP n’est pas autorisé."
        if not self._conversation_allows(user_id, conversation_id, endpoint):
            return "L’outil MCP n’est pas autorisé."
        if agent_profile_id and not self.database.agent_has_mcp_tool(user_id, agent_profile_id, endpoint.id, tool_name):
            return "L’outil MCP n’est pas autorisé."
        return None

    def _conversation_allows(self, user_id: str, conversation_id: str | None, endpoint: ServerEndpoint) -> bool:
        if endpoint.source == "file":
            return True
        if not conversation_id:
            return False
        selected = set(self.database.get_conversation_connector_ids(user_id, conversation_id))
        return f"{MCP_CONNECTOR_PREFIX}{endpoint.id}" in selected

    def _input_schema(self, user_id: str, endpoint: ServerEndpoint, tool_name: str) -> dict[str, object]:
        if endpoint.source == "database" and endpoint.user_id is not None:
            row = self.database.get_mcp_server(user_id, endpoint.id)
            if row is not None:
                for item in json.loads(str(row["discovered_tools_json"])):
                    if isinstance(item, dict) and item.get("name") == tool_name and isinstance(item.get("input_schema"), dict):
                        return item["input_schema"]
        snapshot = self._snapshots.get(self._snapshot_key(endpoint))
        if snapshot is None:
            return {"type": "object", "properties": {}}
        for tool in snapshot.tools:
            if tool.name == tool_name:
                return tool.input_schema
        return {"type": "object", "properties": {}}

    def _endpoint_for(self, user_id: str, server_id: str) -> ServerEndpoint | None:
        row = self.database.get_mcp_server(user_id, server_id)
        if row is not None:
            return self._endpoint_from_row(row)
        for endpoint in self._file_endpoints:
            if endpoint.id == server_id:
                return endpoint
        return None

    def _endpoint_from_row(self, row: dict[str, object]) -> ServerEndpoint:
        url = str(row["url"])
        return ServerEndpoint(
            id=str(row["id"]), user_id=str(row["user_id"]), name=str(row["name"]),
            transport=transport_for_url(url), source="database", enabled=bool(row["enabled"]),
            url=url, headers=self._headers(row),
        )

    def _snapshot_from_row(self, row: dict[str, object], resources: list[CachedResource]) -> ServerSnapshot:
        tools: list[CachedTool] = []
        for item in json.loads(str(row["discovered_tools_json"])):
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            schema = item.get("input_schema") if isinstance(item.get("input_schema"), dict) else {}
            tools.append(CachedTool(
                name=str(item["name"]),
                description=str(item.get("description") or "")[:2000],
                input_schema=schema,
                read_only=item.get("access") == "read",
            ))
        status = str(row["status"])
        if status not in {"not_checked", "ready", "error"}:
            status = "not_checked"
        return ServerSnapshot(
            id=str(row["id"]), user_id=str(row["user_id"]), name=str(row["name"]),
            transport=transport_for_url(str(row["url"])), source="database", status=status,
            enabled=bool(row["enabled"]), tools=tools, resources=resources,
            error=str(row["last_error"]) if row.get("last_error") else None,
        )

    def _public_from_row(self, row: dict[str, object]) -> McpActiveServer:
        approved = set(json.loads(str(row["approved_tools_json"])))
        tools = [
            McpActiveTool(name=str(item["name"]), description=str(item.get("description") or "")[:300])
            for item in json.loads(str(row["discovered_tools_json"]))
            if isinstance(item, dict) and item.get("name") in approved and item.get("access") == "read"
        ]
        snapshot = self._snapshots.get((str(row["user_id"]), str(row["id"])))
        resources = self._public_resources(snapshot)
        status = str(row["status"])
        if status not in {"not_checked", "ready", "error"}:
            status = "not_checked"
        return McpActiveServer(
            id=str(row["id"]), name=str(row["name"]), transport=transport_for_url(str(row["url"])),
            status=status, enabled=bool(row["enabled"]), tools=tools, resources=resources,
        )

    def _public_from_file(self, endpoint: ServerEndpoint) -> McpActiveServer:
        snapshot = self._snapshots.get(self._snapshot_key(endpoint))
        tools = [
            McpActiveTool(name=tool.name, description=tool.description[:300])
            for tool in (snapshot.tools if snapshot else []) if tool.read_only
        ]
        return McpActiveServer(
            id=endpoint.id, name=endpoint.name, transport=endpoint.transport,
            status=snapshot.status if snapshot else "not_checked", enabled=endpoint.enabled,
            tools=tools if snapshot and snapshot.status == "ready" else [],
            resources=self._public_resources(snapshot),
        )

    @staticmethod
    def _public_resources(snapshot: ServerSnapshot | None) -> list[McpActiveResource]:
        if snapshot is None:
            return []
        return [
            McpActiveResource(name=resource.name, description=resource.description, uri=_public_uri(resource.uri))
            for resource in snapshot.resources
        ]

    def _headers(self, row: dict[str, object]) -> dict[str, str] | None:
        encrypted = row.get("encrypted_auth_token")
        if not encrypted:
            return None
        key = self.settings.connector_token_key
        if not key:
            return None
        try:
            token = TokenVault(key).decrypt_payload(str(encrypted)).get("auth_token")
        except Exception:
            logger.warning("MCP credential could not be read for server %s", row.get("id"))
            return None
        if not isinstance(token, str) or not token:
            return None
        return {"Authorization": f"Bearer {token}"}

    def _load_file(self) -> None:
        path = self.settings.mcp_servers_path
        if not path.is_file():
            self._file_endpoints = []
            return
        try:
            self._file_endpoints = self._parse_document(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, ValueError):
            logger.warning("MCP server file was ignored")
            self._file_endpoints = []

    def _parse_document(self, payload: object) -> list[ServerEndpoint]:
        if not isinstance(payload, dict) or not isinstance(payload.get("servers"), list):
            raise ValueError("MCP server file is invalid")
        endpoints: list[ServerEndpoint] = []
        seen: set[str] = set()
        for item in payload["servers"]:
            endpoint = self._parse_endpoint(item)
            if endpoint is None or endpoint.id in seen:
                continue
            seen.add(endpoint.id)
            endpoints.append(endpoint)
        return endpoints

    def _parse_endpoint(self, item: object) -> ServerEndpoint | None:
        if not isinstance(item, dict):
            return None
        identifier = item.get("id")
        name = item.get("name")
        transport = item.get("transport")
        if not isinstance(identifier, str) or not _SERVER_ID.fullmatch(identifier):
            return None
        if not isinstance(name, str) or not name.strip():
            return None
        if transport not in {"stdio", "sse", "streamable-http"}:
            return None
        enabled = bool(item.get("enabled", False))
        if transport == "stdio":
            command = item.get("command")
            if not isinstance(command, str) or not command.strip() or _UNSAFE_COMMAND.search(command):
                return None
            args = item.get("args") or []
            if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
                return None
            env = item.get("env")
            if env is not None and (
                not isinstance(env, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in env.items())
            ):
                return None
            return ServerEndpoint(
                id=identifier, user_id=None, name=name.strip()[:80], transport="stdio", source="file",
                enabled=enabled, command=command, args=tuple(args), env=env,
            )
        url = item.get("url")
        if not isinstance(url, str):
            return None
        try:
            validate_public_endpoint(url, resolve=False, allow_loopback=self.settings.mcp_allow_loopback)
        except ValueError:
            return None
        return ServerEndpoint(
            id=identifier, user_id=None, name=name.strip()[:80], transport=transport, source="file",
            enabled=enabled, url=url,
        )

    @staticmethod
    def _snapshot_key(endpoint: ServerEndpoint) -> tuple[str, str]:
        return (endpoint.user_id or "", endpoint.id)

    @staticmethod
    def _server_id(connector_id: str) -> str:
        if not connector_id.startswith(MCP_CONNECTOR_PREFIX):
            raise McpAuthorizationError("Invalid MCP connector id")
        return connector_id.removeprefix(MCP_CONNECTOR_PREFIX)
