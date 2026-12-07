#!/usr/bin/env bash
# SursumAI — one-command installer (Ollama-style), fully self-contained.
#
#   curl -fsSL https://github.com/Ga0512/SursumAI/raw/main/install.sh | bash
#
# No git required: downloads a tarball, resolves Python via uv, creates the venv,
# puts `sursumai` on the PATH, adds a desktop icon, and starts everything.
#
# Overrides (env):
#   SURSUMAI_REPO        github repo to fetch the tarball from (default Ga0512/SursumAI)
#   SURSUMAI_VERSION     released tag to install (default: the pinned tag below)
#   SURSUMAI_TARBALL_URL full tarball URL (takes precedence over repo+version)
#   SURSUMAI_SHA256      expected sha256 of the tarball (skips the published one)
#   SURSUMAI_DIR         install dir (default $HOME/sursumai)
#   SURSUMAI_SRC_DIR     use a local source dir instead of downloading (dev/testing)
#
# Installs a released TAG, never a moving branch: what you install today is
# byte-for-byte what you installed yesterday, and the tarball is checked
# against the sha256 published with the release before a single file is used.
#
# Idempotent: re-running updates the code but never deletes sursumai.db / logs.

set -euo pipefail

SURSUMAI_REPO="${SURSUMAI_REPO:-Ga0512/SursumAI}"
# Pinned release. Bump together with the VERSION file when cutting a release.
SURSUMAI_PINNED="v1.0.34"
SURSUMAI_VERSION="${SURSUMAI_VERSION:-$SURSUMAI_PINNED}"
SURSUMAI_SHA256="${SURSUMAI_SHA256:-}"

RELEASE_BASE="https://github.com/$SURSUMAI_REPO/releases/download/$SURSUMAI_VERSION"

# The release ships its own tarball as an asset. GitHub's auto-generated
# source archives are NOT byte-stable over time (their compression has changed
# before, invalidating every published checksum), and this installer aborts on
# a mismatch — so a checksum taken from one of those would eventually brick
# installs on its own. An uploaded asset never changes after publication.
SURSUMAI_ASSET="sursumai-${SURSUMAI_VERSION#v}.tar.gz"
SURSUMAI_TARBALL_URL="${SURSUMAI_TARBALL_URL:-$RELEASE_BASE/$SURSUMAI_ASSET}"
SURSUMAI_SHA256_URL="$RELEASE_BASE/SHA256SUMS"

case "$SURSUMAI_VERSION" in
  v[0-9]*) ;;
  *)  # a branch, for development only: no release assets exist for it
      SURSUMAI_TARBALL_URL="https://github.com/$SURSUMAI_REPO/archive/refs/heads/$SURSUMAI_VERSION.tar.gz"
      SURSUMAI_SHA256_URL=""
      ;;
esac
SURSUMAI_DIR="${SURSUMAI_DIR:-$HOME/sursumai}"
SURSUMAI_SRC_DIR="${SURSUMAI_SRC_DIR:-}"
BIN_DIR="$HOME/.local/bin"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
dim()  { printf '\033[2m%s\033[0m\n' "$*"; }
ok()   { printf '\033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!\033[0m %s\n' "$*"; }
fail() { printf '\033[31m✗\033[0m %s\n' "$*"; exit 1; }

echo
bold "◆ SursumAI — installer"
echo

# --- detect OS ---------------------------------------------------------------
IS_MAC=0; IS_WSL=0
case "$(uname -s)" in
  Darwin) IS_MAC=1 ;;
  Linux)
    if grep -qi "microsoft" /proc/version 2>/dev/null; then IS_WSL=1; fi
    ;;
  *) fail "unsupported operating system: $(uname -s)" ;;
esac

command -v curl >/dev/null 2>&1 || fail "curl not found. Install curl first."
command -v tar  >/dev/null 2>&1 || fail "tar not found."

