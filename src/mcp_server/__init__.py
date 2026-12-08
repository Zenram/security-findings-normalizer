"""Findings gateway: shared models + store (Step 1) and the MCP server (Step 2).

`models` and `store` have no dependency on the `mcp` package, so the agent's local
tools (Step 1) and the MCP server (Step 2) enforce the SAME access policy from the
SAME code.
"""
