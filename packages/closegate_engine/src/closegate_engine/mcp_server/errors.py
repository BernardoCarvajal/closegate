"""Tool-error results for the MCP surface.

Per the MCP specification, failures a model can act on (unknown ids, invalid
arguments, wrong lifecycle state, segregation-of-duties refusals) are
returned as a tool result with ``isError: true`` rather than as a JSON-RPC
protocol error, so the model sees the message and can self-correct.

The structured payload keeps the long-standing ``{"error": "..."}`` shape
that existing clients (the closegate agent service, the web workspace, the
eval harness) read from ``structuredContent``; ``error_code`` is additive.

Policy-gate outcomes (``requires_human_approval`` / ``policy_violation``
envelopes) are *not* errors: they are the designed, successful answer of the
gate and are returned as normal results.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from mcp.types import CallToolResult, TextContent

ErrorCode = Literal[
    "not_found", "invalid_argument", "invalid_state", "sod_violation", "fx_rate_unavailable"
]


def tool_error(message: str, *, code: ErrorCode = "invalid_argument") -> CallToolResult:
    """Build an ``isError`` tool result carrying ``{"error", "error_code"}``."""
    payload: dict[str, Any] = {"error": message, "error_code": code}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structuredContent=payload,
        isError=True,
    )
