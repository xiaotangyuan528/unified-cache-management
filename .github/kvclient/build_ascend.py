"""Package a fresh Ascend FAKE candidate without changing UCM's build options."""
import copy
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from elftools.elf.elffile import ELFFile
from wheel.wheelfile import WheelFile

ABI = "cp312-cp312-linux_aarch64"
PACKAGE = "uc_manager_kvclient_fake"
LIBS = ("libkv_client.so", "libkv_transport.so", "libkv_metrics.so")
CONSUMERS = ("libasustore.so", "libkv_metrics_ucm_adapter.so")
DEST = "ucm/store/asu/"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def baseline(tmp):
    """Use the same SDK checkout for the UCM adapter and the standalone client."""
    target = tmp / "base"
    subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--wheel",
                    "--outdir", str(target)], check=True)
    wheel, = target.glob(f"uc_manager-*-{ABI}.whl")
    print("UCM_BASE", wheel.name, sha(wheel), flush=True)
    return wheel


def standalone(tmp):
    # Use the clean standalone CMake defaults from kv_semantics/kv_test/build.sh.
    # Check the resulting library in check_abi instead of changing UCM or the SDK.
    build = tmp / "kv-build"
    stage = tmp / "kv-stage"
    require(not build.exists(), "Standalone KV Client requires a fresh CMake build directory")
    subprocess.run([
        "cmake", "-S", "kv_semantics", "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
        "-DRUNTIME_ENVIRONMENT=ascend", "-DBUILD_UNIT_TESTS=OFF", "-DDOWNLOAD_DEPENDENCE=ON",
        "-DBUILD_KV_CLIENT_PROVIDER_FAKE=ON", "-DBUILD_KV_CLIENT_PROVIDER_AICPU=OFF",
        "-DBUILD_KV_CLIENT_PROVIDER_AIV=OFF",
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


def symbols(data):
    elf = ELFFile(io.BytesIO(data))
    require(elf.header.e_machine == "EM_AARCH64" and elf.header.e_type == "ET_DYN"
            and elf.elfclass == 64 and elf.little_endian, "Expected an ARM64 shared library")
    defined, imported = set(), set()
    for s in elf.get_section_by_name(".dynsym").iter_symbols():
        if not s.name or s.entry.st_info.bind == "STB_LOCAL":
            continue
        if s.entry.st_shndx == "SHN_UNDEF":
            imported.add(s.name)
        elif s.entry.st_other.visibility in ("STV_DEFAULT", "STV_PROTECTED"):
            defined.add(s.name)
    return defined, imported


def check_abi(src, libs):
    previous = set().union(*(symbols(src.read(DEST + n))[0] for n in LIBS))
    required = set().union(*(symbols(src.read(DEST + n))[1] for n in CONSUMERS)) & previous
    actual = {n: symbols(libs[DEST + n]) for n in LIBS}
    missing = required - set().union(*(defined for defined, _ in actual.values()))
    require(required and not missing, f"Check UCM consumer ABI, missing symbols: {sorted(missing)}")
    imports = actual["libkv_transport.so"][1]
    require("aclrtHostRegister" in imports and "aclrtHostRegisterV2" not in imports,
            "Unexpected KV Client host registration ABI. Check standalone CMake defaults and A5 compatibility")
    print("KV_CLIENT_ABI", len(required), "imports checked, aclrtHostRegister", flush=True)


def metadata(value, base_version, version):
    header, sep, body = value.partition(b"\n\n")
    for field, old, new in (("Name", "uc-manager", PACKAGE.replace("_", "-")),
                            ("Version", base_version, version)):
        expected = f"{field}: {old}".encode()
        require(header.splitlines().count(expected) == 1, "Unexpected base " + field)
        header = re.sub(rb"(?m)^" + re.escape(expected) + rb"$", f"{field}: {new}".encode(), header)
    return header + sep + body


def assemble(base, folder, out, version):
    require(re.fullmatch(r"\d+\.\d+\.\d+rc\d+", version), "Invalid RC")
    match = re.fullmatch(r"uc_manager-([^-]+)-" + ABI + r"\.whl", base.name)
    require(match, "Expected a UCM base Wheel")
    base_version = match[1]
    old, new = "uc_manager-" + base_version, PACKAGE + "-" + version
    libs = {DEST + name: (folder / name).read_bytes() for name in LIBS}
    wheel = out / f"{new}-{ABI}.whl"
    expected = {}
    with WheelFile(str(base)) as src, WheelFile(str(wheel), "w") as dst:
        names = set(src.namelist())
        require(len(names) == len(src.namelist()) and set(libs) <= names, "Invalid base libraries")
        require({old + ".dist-info/" + n for n in ("METADATA", "RECORD", "WHEEL")} <= names,
                "Unexpected base metadata")
        check_abi(src, libs)
        for entry in src.infolist():
            name = entry.filename
            if name == old + ".dist-info/RECORD":
                continue
            value = src.read(name)
            if name == old + ".dist-info/METADATA":
                value = metadata(value, base_version, version)
            info = copy.copy(entry)
            if name.startswith((old + ".dist-info/", old + ".data/")):
                info.filename = new + name[len(old):]
            require(info.filename not in expected, "Duplicate output member")
            content = libs.get(name, value)
            expected[info.filename] = hashlib.sha256(content).hexdigest()
            dst.writestr(info, content)
    with WheelFile(str(wheel)) as check:
        require(set(check.namelist()) == set(expected) | {new + ".dist-info/RECORD"}, "Invalid output")
        for name, digest in expected.items():
            require(hashlib.sha256(check.read(name)).hexdigest() == digest, "Content mismatch: " + name)
    return wheel


def main(version, source):
    require(re.fullmatch(r"\d+\.\d+\.\d+rc\d+", version) and re.fullmatch(r"[a-f0-9]{40}", source),
            "Expected a candidate version and a pinned SDK commit")
    out = Path("/out")
    out.mkdir()
    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        wheel = assemble(baseline(tmp), standalone(tmp), out, version)
    checksum = sha(wheel)
    manifest = {
        "distribution": PACKAGE.replace("_", "-"), "version": version,
        "runtime": "ascend", "backend": "FAKE", "platform": "linux_aarch64",
        "source_sha": source, "filename": wheel.name, "sha256": checksum,
    }
    (out / "wheel-result.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (out / "SHA256SUMS").write_text(f"{checksum}  {wheel.name}\n", encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
