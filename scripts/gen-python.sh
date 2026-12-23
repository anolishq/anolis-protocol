#!/usr/bin/env bash
# Generate gen/python, which the wheel packages: the buf-generated *_pb2.py
# modules, the package __init__.py files, and the protocol_pb2 re-export shim.
# CI, the release workflow and a checkout install all run this one script, so
# the shim's module list comes from proto/ and cannot drift (#82).
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.."
# Only ever delete gen/python in this repo's root.
if [[ ! -f buf.gen.yaml || ! -d proto/anolis/deviceprovider/v1 ]]; then
    echo "gen-python.sh: $(pwd) is not the anolis-protocol root; nothing removed" >&2
    exit 1
fi

# From empty: a module left from a deleted or renamed .proto would otherwise
# ship in the wheel. gen/python is generated and gitignored.
rm -rf gen/python
buf generate

pkg=gen/python/anolis/deviceprovider/v1
mkdir -p "${pkg}"
touch gen/python/anolis/__init__.py gen/python/anolis/deviceprovider/__init__.py "${pkg}/__init__.py"

{
    printf '"""Compatibility shim: re-exports all ADPP v1 generated classes.\n\n'
    printf 'Import as: import protocol_pb2 as protocol\n"""\n'
    for proto in proto/anolis/deviceprovider/v1/*.proto; do
        printf 'from anolis.deviceprovider.v1.%s_pb2 import *\n' "$(basename "${proto}" .proto)"
    done
} > gen/python/protocol_pb2.py
