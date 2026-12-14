#!/usr/bin/env bash
set -Eeuo pipefail
export PYTHONDONTWRITEBYTECODE=1

command -v python3 >/dev/null 2>&1 || { printf 'Python 3.11+ is required.\n' >&2; exit 127; }
python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'
SCRIPT_ROOT=""
if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
  SCRIPT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
fi
_non_interactive=0
for _arg in "$@"; do
  if [[ "${_arg}" == "--non-interactive" ]]; then
    _non_interactive=1
    break
  fi
done
if [[ -n "${SCRIPT_ROOT}" ]]; then
  for candidate in \
    "${SCRIPT_ROOT}/packaging/coragent_packaging/installer/installer.py" \
    "${SCRIPT_ROOT}/libexec/maintenance/packaging/coragent_packaging/installer/installer.py" \
    "${SCRIPT_ROOT}/runtimes/maintenance/packaging/coragent_packaging/installer/installer.py"; do
    if [[ -f "${candidate}" ]]; then
      if [[ "${_non_interactive}" -eq 0 && ! -t 0 ]] && { true </dev/tty; } 2>/dev/null; then
        exec python3 -B "${candidate}" install "$@" </dev/tty
      fi
      exec python3 -B "${candidate}" install "$@"
    fi
  done
fi

# Standalone recovery: obtain the dispatcher when the local installation is missing.
command -v git >/dev/null 2>&1 || { printf 'Git is required for recovery.\n' >&2; exit 127; }
bootstrap_root="$(mktemp -d "${TMPDIR:-/tmp}/coragent-bootstrap.XXXXXX")"
trap 'rm -rf -- "${bootstrap_root}"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
git clone --quiet --depth 1 --no-checkout -- "${CORAGENT_INSTALL_REPO:-https://github.com/iawnix/coragent.git}" "${bootstrap_root}/source"
git -C "${bootstrap_root}/source" fetch --quiet --depth 1 origin "${CORAGENT_INSTALL_REF:-main}"
git -C "${bootstrap_root}/source" checkout --quiet --detach FETCH_HEAD
if [[ "${_non_interactive}" -eq 0 && ! -t 0 ]] && { true </dev/tty; } 2>/dev/null; then
  python3 -B "${bootstrap_root}/source/packaging/coragent_packaging/installer/installer.py" install "$@" </dev/tty
else
  python3 -B "${bootstrap_root}/source/packaging/coragent_packaging/installer/installer.py" install "$@"
fi
