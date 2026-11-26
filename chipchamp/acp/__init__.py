"""Agent Client Protocol (ACP): Chipchamp's agent, hosted by an editor.

MCP (chipchamp/mcp) lets another tool QUERY the design database. ACP is the
other direction of trust: an editor starts `chipchamp acp`, and the same agent
loop the terminal runs talks to it over stdio — the conversation, each tool
call, each diff and each approval prompt appear in the editor's own panel.
"""
from .server import PROTOCOL_VERSION, AcpServer

__all__ = ["AcpServer", "PROTOCOL_VERSION"]
