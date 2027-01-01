#!/usr/bin/env bash
# Invoked in two distinct containers, using a read-only source and control mount.
set -euo pipefail
umask 022
unset PYTHONPATH LD_PRELOAD
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_BREAK_SYSTEM_PACKAGES=1
export PLATFORM="$TARGET_RUNTIME" UCM_MAJOR_VERSION=1 BUILD_UCM_ASU=1
export BUILD_KV_CLIENT_PROVIDER_AICPU=0 BUILD_KV_CLIENT_PROVIDER_AIV=0
export ENABLE_SPARSE=false UCM_ENABLE_MINDIE=0 ENABLE_GDR=0
export CMAKE_GENERATOR="Unix Makefiles" VERBOSE=1
export CMAKE_BUILD_PARALLEL_LEVEL=2
if [[ "$PLATFORM" == ascend* ]]; then
  py=python3.12
  printf '%s  /opt/host-hal/libascend_hal.so\n' "$HAL_DIGEST" | sha256sum -c -
  export LD_LIBRARY_PATH="/opt/host-hal${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
else
  test "$PLATFORM" = cuda
  py="/opt/python/$ABI-$ABI/bin/python"
  export PATH="/usr/local/cuda/bin:$PATH"
  export LD_LIBRARY_PATH="/usr/local/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  nvcc --version | grep -F "release $CUDA_TARGET,"
fi
test "$("$py" -I -c 'import sys; print(f"cp{sys.version_info.major}{sys.version_info.minor}")')" = "$ABI"

if [[ "$1" = verify ]]; then
  cd "$(mktemp -d)"
wheels=(/out/*.whl)
test "${#wheels[@]}" -eq 1
"$py" -I - "${wheels[0]}" <<'CHECK_WHEEL'
import hashlib, json, sys
from pathlib import Path

wheel = Path(sys.argv[1])
result = json.loads(wheel.with_name("wheel-result.json").read_bytes())
if wheel.is_symlink() or wheel.name != result["filename"]:
    raise SystemExit("Unexpected Wheel filename before installation")
with wheel.open("rb") as source:
    if hashlib.file_digest(source, "sha256").hexdigest() != result["sha256"]:
        raise SystemExit("Wheel SHA256 mismatch before installation")
CHECK_WHEEL
"$py" -I -m venv /tmp/check
py=/tmp/check/bin/python
"$py" -I -m pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: "${wheels[0]}"
"$py" -I -m pip check
  "$py" -I /control/verify_install.py
  exit
fi

test "$1" = build
mkdir /tmp/kv-build
cd /tmp/kv-build
cp -a --no-preserve=ownership /src/. .
if [[ "$KIND" != pr ]]; then
  "$py" -I /control/prepare_runtime.py
fi
if [[ "$PLATFORM" == ascend || "$PLATFORM" == ascend-a5 ]]; then
  # Only kv_buffer_runtime changes host registration. UCM keeps its default.
  pin_dir="$(mktemp -d)"
  printf '%s\n' 'set(CMAKE_PROJECT_unified-cache-management_INCLUDE "${CMAKE_CURRENT_LIST_DIR}/kv-pin.cmake")' > "$pin_dir/toolchain.cmake"
  cat > "$pin_dir/kv-pin.cmake" <<'CMAKE'
option(KV_CLIENT_SUPPORTS_REGISTER_PIN "Use pinned host registration in KV Client" OFF)
function(kvclient_configure_pin)
  get_property(defs TARGET kv_buffer_runtime PROPERTY COMPILE_DEFINITIONS)
  list(REMOVE_ITEM defs "ASCEND_SUPPORTS_REGISTER_PIN=1")
  if(KV_CLIENT_SUPPORTS_REGISTER_PIN)
    list(APPEND defs "ASCEND_SUPPORTS_REGISTER_PIN=1")
  endif()
  set_property(TARGET kv_buffer_runtime PROPERTY COMPILE_DEFINITIONS "${defs}")
endfunction()
cmake_language(DEFER CALL kvclient_configure_pin)
CMAKE
  export CMAKE_TOOLCHAIN_FILE="$pin_dir/toolchain.cmake"
fi

"$py" -m pip install --no-cache-dir --only-binary=:all: -r requirements-build.txt pyelftools==0.32
export PATH="$("$py" -c 'import sysconfig; print(sysconfig.get_path("scripts"))'):$PATH"
if [[ "$PLATFORM" == ascend* ]]; then
  "$py" .github/release/check-builder-cann.py verify --expected 9.1.0
  export CC=/usr/bin/gcc CXX=/usr/bin/g++
  test "$("$CXX" -dumpfullversion -dumpversion)" = 11.5.0
  # Use UCM's original AlmaLinux 9 x86-64 baseline check.
  if [[ "$UCM_BUILD_CPU_ARCH" == amd64 ]]; then
    mkdir /tmp/ucm-crt
    for crt in crt1.o Scrt1.o; do
      "$py" .github/release/ucm_release/crt.py "$("$CXX" -print-file-name="$crt")" "/tmp/ucm-crt/$crt"
      test "$("$CXX" -B/tmp/ucm-crt/ -print-file-name="$crt")" = "/tmp/ucm-crt/$crt"
    done
    export CXXFLAGS="${CXXFLAGS:-} -march=x86-64 -mtune=generic"
    export LDFLAGS="-B/tmp/ucm-crt/ ${LDFLAGS:-}"
  fi
else
  export CC="$(command -v gcc)" CXX="$(command -v g++)"
fi
{ "$py" -V; cmake --version; "$CXX" --version; "$CXX" -dumpmachine; } | tee /audit/toolchain.txt
test "$("$CXX" -dumpmachine | cut -d- -f1)" = "$(uname -m)"
if ! "$py" -m build --no-isolation --wheel --outdir /tmp/raw > /audit/build.log 2>&1; then
  grep -m 10 -E 'error:|CMake Error|fatal:|^ERROR|ld: |undefined reference|not found|Error [1-9]' /audit/build.log || true
  for f in CMakeCache.txt compile_commands.json install_manifest_ucm.txt; do
    for path in build/temp.*/v1/"$f"; do
      if test -f "$path"; then cp "$path" /audit/; fi
    done
  done
  tail -n 50 /audit/build.log
  exit 1
fi
if [[ "$PLATFORM" == ascend* ]]; then
# Check actual resolution separately from the final install in the next container.
ldd "$ASCEND_HOME_PATH/lib64/libascendcl.so" | tee /audit/cann-host-ldd.txt
grep -F 'libascend_hal.so => /opt/host-hal/libascend_hal.so ' /audit/cann-host-ldd.txt
if grep -E 'not found|/(stub|devlib|simulator)/|/lib64/device/' /audit/cann-host-ldd.txt; then
  exit 1
fi
fi
"$py" -I /control/package_wheel.py
