# browserhitch

> A local-first **capability bridge** that connects an AI agent (e.g. a Claude Code instance) to a
> browser, across multiple backends, behind one stable agent-facing interface — an **MCP server**
> plus a thin **CLI** for testing.

browserhitch is **not an agent**. It contains **zero LLM calls** — the agent is the caller. This
keeps it model-agnostic, free to run, and off any metered API.

Its reason to exist is the **unifying identity/profile manager**: one place that names and manages
real-session Chromium profiles, fresh-session Playwright engines, and stealth identities, with a
single agent-facing contract that behaves *identically* across all of them.

Full documentation is built up over the phased plan in
[`BROWSERHITCH_BUILD.md`](./BROWSERHITCH_BUILD.md). This README is fleshed out in the final phase.

## Status

Under active construction. See `BROWSERHITCH_BUILD.md` for the phase plan and definition of done.

## License

[MIT](./LICENSE) © Aaron Character