# `docker info` blocks for a long time when Docker is installed but the daemon
# is not running - very common on WSL with Docker Desktop closed. This script is
# often the first thing a new user runs, and a silent hang is the worst possible
# first impression, so every probe is bounded. macOS ships no timeout(1), hence
# the fallback.
run_with_timeout() {
  local secs="$1"; shift
  local rc=0
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@" || rc=$?
    return "$rc"
  fi
  "$@" &
  local pid=$!
  ( sleep "$secs"; kill -9 "$pid" 2>/dev/null ) &
  local watchdog=$!
  wait "$pid" 2>/dev/null || rc=$?
  kill "$watchdog" 2>/dev/null || true
  # reap it now: left in the job table, bash 3.2 (macOS's /bin/bash) reports
  # it later as `Terminated: 15 ( sleep "$secs"; kill -9 "$pid" )` in the
  # middle of an install that is going fine
  wait "$watchdog" 2>/dev/null || true
  return "$rc"
}

docker_running() {
  command -v docker >/dev/null 2>&1 || return 1
  run_with_timeout 10 docker info >/dev/null 2>&1
}

# --- integrity -----------------------------------------------------------------
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d" " -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d" " -f1
  else
    echo ""
  fi
}

verify_checksum() {
  local file="$1" expected="$SURSUMAI_SHA256" actual

  if [ -z "$expected" ] && [ -n "$SURSUMAI_SHA256_URL" ]; then
    # SHA256SUMS lines name the file in one of two ways, and BOTH have to be
    # read here: `sha256sum` writes "<sha>  <name>" (two spaces, text mode)
    # and `sha256sum -b` writes "<sha> *<name>" (space, asterisk, binary).
    # The published files used the second one while this grep looked for a
    # space followed by the name, so it never matched: `expected` stayed
    # empty, the branch below said "no published checksum" and the install
    # continued UNVERIFIED on every release that shipped a SHA256SUMS. The
    # mismatch is silent by construction — a checksum that cannot be found
    # looks exactly like a checksum that was never published.
    expected="$(curl -fsSL "$SURSUMAI_SHA256_URL" 2>/dev/null \
      | awk -v a="$SURSUMAI_ASSET" '{ n = $2; sub(/^\*/, "", n); if (n == a) { print $1; exit } }' \
      || true)"
  fi
  if [ -z "$expected" ]; then
    warn "no published checksum for $SURSUMAI_VERSION — cannot verify the download."
    echo "  Continuing, but pass SURSUMAI_SHA256=<sha> to verify it yourself."
    return 0
  fi

  actual="$(sha256_of "$file")"
  if [ -z "$actual" ]; then
    warn "neither sha256sum nor shasum found — skipping verification."
    return 0
  fi
  if [ "$actual" != "$expected" ]; then
    fail "checksum mismatch for $SURSUMAI_VERSION.
    expected $expected
    got      $actual
  The download was corrupted or tampered with — nothing was installed."
  fi
  ok "Checksum verified ($SURSUMAI_VERSION)."
}

# --- code (tarball, no git) ----------------------------------------------------
mkdir -p "$SURSUMAI_DIR"

if [ -n "$SURSUMAI_SRC_DIR" ]; then
  ok "Using local source: $SURSUMAI_SRC_DIR"
  cp -a "$SURSUMAI_SRC_DIR"/. "$SURSUMAI_DIR"/
else
  echo "Downloading SursumAI $SURSUMAI_VERSION …"
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  curl -fsSL "$SURSUMAI_TARBALL_URL" -o "$TMP/sursumai.tar.gz" \
    || fail "failed to download $SURSUMAI_TARBALL_URL"
  # Before a single byte is extracted. This function existed for months without
  # ever being called, while the README and every release note promised it ran.
  verify_checksum "$TMP/sursumai.tar.gz"
  mkdir -p "$TMP/src"
  tar -xzf "$TMP/sursumai.tar.gz" -C "$TMP/src"
  # GitHub tarballs include a root dir (e.g. sursumai-1.0) — normalize it
  # `find -printf` is GNU only: on macOS it fails with "unknown primary or
  # operator", and the install died right here, right after saying the
  # checksum was fine. dirname is POSIX and works on both.
  START="$(find "$TMP/src" -maxdepth 2 -name start.sh | head -1)"
  INNER="${START:+$(dirname "$START")}"
  SOURCE="${INNER:-$TMP/src}"
  cp -a "$SOURCE"/. "$SURSUMAI_DIR"/
  ok "Code installed to $SURSUMAI_DIR"
