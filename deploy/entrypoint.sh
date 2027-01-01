#!/bin/sh
set -eu
REPO_DIR="${MT_LEG_REPO_ROOT:-/data/repo}"
REPO_URL="${MT_LEG_REPO_URL:-https://github.com/techxorcist/mt-legislation-context.git}"

if [ -n "${GIT_TOKEN:-}" ]; then
  cat > /usr/local/bin/git-askpass <<'EOF'
#!/bin/sh
case "$1" in
  Username*) echo "x-access-token" ;;
  Password*) echo "$GIT_TOKEN" ;;
esac
EOF
  chmod +x /usr/local/bin/git-askpass
  export GIT_ASKPASS=/usr/local/bin/git-askpass
  export GIT_TERMINAL_PROMPT=0
fi

git config --global --add safe.directory "$REPO_DIR"
if [ ! -d "$REPO_DIR/.git" ]; then
  echo "First boot: cloning data repo (full clone)..."
  git clone --single-branch --branch main "$REPO_URL" "$REPO_DIR"
else
  git -C "$REPO_DIR" pull --ff-only || echo "WARN: boot pull failed; serving existing checkout"
fi
# Historical text packs (release assets; see data/text-packs.json). Best-effort:
# a failed fetch means those sessions serve without extracted text until the
# next boot, never a failed boot.
python -m pipeline.jobs.fetch_text_packs --data-root "$REPO_DIR/data" \
  || echo "WARN: text-pack fetch failed; serving without missing historical text"
exec python -m mcp_server.remote --host 0.0.0.0 --port "${PORT:-8080}"
