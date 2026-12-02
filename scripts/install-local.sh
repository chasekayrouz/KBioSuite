#!/bin/sh
# Install the everyday suite from clean local main and clean linked worktrees.
# Lock the source and destination. Build isolated committed source, verify all five signed
# apps and smoke disposable copies before exchanging the suite under ~/Applications.
# Keep one verified previous ZIP and a receipt beside the installation. Only the verified
# default destination qualifies for export. Alternate paths must also be under Applications.
set -eu
exec /usr/bin/python3 -IB "$(dirname "$0")/install_local.py" "$@"
