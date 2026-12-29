"""Match RECORD to files. auditwheel also emits empty parent directory entries."""

import stat
from pathlib import PurePosixPath


def file_names(archive):
    files, dirs = set(), set()
    for entry in archive.infolist():
        name = entry.filename
        path = PurePosixPath(name)
        directory = entry.is_dir()
        mode = stat.S_IFMT(entry.external_attr >> 16)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or ":" in name
            or name != path.as_posix() + ("/" if directory else "")
            or mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
            or name in files
            or name in dirs
            or (directory and (entry.file_size or entry.CRC))
        ):
            raise ValueError("Forbidden or duplicate Wheel member: " + name)
        (dirs if directory else files).add(name)
    parents = {str(p) + "/" for f in files for p in PurePosixPath(f).parents if p.parts}
    if not dirs <= parents or any(d[:-1] in files for d in parents):
        raise ValueError("Unexpected or conflicting Wheel directory")
    return files
