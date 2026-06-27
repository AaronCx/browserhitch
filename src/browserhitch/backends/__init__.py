"""Backend implementations behind the single ``Backend`` ABC.

Build order (each adds one backend without touching the agent-facing contract):
``playwright_launch`` → ``chromium_attach`` → ``stealth`` → ``safari``.
"""
