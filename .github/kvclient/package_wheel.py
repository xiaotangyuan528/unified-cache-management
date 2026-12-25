"""Read the live CMake tree, exclude only the known CLI and assemble a single Wheel."""

import copy
import hashlib
import io
import json
import os
import re
import shutil
import stat
from pathlib import Path, PurePosixPath

from elftools.elf.elffile import ELFFile
from wheel.wheelfile import WheelFile


def check(ok, message):
    if not ok:
        raise SystemExit(message)
    print("OK", message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


spec = json.loads(os.environ["SPEC"])
kv_pin = spec["chip"] == "A2"
check(
    kv_pin
    or (
        spec["chip"] == "A5"
        and spec.get("kv_client_register_pin") is False
        and spec.get("ucm_register_pin") is True
    ),
    "target and host registration mode agree",
)
libs = (
    "libkv_client.so",
    "libkv_transport.so",
    "libkv_metrics.so",
    "libasustore.so",
    "libkv_metrics_ucm_adapter.so",
)
audit = Path("/audit")
trees = list(Path("build").glob("temp.*/v*/CMakeCache.txt"))
check(len(trees) == 1 and trees[0].parent.name == "v1", "one CMake v1 build tree")
tree = trees[0].parent
for evidence in ("CMakeCache.txt", "compile_commands.json", "install_manifest_ucm.txt"):
    shutil.copyfile(tree / evidence, audit / evidence)
cache = dict(re.findall(r"^(\w+):\w+=(.*)$", trees[0].read_text(), re.M))
for k, v in dict(
    UCM_MAJOR_VERSION="",
    RUNTIME_ENVIRONMENT="ascend",
    BUILD_UCM_ASU="ON",
    BUILD_UNIT_TESTS="OFF",
    BUILD_KV_CLIENT_PROVIDER_FAKE="ON",
    BUILD_KV_CLIENT_PROVIDER_AICPU="OFF",
    BUILD_KV_CLIENT_PROVIDER_AIV="OFF",
    ASCEND_SUPPORTS_REGISTER_PIN="ON",
).items():
    check(cache.get(k) == v, f"{k}={v}, observed {cache.get(k)!r}")
if not kv_pin:
    check(
        cache.get("KV_CLIENT_SUPPORTS_REGISTER_PIN") == "OFF",
        "KV_CLIENT_SUPPORTS_REGISTER_PIN=OFF",
    )
log = (audit / "build.log").read_text(errors="replace").splitlines()
install = (tree / "install_manifest_ucm.txt").read_text().splitlines()
check(not any(p.endswith("/kv-test") for p in install), "no kv-test in CMake install")
# Upstream #2026 installs an offline sizing executable alongside the five runtime libraries.
sizing = os.environ["KVCLIENT_SIZING_CLI"]
check(sizing == "ucm/store/asu/kv_ns_size_tool", "only reviewed CLI may be omitted")
staged = [p for p in install if Path(p).name == "kv_ns_size_tool"]
check(
    len(staged) <= 1 and all(p.endswith("/" + sizing) for p in staged),
    "sizing CLI install path",
)
links = [line for line in log if " -shared " in line and " -o " in line]
for lib in libs:
    matches = [
        line
        for line in links
        if re.search(r" -o (?:\S*/)?" + re.escape(lib) + r"(?:\s|$)", line)
    ]
    check(len(matches) == 1, f"{lib} link_count={len(matches)} (expected 1)")
    check(
        sum(p.endswith("/ucm/store/asu/" + lib) for p in install) == 1,
        f"{lib} installed once",
    )
    check(
        "libumc.a" not in matches[0] and "libhccp_kv_over_roce" not in matches[0],
        f"{lib} public inputs",
    )
commands = json.loads((tree / "compile_commands.json").read_text())
kv_sources = [
    Path(c["file"]).resolve()
    for c in commands
    if "CMakeFiles/kv_client.dir/" in c["command"]
]
check(
    kv_sources and len(kv_sources) == len(set(kv_sources)),
    "unique KV Client compilation units",
)
router = Path("kv_semantics/src/client/router/router.cc").resolve()
router_cmds = [c["command"] for c in commands if Path(c["file"]).resolve() == router]
check(len(router_cmds) == 1, "router.cc compiled once")
argv = router_cmds[0].split()
check(
    argv[0] == "/usr/bin/g++"
    and "-Werror" in argv
    and "-Wall" in argv
    and [a for a in argv if re.fullmatch(r"-O[0-3sg]", a)][-1:] == ["-O3"],
    "router.cc uses the pinned system GCC with upstream Release warnings and optimization",
)
for directory in ("kv_semantics/src/common/runtime/ascend", "ucm/shared/trans/ascend"):
    pin = kv_pin if directory.startswith("kv_semantics/") else True
    src = Path(directory, "ascend_buffer.cc").resolve()
    cc = [c["command"] for c in commands if Path(c["file"]).resolve() == src]
    check(len(cc) == 1, f"{src} compiled once")
    flags = [
        arg for arg in cc[0].split() if arg.startswith("-DASCEND_SUPPORTS_REGISTER_PIN")
    ]
    check(
        flags == (["-DASCEND_SUPPORTS_REGISTER_PIN=1"] if pin else []),
        f"{src} PIN={pin}",
    )
    expected_mode = (
        "ACL_HOST_REG_MAPPED | ACL_HOST_REG_PINNED"
        if pin
        else "ACL_HOST_REGISTER_MAPPED"
    )
    check(expected_mode in src.read_text(), expected_mode)
transport = [
    item["command"]
    for item in commands
    if "CMakeFiles/kv_transport.dir/" in item["command"]
]
check(
    transport and all("-DUCM_ASU_ENABLE_FAKE_PROVIDER=1" in c for c in transport),
    "FAKE transport",
)
check(
    not any(re.search(r"UCM_ASU_ENABLE_(?!FAKE)\w+_PROVIDER", c) for c in transport),
    "no extra provider",
)

# Re-identify metadata and omit only the offline SDK CLI. Never replace an upstream library.
(raw,) = Path("/tmp/raw").glob("*.whl")
(ucm_version,) = re.findall(
    r"^UCM_VERSION=(\S+)$", Path("version.ini").read_text(), re.M
)
old = "uc_manager-" + ucm_version
new = spec["distribution"].replace("-", "_") + "-" + spec["version"]
abi = "-cp312-cp312-linux_aarch64.whl"
check(raw.name == old + abi, f"source wheel {raw.name}")
dest = Path("/out", new + abi)
expected = {}
native_files = {}
omitted = False
extra_ucm = (
    set()
    if kv_pin
    else {
        "ucm/store/cache/libcachestore.so",
        "ucm/store/delegator/libdelegator_store.so",
    }
)
with WheelFile(str(raw)) as source, WheelFile(str(dest), "w") as output:
    for member in source.infolist():
        path = member.filename
        if member.is_dir() or path == old + ".dist-info/RECORD":
            continue
        if (
            stat.S_ISLNK(member.external_attr >> 16)
            or not path
            or path.startswith("/")
            or "\\" in path
            or ".." in path.split("/")
            or str(PurePosixPath(path)) != path
            or path.endswith((".a", ".o", ".p12", ".key"))
            or "libhccp_kv_over_roce" in path
            or "libumc." in path
        ):
            raise SystemExit("Forbidden wheel entry: " + path)
        content = source.read(member)
        if (
            sha(content)
            == "e84b2bf240bfab3412193bcdf7415b2eb8cf64a2fdca52a2ab0ff7f587a538c9"
        ):
            raise SystemExit("Host HAL cannot be distributed inside the Wheel")
        if PurePosixPath(path).name == "kv_ns_size_tool":
            check(
                path == sizing and staged and not omitted, "unique upstream sizing CLI"
            )
            executable = ELFFile(io.BytesIO(content))
            check(
                executable["e_machine"] == "EM_AARCH64"
                and executable.elfclass == 64
                and (
                    executable["e_type"] == "ET_EXEC"
                    or (
                        executable["e_type"] == "ET_DYN"
                        and any(
                            s["p_type"] == "PT_INTERP"
                            for s in executable.iter_segments()
                        )
                    )
                ),
                "ARM64 sizing executable",
            )
            print("Omitting offline CLI", path, sha(content))
            omitted = True
            continue
        if path.startswith((old + ".dist-info/", old + ".data/")):
            path = new + path[len(old) :]
        if path == new + ".dist-info/METADATA":
            head, sep, body = content.partition(b"\n\n")
            check(
                bool(sep)
                and b"Name: uc-manager" in head.splitlines()
                and f"Version: {ucm_version}".encode() in head.splitlines(),
                "upstream METADATA",
            )
            for key, value in (
                ("Name", spec["distribution"]),
                ("Version", spec["version"]),
            ):
                head, count = re.subn(
                    rb"^" + key.encode() + rb": [^\n]*$",
                    f"{key}: {value}".encode(),
                    head,
                    flags=re.M,
                )
                check(count == 1, f"unique {key}")
            content = head + sep + body
        if PurePosixPath(path).name == "kv-test" or PurePosixPath(path).name.startswith(
            "libascend_hal.so"
        ):
            raise SystemExit("Device CLI or hardware driver in Wheel: " + path)
        if path in expected:
            raise SystemExit("Duplicate wheel entry: " + path)
        if content.startswith(b"\x7fELF") or path.endswith(".so"):
            elf = ELFFile(io.BytesIO(content))
            check(
                elf["e_machine"] == "EM_AARCH64"
                and elf.elfclass == 64
                and elf["e_type"] == "ET_DYN",
                path + " ARM64 ELF",
            )
            tags = list(elf.get_section_by_name(".dynamic").iter_tags())
            needed = [t.needed for t in tags if t.entry.d_tag == "DT_NEEDED"]
            rpaths = [
                getattr(t, "runpath", getattr(t, "rpath", ""))
                for t in tags
                if t.entry.d_tag in ("DT_RPATH", "DT_RUNPATH")
            ]
            native_files[path] = dict(sha256=sha(content), needed=needed, rpaths=rpaths)
            print("NEEDED", needed, "RPATH", rpaths)
            if any(
                "/" in n or "hccp_kv_over_roce" in n or n.startswith("libumc.")
                for n in needed
            ):
                raise SystemExit("Disallowed dependency: " + path)
            if PurePosixPath(path).name in libs:
                check(
                    all(
                        d == "$ORIGIN" or d.startswith("$ORIGIN/")
                        for p in rpaths
                        for d in p.split(":")
                    ),
                    "relative ASU library search path",
                )
            kv_transport = path.endswith("/libkv_transport.so")
            ucm_module = (
                path.startswith("ucm/shared/trans/ucmtrans.") or path in extra_ucm
            )
            if kv_transport or ucm_module:
                pin = kv_pin if kv_transport else True
                symbols = {
                    s.name
                    for s in elf.get_section_by_name(".dynsym").iter_symbols()
                    if s["st_shndx"] == "SHN_UNDEF"
                }
                if not kv_pin:
                    forbidden = "aclrtHostRegister" if pin else "aclrtHostRegisterV2"
                    check(forbidden not in symbols, f"{path} has no {forbidden} import")
                required = (
                    ("aclrtHostRegisterV2", "aclrtHostGetDevicePointer")
                    if pin
                    else ("aclrtHostRegister",)
                )
                for symbol in (*required, "aclrtHostUnregister"):
                    check(symbol in symbols, f"{path} uses {symbol}")
        expected[path] = sha(content)
        entry = copy.copy(member)
        entry.filename = path
        output.writestr(entry, content)

with WheelFile(str(dest)) as result:
    check(
        omitted == bool(staged) and sizing not in result.namelist(),
        "sizing CLI excluded",
    )
    check(
        set(result.namelist()) == set(expected) | {new + ".dist-info/RECORD"},
        "wheel members",
    )
    info = new + ".dist-info/"
    check(
        info + "METADATA" in expected and info + "WHEEL" in expected,
        "Wheel metadata present",
    )
    header = result.read(info + "WHEEL").splitlines()
    check(
        b"Root-Is-Purelib: false" in header
        and [v for v in header if v.startswith(b"Tag:")]
        == [b"Tag: cp312-cp312-linux_aarch64"],
        "Wheel metadata matches the requested ABI and platform",
    )
    check(
        any(
            k.startswith("ucm/shared/trans/ucmtrans.") and k.endswith(".so")
            for k in expected
        ),
        "UCM transfer extension",
    )
    check(extra_ucm.issubset(expected), "UCM registration libraries")
    check(
        all(sha(result.read(k)) == v for k, v in expected.items()),
        "payload hashes and RECORD",
    )
    for lib in libs:
        check(
            [p for p in expected if PurePosixPath(p).name == lib]
            == ["ucm/store/asu/" + lib],
            "single copy of " + lib,
        )
# Every packaged ELF must belong to the current v1 CMake install.
for path in native_files:
    check(
        path.startswith("ucm/") and sum(p.endswith("/" + path) for p in install) == 1,
        "untracked or duplicate native file: " + path,
    )
(audit / "native-files.json").write_text(
    json.dumps(native_files, sort_keys=True, indent=2) + "\n"
)
spec.update(ucm_version=ucm_version, filename=dest.name, sha256=sha(dest.read_bytes()))
dest.with_name("wheel-result.json").write_text(json.dumps(spec, indent=2) + "\n")
dest.with_name("SHA256SUMS").write_bytes(
    (spec["sha256"] + "  " + dest.name + "\n").encode()
)
