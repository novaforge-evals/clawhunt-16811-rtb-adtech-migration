#!/usr/bin/env bash
# Harbor convention alias for tests/verifier.sh
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$SCRIPT_DIR/verifier.sh" "$@"
