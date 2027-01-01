#!/bin/bash
# Only source and test inputs enter this disposable container. No host mounts or SSH.
set -euo pipefail
cd "$(dirname "$0")/.."
COPYFILE_DISABLE=1 tar -cf - car/install.sh mac/*.py mac/*.sh mac/app/RootSSH/main.swift \
  mac/lvm/*.sh win/*.cs win/scripts/*.py win/scripts/*.sh win/scripts/lvm/*.sh \
  tests/*.py tests/allplay_fixture.sh reapply_all.sh |
  docker run --pull=never --rm -i --network none --platform linux/amd64 \
    --tmpfs /home:noexec --workdir /case "${OFFLINE_IMAGE:-local/allplay-tesla:native}" \
    sh -ec 'tar xf -
      export HOME=/tmp/test-home
      python3 -B -m unittest discover -s tests -p test_000_transport_guard.py
      python3 -B tests/offline_checks.py'

# Optional cross-repo integration. Never run supplied binaries on the host.
if [ "$#" -eq 0 ]; then
  echo "Cross-repo checks skipped: supply a full tar.gz and mock-updater."
  exit 0
fi
[ "$#" -eq 2 ] && [ -f "$1" ] && [ -f "$1.sha256" ] && [ -f "$2" ] && [ "$(basename "$2")" = mock-updater ] ||
  { echo "Expected full archive with sibling .sha256 and mock-updater" >&2; exit 2; }
archive_dir=$(cd "$(dirname "$1")" && pwd)
mock_dir=$(cd "$(dirname "$2")" && pwd)
for backend in mac win/scripts; do
  COPYFILE_DISABLE=1 tar -cf - "$backend"/*.py tests/offline_allplay_package.py tests/test_000_transport_guard.py \
    -C "$archive_dir" "$(basename "$1")" "$(basename "$1").sha256" -C "$mock_dir" mock-updater |
    docker run --pull=never --rm -i --network none --platform linux/amd64 \
      --tmpfs /home:noexec --workdir /case -e PYTHONPATH="$backend" "${OFFLINE_IMAGE:-local/allplay-tesla:native}" \
      sh -ec 'tar xf -; HOME=/tmp/test-home python3 -Bu tests/offline_allplay_package.py'
done
