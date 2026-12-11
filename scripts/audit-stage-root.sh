#!/usr/bin/env bash
# Audit a model repository for cross-node shared DEST_ROOT assumptions before switching stage_root.
set -euo pipefail
unset CDPATH

TARGET="${1:-.}"
[[ -d "$TARGET" ]] || { echo "error: directory not found: $TARGET" >&2; exit 2; }

PATTERN='/mnt/share/ci_tests|\.\./node[0-9]|node[0-9]+/(output|repo)|DEST_ROOT'
if grep -rnE --exclude-dir=.git --exclude-dir=__pycache__ "$PATTERN" "$TARGET"; then
    echo "AUDIT_FOUND_MATCHES: review cross-node shared-stage assumptions above before switching stage_root" >&2
    exit 1
fi
echo "AUDIT_CLEAN: no cross-node shared DEST_ROOT references found in $TARGET"
