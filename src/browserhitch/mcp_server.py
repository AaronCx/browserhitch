"""The ``browserhitch-mcp`` entry point — an MCP server over stdio.

Phase 0 ships only the console entry point so packaging is complete. The tools
(``use_profile``, ``goto``, ``snapshot``, ``click``, ``type``, ``fill``, ``read_text``,
``page_info``, ``tabs`` …) are wired against the backends in Phase 1.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    print(
        "browserhitch-mcp: the MCP server is wired in Phase 1 (phase-1-launch). "
        "Use `browserhitch profiles list` to exercise the profile manager now.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
