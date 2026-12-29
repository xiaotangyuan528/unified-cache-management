#!/usr/bin/env bash
# No CI credentials are passed to either container.
set -euo pipefail
control="$PWD/control/.github/kvclient"
arch=$(jq -er .architecture <<<"$SPEC")
export UCM_BUILD_CPU_ARCH="$arch" ABI="$(jq -er .python_abi <<<"$SPEC")"
export KIND="$(jq -er .build_type <<<"$SPEC")" TARGET_RUNTIME="$(jq -er .runtime <<<"$SPEC")"
export CUDA_TARGET="$(jq -r '.cuda // ""' <<<"$SPEC")"
case "$arch" in
  arm64) machine=aarch64; hdk_arch=aarch64
    hdk=1573563e63cb893cf3049ae31259eb8d6c31ec859be82c3c4a9c5846eea372b5
    export HAL_DIGEST=e84b2bf240bfab3412193bcdf7415b2eb8cf64a2fdca52a2ab0ff7f587a538c9 ;;
  amd64) machine=x86_64; hdk_arch=x86-64
    hdk=f64012342cdf72d44f527efdef1304af41aedc73b202bf0d91243d21765555f7
    export HAL_DIGEST=c8465ee9e89b9d397c21f04c87effb62902d798b8a8a109e95054a9d45f5f1ba ;;
  *) exit 1 ;;
esac
test "$(uname -m)" = "$machine"
test "${IMAGE#*@}" = "$(jq -er .builder_digest <<<"$SPEC")"
test "${IMAGE#*@}" = "$(jq -er .runtime_digest <<<"$SPEC")"
test "$(git -C sdk rev-parse HEAD)" = "$(jq -er .source_sha <<<"$SPEC")"
test -z "$(git -C sdk status --porcelain)"
export SOURCE_DATE_EPOCH="$(git -C sdk log -1 --format=%ct)"
args=(--rm --platform "linux/$arch" --entrypoint /bin/bash
      --mount "type=bind,src=$control,dst=/control,readonly"
      -e SPEC -e ABI -e TARGET_RUNTIME -e CUDA_TARGET -e UCM_BUILD_CPU_ARCH -e KIND)
if [[ "$TARGET_RUNTIME" == ascend* ]]; then
  if [[ "$1" = build ]]; then
    mkdir host-hal
    # Extract just the verified host userspace dependency. Do not run the installer.
    curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 3 --max-time 300 \
      --max-filesize 121000000 -o hdk.run \
      "https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/Ascend%20HDK/Ascend%20HDK%2025.5.1/Ascend-hdk-910b-npu-driver_25.5.1_linux-$hdk_arch.run"
    printf '%s  hdk.run\n' "$hdk" | sha256sum -c -
    python3 -I - <<'HDK' | tee audit/host-hal.txt
import hashlib, io, os, struct, tarfile
from pathlib import Path

data = Path("hdk.run").read_bytes()
with tarfile.open(fileobj=io.BytesIO(data[data.index(b"\x1f\x8b\x08"):]),mode="r:gz") as package:
    member = package.getmember("./driver/lib64/driver/libascend_hal.so")
    if not member.isfile() or not 0 < member.size < 3000000:
        raise SystemExit("Unexpected HAL member")
    lib = package.extractfile(member).read()
arch = os.environ["UCM_BUILD_CPU_ARCH"]
if struct.unpack("<HH",lib[16:20]) != (3,{"amd64":62,"arm64":183}[arch]):
    raise SystemExit("Wrong HAL architecture")
if hashlib.sha256(lib).hexdigest() != os.environ["HAL_DIGEST"]:
    raise SystemExit("HAL digest mismatch")
Path("host-hal/libascend_hal.so").write_bytes(lib)
print("Host validation only", arch, "910B HDK 25.5.1", os.environ["HAL_DIGEST"])
HDK
  fi
  args+=(-e HAL_DIGEST --mount "type=bind,src=$PWD/host-hal,dst=/opt/host-hal,readonly")
fi
if [[ "$1" = build ]]; then
  df -h .
  docker pull --platform "linux/$arch" "$IMAGE"
  test "$(docker image inspect --format '{{.Architecture}}' "$IMAGE")" = "$arch"
  docker run "${args[@]}" -e SOURCE_DATE_EPOCH \
    --mount "type=bind,src=$PWD/sdk,dst=/src,readonly" \
    --mount "type=bind,src=$PWD/out,dst=/out" \
    --mount "type=bind,src=$PWD/audit,dst=/audit" "$IMAGE" /control/native.sh build
else
  test "$1" = verify
  docker run "${args[@]}" --mount "type=bind,src=$PWD/out,dst=/out,readonly" \
    "$IMAGE" /control/native.sh verify | tee install.log
fi
