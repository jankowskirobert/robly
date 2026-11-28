#!/usr/bin/env bash
# Launch robly. First run downloads Python 3.11 + nassl automatically (~40 MB),
# every run after that is instant. No system Python or python3-tk needed.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
cd "$(dirname "$0")"
exec uv run app.py "$@"
