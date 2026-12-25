#!/usr/bin/env bash
set -euo pipefail
umask 022
echo 'e84b2bf240bfab3412193bcdf7415b2eb8cf64a2fdca52a2ab0ff7f587a538c9  /opt/host-hal/libascend_hal.so' | sha256sum -c -
export LD_LIBRARY_PATH="/opt/host-hal${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
cd "$(mktemp -d)"
cp -a --no-preserve=ownership /src/. .
export PLATFORM=ascend UCM_BUILD_CPU_ARCH=arm64 UCM_MAJOR_VERSION=1 BUILD_UCM_ASU=1
export BUILD_KV_CLIENT_PROVIDER_AICPU=0 BUILD_KV_CLIENT_PROVIDER_AIV=0
# The joint v1 build only accepts generic ascend. Keep UCM trans unchanged.
# The project hook runs once after all subdirectories have defined their targets.
if [[ "$(python3.12 -I -c 'import json,os; print(json.loads(os.environ["SPEC"])["chip"])')" == A5 ]]; then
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
  echo "A5 functional target: generic ascend, UCM PIN on, KV Client PIN off. Build/load only: CANN 9.1.0 / 910B, no device."
fi
export ENABLE_SPARSE=false UCM_ENABLE_MINDIE=0 ENABLE_GDR=0
export CMAKE_GENERATOR="Unix Makefiles" VERBOSE=1
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_BREAK_SYSTEM_PACKAGES=1
python3.12 -m pip install --no-cache-dir --only-binary=:all: -r requirements-build.txt pyelftools==0.32
python3.12 .github/release/check-builder-cann.py verify --expected 9.1.0
# The pinned image has both GCC 14.2.1 and 11.5.0. GCC 14 fails on
# the upstream router.cc under Release -O3 -Werror. Keep all warnings.
export CC=/usr/bin/gcc CXX=/usr/bin/g++
export PATH="$(python3.12 -c 'import sysconfig; print(sysconfig.get_path("scripts"))'):$PATH"
{
  python3.12 -V
  cmake --version
  "$CC" --version
  "$CXX" --version
  "$CXX" -dumpmachine
} | tee /audit/toolchain.txt
test "$("$CXX" -dumpfullversion -dumpversion)" = 11.5.0
test "$("$CXX" -dumpmachine | cut -d- -f1)" = aarch64
if ! python3.12 -m build --no-isolation --wheel --outdir /tmp/raw > /audit/build.log 2>&1; then
  grep -m 10 -E 'error:|CMake Error|fatal:|^ERROR|ld: |undefined reference|not found|Error [1-9]' /audit/build.log || true
  for f in CMakeCache.txt compile_commands.json install_manifest_ucm.txt; do
    for path in build/temp.*/v1/"$f"; do
      if test -f "$path"; then cp "$path" /audit/; fi
    done
  done
  tail -n 50 /audit/build.log
  exit 1
fi
# Check actual resolution separately from the final install in the next container.
ldd "$ASCEND_HOME_PATH/lib64/libascendcl.so" | tee /audit/cann-host-ldd.txt
grep -F 'libascend_hal.so => /opt/host-hal/libascend_hal.so ' /audit/cann-host-ldd.txt
if grep -E 'not found|/(stub|devlib|simulator)/|/lib64/device/' /audit/cann-host-ldd.txt; then
  exit 1
fi
python3.12 -I /control/package_wheel.py
python3.12 -m auditwheel show /out/*.whl 2>&1 | tee /audit/auditwheel.txt
