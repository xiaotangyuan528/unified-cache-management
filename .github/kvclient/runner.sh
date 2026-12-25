#!/usr/bin/env bash
# Run from GITHUB_WORKSPACE. Control files and product inputs are separate read-only mounts.
set -euo pipefail
case "$1" in
prepare)
test "$(uname -m)" = aarch64
test "$(git -C sdk rev-parse HEAD)" = "$(jq -r .source_sha <<<"$SPEC")"
test -z "$(git -C sdk status --porcelain)"
mkdir -p out audit
# Public 910B host userspace only. Never link against a simulator or toolchain stub.
curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 3 --max-time 300 \
  --max-filesize 121000000 -o hdk.run \
  'https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/Ascend%20HDK/Ascend%20HDK%2025.5.1/Ascend-hdk-910b-npu-driver_25.5.1_linux-aarch64.run'
python3 -I - <<'HDK' | tee audit/host-hal.txt
import hashlib, io, tarfile
from pathlib import Path

data = Path("hdk.run").read_bytes()
if hashlib.sha256(data).hexdigest() != "1573563e63cb893cf3049ae31259eb8d6c31ec859be82c3c4a9c5846eea372b5":
    raise SystemExit("Unexpected Ascend 910B ARM64 HDK 25.5.1 digest")
# Read one regular file from the pinned gzip payload. Do not run the
# installer, install a kernel module or expose the unpacked driver tree.
with tarfile.open(fileobj=io.BytesIO(data[data.index(b"\x1f\x8b\x08"):]), mode="r:gz") as hdk:
    member = hdk.getmember("./driver/lib64/driver/libascend_hal.so")
    if not member.isfile() or member.size != 1861224:
        raise SystemExit("Unexpected host HAL entry")
    hal = hdk.extractfile(member).read()
if hashlib.sha256(hal).hexdigest() != "e84b2bf240bfab3412193bcdf7415b2eb8cf64a2fdca52a2ab0ff7f587a538c9":
    raise SystemExit("Host HAL digest mismatch")
Path("host-hal").mkdir()
Path("host-hal/libascend_hal.so").write_bytes(hal)
print("A2_HOST_HAL", "HDK 25.5.1", hashlib.sha256(hal).hexdigest())
HDK
df -h .
docker pull --platform linux/arm64 "$CANN_IMAGE"
test "$(docker image inspect --format '{{.Architecture}}' "$CANN_IMAGE")" = arm64
echo "SOURCE_DATE_EPOCH=$(git -C sdk log -1 --format=%ct)" >>"$GITHUB_ENV"
;;
build)
docker run --rm -i --platform linux/arm64 --entrypoint /bin/bash \
  --mount "type=bind,src=$PWD/host-hal,dst=/opt/host-hal,readonly" \
  --mount "type=bind,src=$PWD/control/.github/kvclient,dst=/control,readonly" \
  --mount "type=bind,src=$PWD/sdk,dst=/src,readonly" \
  --mount "type=bind,src=$PWD/out,dst=/out" \
  --mount "type=bind,src=$PWD/audit,dst=/audit" \
  -e SOURCE_DATE_EPOCH -e SPEC -e KVCLIENT_SIZING_CLI "$CANN_IMAGE" /control/build.sh
;;
verify)
docker run --rm -i --platform linux/arm64 --entrypoint /bin/bash \
  --mount "type=bind,src=$PWD/host-hal,dst=/opt/host-hal,readonly" \
  --mount "type=bind,src=$PWD/control/.github/kvclient,dst=/control,readonly" \
  --mount "type=bind,src=$PWD/out,dst=/out,readonly" \
  -e SPEC "$CANN_IMAGE" -s <<'VERIFY' | tee install.log
set -euo pipefail
cd "$(mktemp -d)"
unset PYTHONPATH LD_PRELOAD
export LD_LIBRARY_PATH="/opt/host-hal${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
echo 'e84b2bf240bfab3412193bcdf7415b2eb8cf64a2fdca52a2ab0ff7f587a538c9  /opt/host-hal/libascend_hal.so' | sha256sum -c -
python3.12 -I -m venv /tmp/check
py=/tmp/check/bin/python
"$py" -I -m pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: /out/*.whl
"$py" -I -m pip check
"$py" -I /control/verify_install.py
VERIFY
;;
*) echo "Expected prepare, build or verify" >&2; exit 2 ;;
esac
