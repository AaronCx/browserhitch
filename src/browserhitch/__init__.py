"""browserhitch — a local-first browser capability bridge for AI agents.

An MCP server plus a thin CLI that expose one stable, ref-based browser-automation
contract across multiple backends (fresh Playwright launches, attach-to-real-Chromium,
stealth identities, and Safari). Contains zero LLM calls — the agent is the caller.
"""

__version__ = "0.1.0"
