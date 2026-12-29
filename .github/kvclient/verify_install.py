import csv
import ctypes
import hashlib
import importlib.metadata as metadata
import json
import os
import platform
import subprocess
import sys
import zipfile
from base64 import urlsafe_b64encode
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wheel_members import file_names


def check(ok, reason):
    if not ok:
        raise SystemExit(reason)


spec = json.loads(os.environ["SPEC"])
arch = {"arm64": "aarch64", "amd64": "x86_64"}[spec["architecture"]]
check(
    platform.machine() == arch
    and f"cp{sys.version_info.major}{sys.version_info.minor}" == spec["python_abi"],
    "Unexpected runtime",
)
actual = json.loads(Path("/out/wheel-result.json").read_text())
check(all(actual.get(k) == v for k, v in spec.items()), "Manifest identity changed")
dist = metadata.distribution(spec["distribution"])
check(
    dist.metadata["Name"] == spec["distribution"] and dist.version == spec["version"],
    "Bad METADATA",
)
(wheel,) = Path("/out").glob("*.whl")
with zipfile.ZipFile(wheel) as z:
    names = file_names(z)
    (record,) = [f for f in names if f.endswith(".dist-info/RECORD")]
    rows = list(csv.reader(z.read(record).decode().splitlines()))
    check(
        not any(Path(row[0]).name in {"kv_ns_size_tool", "kv-test"} for row in rows),
        "Unexpected CLI in final RECORD",
    )
    check(
        len(rows) == len(names) and {r[0] for r in rows} == names,
        "RECORD membership mismatch",
    )
    for path, digest, size in rows:
        if path == record:
            check(not digest and not size, "RECORD self-entry")
            continue
        b = z.read(path)
        h = urlsafe_b64encode(hashlib.sha256(b).digest()).rstrip(b"=").decode()
        check(digest == "sha256=" + h and str(len(b)) == size, "Bad RECORD: " + path)
        if path.endswith(".so") or path == "bin/drampool":
            check(
                dist.locate_file(path).read_bytes() == b,
                "Installed ELF differs: " + path,
            )

import ucm

# Same prerequisite as UCM's pipeline connector. No external store or NPU required.
from ucm.shared.metrics import ucmmetrics

package = Path(ucm.__file__).resolve().parent
check(
    package == dist.locate_file("ucm").resolve() and package.is_relative_to(sys.prefix),
    "ucm was not loaded from this venv",
)
metrics = package / "shared/metrics/libmetrics.so"
store = package / "store/asu"
for tool in ("kv_ns_size_tool", "kv-test"):
    check(not os.path.lexists(store / tool), "Unexpected installed CLI: " + tool)
names = (
    "libasustore.so",
    "libkv_client.so",
    "libkv_transport.so",
    "libkv_metrics.so",
    "libkv_metrics_ucm_adapter.so",
)
handles = []
for name in names:
    lib = store / name
    deps = subprocess.check_output(
        ["ldd", str(lib)],
        env=dict(os.environ, LD_PRELOAD=str(metrics)),
        text=True,
        stderr=subprocess.STDOUT,
    )
    print(name, deps)
    check(
        "not found" not in deps
        and not any(
            x in deps for x in ("/stub/", "/devlib/", "/simulator/", "/lib64/device/")
        ),
        "Unresolved or stub dependency",
    )
    handles.append(ctypes.CDLL(str(lib), mode=os.RTLD_NOW | os.RTLD_LOCAL))
mapped = {
    Path(line.split()[-1]).resolve()
    for line in Path("/proc/self/maps").read_text().splitlines()
    if "/" in line
}
if spec["runtime"].startswith("ascend"):
    hal = Path("/opt/host-hal/libascend_hal.so")
    check(
        {p for p in mapped if p.name == hal.name} == {hal},
        "Unexpected or missing host HAL",
    )
    check(
        hashlib.sha256(hal.read_bytes()).hexdigest() == os.environ["HAL_DIGEST"],
        "Host HAL digest",
    )
    print("HOST_HAL_MAPPED", hal, os.environ["HAL_DIGEST"])
else:
    runtime = {p for p in mapped if p.name.startswith("libcudart.so.13")}
    check(
        len(runtime) == 1 and "/stub" not in str(next(iter(runtime))),
        "Unexpected CUDA runtime",
    )
    print("CUDA_RUNTIME_MAPPED", runtime)
for lib in [metrics, *(store / n for n in names)]:
    check(
        {p for p in mapped if p.name == lib.name} == {lib.resolve()},
        "Wrong mapping: " + lib.name,
    )
    print("LOADED", lib)
print("INSTALL_OK", dist.metadata["Name"], dist.version, package)
