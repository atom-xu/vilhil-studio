#!/usr/bin/env bash
# Studio production uses PM2 + standalone; see docs/STUDIO-RELEASE-LIFECYCLE.md.
set -euo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$script_dir/deploy/studio-lifecycle.py" "$@"
