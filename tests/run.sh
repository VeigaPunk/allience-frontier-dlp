#!/usr/bin/env bash
# Run the afd test suite from the repository root.
# Hermetic by default: live tests only run when AFD_LIVE=1 is set explicitly.
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/.." && pwd)
python=${PYTHON:-python3}

cd -- "$root"
exec "$python" -m unittest discover -s tests -t . "$@"