fi

cd "$SURSUMAI_DIR"

# --- python: uv preferred -------------------------------------------------------
ensure_uv() {
  command -v uv >/dev/null 2>&1 && return 0
  if [ "$IS_WSL" -eq 1 ] || [ "$IS_MAC" -eq 1 ] || [ -n "$(command -v apt-get)" ]; then
    echo "Installing uv…"
    curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 \
      || warn "could not install uv (will try python3)"
  fi
  # uv lands in ~/.local/bin (older installers: ~/.cargo/bin), which this
  # shell does not have yet. Without this, the check below fails right
  # after a successful install and a Mac falls through to the stub at
  # /usr/bin/python3 — the one that opens the Xcode dialog and builds
  # nothing.
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  command -v uv >/dev/null 2>&1
}

PY=""
if ensure_uv; then
  export PATH="$HOME/.local/bin:$PATH"
  ok "uv available."
  if [ ! -x "$SURSUMAI_DIR/.venv/bin/python" ]; then
    echo "Creating virtual environment (uv venv)…"
    uv venv --python 3.11 .venv >/dev/null 2>&1 || uv venv .venv >/dev/null \
      || fail "could not create the virtual environment"
  fi
  PY="$SURSUMAI_DIR/.venv/bin/python"
  echo "Installing dependencies (uv pip)…"
  uv pip install --python "$PY" -q -r requirements.txt || \
    "$PY" -m pip install --quiet -r requirements.txt || \
    fail "could not install dependencies"
else
  PYBIN="$(command -v python3 || command -v python || true)"
  [ -n "$PYBIN" ] || fail "no Python 3 found. Install Python 3.10+ or uv."
  ok "Using system Python ($PYBIN)."
  if [ ! -x "$SURSUMAI_DIR/.venv/bin/python" ]; then
    if ! "$PYBIN" -m venv .venv 2>/dev/null; then
      if [ "$IS_MAC" -eq 1 ]; then
        # /usr/bin/python3 on macOS is a stub that asks for the command line
        # tools and builds nothing. Say that, not "could not create".
        fail "macOS needs its command line tools. Run:  xcode-select --install
  then run this installer again."
      fi
      fail "could not create the virtual environment with $PYBIN"
    fi
  fi
  PY="$SURSUMAI_DIR/.venv/bin/python"
  "$PY" -m pip install --quiet --upgrade pip
  "$PY" -m pip install --quiet -r requirements.txt || \
    fail "could not install dependencies"
fi
ok "Environment ready."

# --- docker (optional) ----------------------------------------------------------
# Docker unlocks the GPU (vLLM and llama.cpp with CUDA). Without it, SursumAI
# still works on CPU. We ask and install automatically when possible.

has_nvidia() {
  command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1
}

ensure_docker() {
  docker_running && return 0
  if command -v docker >/dev/null 2>&1; then
    warn "Docker is installed but the daemon is not responding."
    echo "  Open Docker Desktop and run the installer again — or keep going on CPU for now."
    return 1
  fi

  echo
  echo "Docker is not installed. It is optional."
  if has_nvidia; then
    echo "You have an NVIDIA GPU: without Docker, SursumAI runs llama-server with"
    echo "a native CUDA build and still uses the GPU. Docker adds vLLM, which is"
    echo "faster under real traffic."
  else
    echo "Without it, SursumAI runs models on the CPU, which works everywhere."
  fi
  # `curl | bash` feeds this script on stdin, so a plain `read` would swallow
  # the next line of the script as the answer. Ask the terminal instead, and
  # with no terminal at all (an SSH-driven install) take the default: no.
  if ! { : </dev/tty; } 2>/dev/null; then
    echo "No terminal to ask on — continuing without Docker."
    return 1
  fi
  printf "Install Docker now? [y/N] "
  read -r ans </dev/tty
  case "$ans" in
    y|Y|yes|YES) ;;
    *) echo "Ok — continuing without Docker. You can install it later."; return 1 ;;
  esac

  if [ "$IS_WSL" -eq 1 ] || [ -n "$(command -v apt-get)" ]; then
    echo "Installing docker.io via apt (requires sudo)…"
    sudo apt-get update -qq && sudo apt-get install -y -qq docker.io \
      || fail "could not install Docker via apt. Install it manually: https://docs.docker.com/engine/install/"
    docker_running \
      && ok "Docker installed and running." \
      || { warn "Docker installed. Start the daemon (sudo systemctl start docker) and run the installer again."; return 1; }
  elif [ "$IS_MAC" -eq 1 ]; then
    warn "On macOS install Docker Desktop: https://www.docker.com/products/docker-desktop/"
    return 1
  else
    warn "Install Docker manually: https://docs.docker.com/engine/install/"
    return 1
  fi
}

