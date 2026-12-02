#!/bin/sh
# Compatibility entry point for the everyday installer.
set -eu
exec "$(dirname "$0")/install-local.sh" "$@"
