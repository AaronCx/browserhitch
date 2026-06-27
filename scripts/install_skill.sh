#!/usr/bin/env bash
# Install the browserhitch Claude Code skill as a discovery stub that *points at* this repo's
# copy (a symlink), so it always reflects the latest version instead of a frozen hand-copy.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_DIR/skills/browserhitch"
DEST_DIR="$HOME/.claude/skills"
DEST="$DEST_DIR/browserhitch"

if [ ! -f "$SRC/SKILL.md" ]; then
  echo "error: $SRC/SKILL.md not found" >&2
  exit 1
fi

mkdir -p "$DEST_DIR"
if [ -L "$DEST" ] || [ -e "$DEST" ]; then
  echo "Replacing existing $DEST"
  rm -rf "$DEST"
fi
ln -s "$SRC" "$DEST"

echo "Linked $DEST -> $SRC"
echo "The skill now tracks the repo copy; edits to $SRC are picked up automatically."
echo
echo "Also register the MCP server (invoke via uv so it resolves the project venv):"
echo "  claude mcp add browserhitch -s user -- uv --directory \"$REPO_DIR\" run browserhitch-mcp"