# --- CLI on PATH ----------------------------------------------------------------
mkdir -p "$BIN_DIR"
# A launcher, not a symlink. The script starts with `#!/usr/bin/env python3`,
# and on a Mac without the command line tools that resolves to a stub which
# only opens the Xcode dialog — the CLI never ran. Calling the environment we
# just built has no such problem, and the CLI gets the app's own dependencies.
# Remove first: an install before v1.0.24 left a SYMLINK here, and `cat >`
# follows it — the launcher was written straight into the Python script it was
# supposed to call, and the CLI died with "Missing parentheses in call to
# 'exec'". Deleting the link means we replace it instead of writing through it.
rm -f "$BIN_DIR/sursumai"
cat > "$BIN_DIR/sursumai" <<LAUNCHER
#!/bin/sh
exec "$SURSUMAI_DIR/.venv/bin/python" "$SURSUMAI_DIR/sursumai/bin/sursumai" "\$@"
LAUNCHER
chmod +x "$BIN_DIR/sursumai" "$SURSUMAI_DIR/sursumai/bin/sursumai"

add_path() {
  local rc="$1" line='export PATH="$HOME/.local/bin:$PATH"'
  [ -f "$rc" ] || touch "$rc"
  grep -qF "$line" "$rc" || printf '\n%s\n' "$line" >> "$rc"
}
if [ "$IS_MAC" -eq 1 ]; then
  add_path "$HOME/.zprofile"
else
  [ -n "${BASH_VERSION:-}" ] && add_path "$HOME/.bashrc"
  [ -f "$HOME/.zshrc" ] && add_path "$HOME/.zshrc"
fi
export PATH="$BIN_DIR:$PATH"
ok "Command 'sursumai' on PATH ($BIN_DIR)."

# A machine added from another SursumAI stops here: a server has no desktop to
# put an icon on, and whoever added it still has to hand it the agent key — an
# agent started before that would make up a key of its own and refuse every call.
if [ "${SURSUMAI_AGENT_ONLY:-0}" = "1" ]; then
  ok "Installed (agent only). It is started over SSH by the machine that added it."
  exit 0
fi

# --- desktop icon ---------------------------------------------------------------
ICON_SRC="$SURSUMAI_DIR/assets/sursumai-logo.svg"

if [ "$IS_MAC" -eq 1 ]; then
  APP="$HOME/Applications/SursumAI.app"
  mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
  cp -f "$ICON_SRC" "$APP/Contents/Resources/icon.svg"
  cat > "$APP/Contents/MacOS/SursumAI" <<EOF
#!/bin/bash
exec "$BIN_DIR/sursumai" --ui
EOF
  chmod +x "$APP/Contents/MacOS/SursumAI"
  cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>SursumAI</string>
  <key>CFBundleDisplayName</key><string>SursumAI</string>
  <key>CFBundleIdentifier</key><string>ai.sursum.app</string>
  <key>CFBundleExecutable</key><string>SursumAI</string>
  <key>CFBundlePackageType</key><string>APPL</string>
</dict>
</plist>
EOF
  ok "Shortcut at ~/Applications/SursumAI.app"

