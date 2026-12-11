#!/usr/bin/env bash
# audit-stage-root.sh -- audit a model repository for assumptions that sibling
# nodes share DEST_ROOT (/mnt/share/ci_tests) across hosts before migrating a
# pool's stage_root to local NVMe (/var/lib/lite-actions/runs).
set -euo pipefail
unset CDPATH

TARGET="${1:-.}"
[[ -d "$TARGET" ]] || { echo "error: directory not found: $TARGET" >&2; exit 2; }

PATTERNS=(
    '/mnt/share/ci_tests'
    '\.\./node[0-9]'
    'node[0-9]+/output'
    'node[0-9]+/repo'
    'DEST_ROOT'
)

FOUND=0
for pat in "${PATTERNS[@]}"; do
    if grep -rnE --exclude-dir=.git --exclude-dir=__pycache__ "$pat" "$TARGET"; then
        FOUND=1
    fi
done

if [[ "$FOUND" -eq 1 ]]; then
    echo "AUDIT_FOUND_MATCHES: review cross-node shared-stage assumptions above before switching stage_root" >&2
    exit 1
fi
echo "AUDIT_CLEAN: no cross-node shared DEST_ROOT references found in $TARGET"
