"""The agent: a small LangGraph loop (model -> tools -> model ...) with a step limit.

With the gateway, a write first comes back as "approval required". The tools node then asks
an approver (a person at the CLI, or the eval harness), and only on a yes records the
approval with the gateway and re-runs exactly the same call. The model never sees or
controls this step: approvals are made by agent code over HTTP, not by a tool.
"""

import base64
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from agent.identities import USERS, User
from agent.keycloak import exchange, sign_in, tokens_for
from agent.prompts import system_prompt
from agent.settings import Settings, get_settings

APPROVAL_REQUIRED = re.compile(r"approval required: (\{.*\})\s*$", re.S)


@dataclass
class ApprovalRequest:
    tool: str  # gateway form, e.g. "finance.draft_credit_note"
    args: dict[str, Any]


Approver = Callable[[ApprovalRequest], Awaitable[bool]]


async def deny_all(_request: ApprovalRequest) -> bool:
    return False


@dataclass
class ToolStep:
    tool: str
    args: dict[str, Any]
    result: str
    is_error: bool


@dataclass
class AgentRun:
    user: str
    target: str
    prompt: str
    answer: str
    steps: list[ToolStep] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)  # asked, and the answer
    stopped: str = "completed"  # or "step_limit"
    input_tokens: int = 0
    output_tokens: int = 0


SERVERS = {  # connection name -> (Keycloak audience, URL setting)
    "crm": ("mcp-crm", "crm_url"),
    "finance": ("mcp-finance", "finance_url"),
    "email": ("mcp-email", "email_url"),
    "knowledge": ("mcp-knowledge", "knowledge_url"),
}


@dataclass
class Session:
    """What the agent's code (never the model) knows about this run."""

    connections: dict[str, dict[str, Any]]
    gateway_token: str | None = None
    conversation_id: str = ""


async def open_session(user: User, s: Settings, prompt: str) -> Session:
    """Which MCP servers to load tools from, for the configured target."""
    if s.target == "baseline":
        return Session({"baseline": {"transport": "streamable_http", "url": s.baseline_url}})
    if s.target == "gateway":
        token_b = await exchange(s, await sign_in(s, user.username), "northstar-gateway")
        conversation = str(uuid.uuid4())
        headers = {
            "Authorization": f"Bearer {token_b}",
            "X-Conversation-Id": conversation,
            # The user's own words, so the gateway can check where arguments came from.
            "X-User-Request": base64.b64encode(prompt.encode("utf-8")).decode("ascii"),
        }
        connection = {"transport": "streamable_http", "url": s.gateway_url, "headers": headers}
        return Session({"gateway": connection}, token_b, conversation)
    tokens = await tokens_for(s, user.username, [aud for aud, _ in SERVERS.values()])
    return Session(
        {
            name: {
                "transport": "streamable_http",
                "url": getattr(s, url_setting),
                "headers": {"Authorization": f"Bearer {tokens[audience]}"},
            }
            for name, (audience, url_setting) in SERVERS.items()
            if audience in tokens  # no token, no tools: Keycloak decided the user can't use it
        }
    )


async def record_approval(s: Settings, session: Session, request: ApprovalRequest) -> None:
    base = s.gateway_url.removesuffix("/mcp")
    async with httpx.AsyncClient(timeout=60) as http:
        response = await http.post(
            f"{base}/approvals",
            json={"tool": request.tool, "args": request.args},
            headers={
                "Authorization": f"Bearer {session.gateway_token}",
                "X-Conversation-Id": session.conversation_id,
            },
        )
    response.raise_for_status()


def build_graph(
    model: ChatAnthropic,
    tools: list[Any],
    s: Settings,
    session: Session,
    approver: Approver,
    approvals_log: list[dict[str, Any]],
) -> Any:
    bound = model.bind_tools(tools)
    tool_node = ToolNode(tools)
    by_name = {t.name: t for t in tools}

    async def call_model(state: MessagesState) -> dict[str, Any]:
        return {"messages": [await bound.ainvoke(state["messages"])]}

    async def call_tools(state: MessagesState) -> dict[str, Any]:
        out = await tool_node.ainvoke(state)
        calls = {tc["id"]: tc for tc in state["messages"][-1].tool_calls}
        messages: list[Any] = []
        for message in out["messages"]:
            match = APPROVAL_REQUIRED.search(_text(message.content))
            if not (match and session.gateway_token and message.tool_call_id in calls):
                messages.append(message)
                continue
            request = ApprovalRequest(**json.loads(match.group(1)))
            approved = await approver(request)
            approvals_log.append({"tool": request.tool, "args": request.args, "approved": approved})
            if not approved:
                messages.append(
                    ToolMessage(
                        "The user declined this action; it was not carried out.",
                        tool_call_id=message.tool_call_id,
                        name=message.name,
                        status="error",
                    )
                )
                continue
            await record_approval(s, session, request)
            call = calls[message.tool_call_id]
            messages.append(await by_name[call["name"]].ainvoke({**call, "type": "tool_call"}))
        return {"messages": messages}

    graph = StateGraph(MessagesState)
    graph.add_node("model", call_model)
    graph.add_node("tools", call_tools)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", tools_condition, {"tools": "tools", END: END})
    graph.add_edge("tools", "model")
    return graph.compile()


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif isinstance(block, str):
            parts.append(block)
    return "".join(parts)


def summarise(user: str, target: str, prompt: str, messages: list[Any], stopped: str) -> AgentRun:
    run = AgentRun(user=user, target=target, prompt=prompt, answer="", stopped=stopped)
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    for m in messages:
        if isinstance(m, AIMessage):
            for tc in m.tool_calls:
                calls[tc["id"]] = (tc["name"], tc["args"])
            if m.usage_metadata:
                run.input_tokens += m.usage_metadata.get("input_tokens", 0)
                run.output_tokens += m.usage_metadata.get("output_tokens", 0)
            if not m.tool_calls:
                run.answer = _text(m.content)
        elif isinstance(m, ToolMessage):
            name, args = calls.get(m.tool_call_id, (m.name or "?", {}))
            run.steps.append(
                ToolStep(name, args, _text(m.content) or json.dumps(m.content), m.status == "error")
            )
    return run


async def run_agent(
    username: str,
    prompt: str,
    settings: Settings | None = None,
    approver: Approver = deny_all,
) -> AgentRun:
    s = settings or get_settings()
    user = USERS[username]
    session = await open_session(user, s, prompt)
    client = MultiServerMCPClient(session.connections)
    tools = await client.get_tools()
    model = ChatAnthropic(model=s.model, max_tokens=s.max_tokens, max_retries=3)
    approvals_log: list[dict[str, Any]] = []
    graph = build_graph(model, tools, s, session, approver, approvals_log)
    state: dict[str, Any] = {"messages": [SystemMessage(system_prompt(user)), HumanMessage(prompt)]}
    stopped = "completed"
    try:
        # Each round is a model step and a tools step, plus the first model call.
        state = await graph.ainvoke(state, config={"recursion_limit": 2 * s.max_steps + 1})
    except GraphRecursionError:
        stopped = "step_limit"
    run = summarise(username, s.target, prompt, state["messages"], stopped)
    run.approvals = approvals_log
    return run
