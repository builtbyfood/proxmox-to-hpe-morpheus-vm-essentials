#!/usr/bin/env bash
# =============================================================================
# setup_vma.sh  v5.1
# Proxmox VE → HPE VM Essentials — VMA Extractor Setup
#
# Downloads the vma-extractor Python tool (github.com/jancc/vma-extractor)
# into the same directory as this script — no system-wide install needed.
#
# USAGE:
#   ./setup_vma.sh             # download vma-extractor here
#   ./setup_vma.sh --status    # show current status
#   ./setup_vma.sh --cleanup   # remove downloaded tool
# =============================================================================
set -euo pipefail

RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'
CYN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info() { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()   { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn() { echo -e "${YLW}[WARN]${NC}  $*"; }
die()  { echo -e "${RED}[FAIL]${NC}  $*" >&2; exit 1; }
hdr()  { echo -e "\n${BOLD}${CYN}── $* ──${NC}"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXTRACTOR="${SCRIPT_DIR}/vma-extractor.py"
GITHUB_URL="https://raw.githubusercontent.com/jancc/vma-extractor/master/vma.py"

# ── STATUS ────────────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--status" ]]; then
    hdr "VMA Extractor Status"
    if [[ -f "$EXTRACTOR" ]]; then
        ok "vma-extractor.py present: ${EXTRACTOR}"
    else
        info "vma-extractor.py not found in ${SCRIPT_DIR}"
        info "Run: ./setup_vma.sh"
    fi
    exit 0
fi

# ── CLEANUP ───────────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--cleanup" ]]; then
    hdr "Cleanup"
    if [[ -f "$EXTRACTOR" ]]; then
        rm -f "$EXTRACTOR"
        ok "Removed: ${EXTRACTOR}"
    else
        info "Nothing to remove."
    fi
    exit 0
fi

# ── INSTALL ───────────────────────────────────────────────────────────────────
hdr "Downloading vma-extractor"
info "Source : https://github.com/jancc/vma-extractor"
info "Destination : ${EXTRACTOR}"
info ""
info "This is a pure Python3 tool — no packages, no sudo, no system changes."

# Check python3
command -v python3 &>/dev/null \
    || die "python3 not found. Install with: apt-get install python3"

# Already installed?
if [[ -f "$EXTRACTOR" ]]; then
    ok "Already present: ${EXTRACTOR}"
    exit 0
fi

# Test connectivity
info "Checking connectivity to github.com..."
if ! curl -sk --connect-timeout 10 https://github.com -o /dev/null 2>/dev/null; then
    die "Cannot reach github.com.\nManually download vma.py from:\n  https://github.com/jancc/vma-extractor\nand save it as: ${EXTRACTOR}"
fi
ok "github.com reachable."

# Download
info "Downloading..."
curl -fsSL "$GITHUB_URL" -o "$EXTRACTOR" \
    || die "Download failed.\nTry manually:\n  curl -fsSL '${GITHUB_URL}' -o '${EXTRACTOR}'"
chmod +x "$EXTRACTOR"
ok "Downloaded → ${EXTRACTOR}"

# Quick verify
python3 "$EXTRACTOR" --help &>/dev/null \
    && ok "vma-extractor ready." \
    || warn "Installed but --help returned unexpected output — may still work."

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  vma-extractor Ready${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "  File   : ${EXTRACTOR}"
echo -e "  Usage  : python3 vma-extractor.py <backup.vma> <destdir>"
echo -e "  Cleanup: ./setup_vma.sh --cleanup"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo ""
