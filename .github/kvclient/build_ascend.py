"""Build only KV Client from an official SDK and assemble the independent A5 candidate."""
import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from wheel.wheelfile import WheelFile

BASE_VERSION = "0.1.0rc11"
SDK_COMMIT = "9ab97778d52d349bc8d257a4ab346fe7ebd91959"
BASE_SHA256 = "90daae9eaad0558bf8db25e22806d9f9fde9da95ae900d6976ffe10f82bd81f8"
RELEASE = "https://github.com/xiaotangyuan528/unified-cache-management/releases/download/"
ABI = "cp312-cp312-linux_aarch64"
PACKAGE = "uc_manager_kvclient_fake"
LIBS = ("libkv_client.so", "libkv_transport.so", "libkv_metrics.so")
DEST = "ucm/store/asu/"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def standalone(tmp):
    # Use the same source root and providers as kv_semantics/kv_test/build.sh.
    # The SDK libraries are the only build targets needed by the Wheel.
    build = tmp / "build"
    stage = tmp / "stage"
    subprocess.run([
        "cmake", "-S", "kv_semantics", "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
        "-DRUNTIME_ENVIRONMENT=ascend", "-DBUILD_UNIT_TESTS=OFF", "-DDOWNLOAD_DEPENDENCE=ON",
        "-DBUILD_KV_CLIENT_PROVIDER_FAKE=ON", "-DBUILD_KV_CLIENT_PROVIDER_AICPU=OFF",
        "-DBUILD_KV_CLIENT_PROVIDER_AIV=OFF", "-DASCEND_SUPPORTS_REGISTER_PIN:BOOL=OFF",
        "-DCMAKE_INSTALL_LIBDIR=lib",
    ], check=True)
    subprocess.run(["cmake", "--build", str(build), "--parallel", "8", "--target",
                    "kv_transport", "kv_client"], check=True)
    subprocess.run(["cmake", "--install", str(build), "--prefix", str(stage),
                    "--component", "ucm"], check=True)
    folder = stage / "lib"
    for name in LIBS:
        path = folder / name
        dynamic = subprocess.check_output(["readelf", "-d", str(path)], text=True)
        require("[$ORIGIN]" in dynamic, f"{name}: unexpected runtime library path")
        print("KV_CLIENT_LIBRARY", name, sha(path), flush=True)
    return folder


def assemble(base, folder, out, version):
    require(sha(base) == BASE_SHA256, "Unapproved base Wheel")
    require(re.fullmatch(r"\d+\.\d+\.\d+rc\d+", version) and version != BASE_VERSION, "Invalid RC")
    libs = {DEST + k: (folder / k).read_bytes() for k in LIBS}
    for name, data in libs.items():
        require(data[:6] == b"\x7fELF\x02\x01" and data[18:20] == b"\xb7\x00", name + ": expected ARM64")
    transport = libs[DEST + "libkv_transport.so"]
    require(b"\0aclrtHostRegister\0" in transport and b"\0aclrtHostRegisterV2\0" not in transport,
            "Expected the standalone host registration interface")
    wheel = out / f"{PACKAGE}-{version}-{ABI}.whl"
    old, new = (f"{PACKAGE}-{v}.dist-info/" for v in (BASE_VERSION, version))
    expected = {}
    with WheelFile(str(base)) as src, WheelFile(str(wheel), "w") as dst:
        require(set(libs) <= set(src.namelist()), "Base Wheel lacks ASU support")
        for entry in src.infolist():
            name = entry.filename
            if name == old + "RECORD":
                continue
            value = src.read(name)
            if name == old + "METADATA":
                marker = ("Version: " + BASE_VERSION + "\n").encode()
                require(value.count(marker) == 1, "Base version mismatch")
                value = value.replace(marker, ("Version: " + version + "\n").encode())
            new_name = name.replace(old, new, 1) if name.startswith(old) else name
            info = copy.copy(entry)
            info.filename = new_name
            content = libs.get(name, value)
            expected[new_name] = hashlib.sha256(content).hexdigest()
            dst.writestr(info, content)
    with WheelFile(str(wheel)) as check:
        require(set(check.namelist()) == set(expected) | {new + "RECORD"}, "Unexpected output files")
        for name, digest in expected.items():
            require(hashlib.sha256(check.read(name)).hexdigest() == digest, "Content mismatch: " + name)
    return wheel


def main(version, source):
    require(source == SDK_COMMIT, "This candidate requires the pinned SDK of the base Wheel")
    out = Path("/out")
    out.mkdir()
    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        base = tmp / f"{PACKAGE}-{BASE_VERSION}-{ABI}.whl"
        url = f"{RELEASE}kvclient-ascend-{BASE_VERSION}/{base.name}"
        subprocess.run(["curl", "-q", "-fsSL", "--retry", "3", "--max-time", "180", "--proto", "=https",
                        "--proto-redir", "=https", "-o", str(base), url], check=True)
        require(sha(base) == BASE_SHA256, "Unexpected base Wheel checksum")
        wheel = assemble(base, standalone(tmp), out, version)
    checksum = sha(wheel)
    manifest = {
        "distribution": "uc-manager-kvclient-fake", "version": version,
        "runtime": "ascend", "backend": "FAKE", "platform": "linux_aarch64",
        "source_sha": source, "filename": wheel.name, "sha256": checksum,
    }
    (out / "wheel-result.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (out / "SHA256SUMS").write_text(f"{checksum}  {wheel.name}\n", encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
