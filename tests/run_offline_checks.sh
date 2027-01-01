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