elif [ "$IS_WSL" -eq 1 ]; then
  # shortcut on the Windows Desktop
  # cmd.exe is only on the PATH when Windows interop is on — not over SSH, not
  # with interop disabled. Under `set -e` a missing one killed the installer
  # right here with exit 127 and not a word printed. The shortcut is a nicety.
  WIN_PROFILE=""
  if command -v cmd.exe >/dev/null 2>&1; then
    WIN_PROFILE="$(cmd.exe /c "echo %USERPROFILE%" 2>/dev/null | tr -d '\r' | sed 's/ *$//' || true)"
  fi
  if [ -n "$WIN_PROFILE" ]; then
    DESKTOP="$(wslpath -u "$WIN_PROFILE\\Desktop")" 2>/dev/null || DESKTOP=""
    if [ -n "$DESKTOP" ] && [ -d "$DESKTOP" ]; then
      # the .bat does the work; a .lnk pointing at it carries the icon (a .bat
      # cannot have one). No PowerShell, no .lnk: the .bat alone still works.
      WIN_DIR="$(wslpath -u "$WIN_PROFILE")/.sursumai"
      mkdir -p "$WIN_DIR"
      cp -f "$SURSUMAI_DIR/assets/sursumai.ico" "$WIN_DIR/sursumai.ico" 2>/dev/null || true
      cat > "$WIN_DIR/sursumai.bat" <<EOF
@echo off
wsl -e bash -lc "$BIN_DIR/sursumai --ui"
EOF
      rm -f "$DESKTOP/sursumai.bat"
      if command -v powershell.exe >/dev/null 2>&1 && powershell.exe -NoProfile -Command \
          "\$s=(New-Object -ComObject WScript.Shell).CreateShortcut('$WIN_PROFILE\\Desktop\\SursumAI.lnk');\$s.TargetPath='$WIN_PROFILE\\.sursumai\\sursumai.bat';\$s.IconLocation='$WIN_PROFILE\\.sursumai\\sursumai.ico';\$s.WindowStyle=7;\$s.Save()" \
          >/dev/null 2>&1; then
        ok "Shortcut on the Windows Desktop: SursumAI"
      else
        cp -f "$WIN_DIR/sursumai.bat" "$DESKTOP/sursumai.bat"
        ok "Shortcut on the Windows Desktop: sursumai.bat"
      fi
    fi
  fi
fi

# Linux menu icon (always, also on WSL)
if [ "$IS_MAC" -eq 0 ]; then
  ICON_DIR="$HOME/.local/share/icons"
  APP_DIR="$HOME/.local/share/applications"
  mkdir -p "$ICON_DIR" "$APP_DIR"
  cp -f "$ICON_SRC" "$ICON_DIR/sursumai.svg"
  cat > "$APP_DIR/sursumai.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=SursumAI
Comment=Your model. Your machine. Your URL.
Exec=$BIN_DIR/sursumai --ui
Icon=$ICON_DIR/sursumai.svg
Terminal=false
Categories=Development;Science;
EOF
  chmod +x "$APP_DIR/sursumai.desktop"
  command -v update-desktop-database >/dev/null 2>&1 && \
    update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
  ok "Icon added to the applications menu."
fi

# --- launch -----------------------------------------------------------------------
echo
ensure_docker || true
cd "$SURSUMAI_DIR"
# A scripted install (CI, a provisioning script, an image being baked) wants
# the install, not a dashboard opening on a machine with no screen.
if [ -n "${SURSUMAI_NO_START:-}" ]; then
  ok "Installed. Not starting (SURSUMAI_NO_START is set)."
else
  bold "Starting SursumAI…"
  if command -v sursumai >/dev/null 2>&1; then
    sursumai --ui
  else
    bash "$SURSUMAI_DIR/start.sh"
  fi
fi

echo
ok "Installation complete. Next steps:"
# `sursumai` was linked into a directory this shell may not have on its PATH
# yet: the rc file is only read by new shells, and a server has no menu.
if command -v sursumai >/dev/null 2>&1; then
  echo "  • Terminal:  sursumai status"
else
  echo "  • This shell: export PATH=\"$BIN_DIR:\$PATH\"   (new terminals have it already)"
  echo "  • Or run:     $BIN_DIR/sursumai status"
fi
# An `if`, never `[ -d … ] && echo`: that directory is Linux's application
# menu and a Mac has none, so the test came out false and, as the last
# command, made the whole script exit 1 -- every macOS install reported
# failure after "Installation complete", and `sursumai update` believed it.
if [ -d "$HOME/.local/share/applications" ]; then
  echo "  • Icon:      SursumAI in the applications menu"
fi
exit 0
