"""Copy an installer from a directory explicitly granted to this app by fnOS."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat

LIMIT = 512 * 1024 * 1024


def granted_roots(aliases=None):
    roots = []
    for variable in ("TRIM_DATA_SHARE_PATHS", "TRIM_DATA_ACCESSIBLE_PATHS"):
        for value in os.environ.get(variable, "").split(":"):
            if value and Path(value).is_absolute():
                original = Path(value)
                path = original.resolve()
                if path.is_dir():
                    if path not in roots:
                        roots.append(path)
                    if aliases is not None and original != path:
                        aliases.setdefault(path, set()).add(original)
    return roots


ROOT_ALIASES = {}
ROOTS = granted_roots(ROOT_ALIASES)


def parts(path):
    if not isinstance(path, str) or len(path) > 4096:
        raise ValueError("文件路径无效")
    names = path.split("/") if path else []
    if any(name in ("", ".", "..") or "\x00" in name for name in names):
        raise ValueError("文件路径无效")
    return names


@contextmanager
def directory(root, names):
    if not isinstance(root, str) or root not in {str(i) for i in range(len(ROOTS))}:
        raise ValueError("请选择已授权的文件夹")
    # fd-relative traversal needs search permission, not directory listing.
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in (*ROOTS[int(root)].parts[1:], *names):
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)



def inspect_absolute(path):
    """Resolve a pasted absolute path only inside an explicitly granted root."""
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 4096:
        raise ValueError("请输入 NAS 上安装包的完整路径")
    names = parts(path[1:])
    if not names or not names[-1].lower().endswith(".deb"):
        raise ValueError("请选择 .deb 安装包")
    for index, root in sorted(enumerate(ROOTS), key=lambda pair: -len(pair[1].parts)):
        # The picker can return the platform's original spelling of a granted
        # path. Only match aliases actually provided by fnOS, and only while
        # they still resolve to the original grant. Descendants remain nofollow.
        candidates = [root]
        for alias in ROOT_ALIASES.get(root, ()):
            try:
                if alias.resolve(strict=True) == root:
                    candidates.append(alias)
            except (OSError, RuntimeError):
                continue
        prefixes = [list(candidate.parts[1:]) for candidate in candidates]
        matched = [prefix for prefix in prefixes if names[:len(prefix)] == prefix and len(names) > len(prefix)]
        if not matched:
            continue
        relative = names[len(max(matched, key=len)):]
        with directory(str(index), relative[:-1]) as folder:
            info = os.stat(relative[-1], dir_fd=folder, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
                raise ValueError("请选择 512 MiB 以内的普通 .deb 文件")
        return dict(root=str(index), path="/".join(relative), name=relative[-1], size=info.st_size)
    raise ValueError("此路径不在 QQ 已授权的目录内")


def copy_archive(root, path, destination):
    names = parts(path)
    if not names or not names[-1].lower().endswith(".deb"):
        raise ValueError("请选择 .deb 安装包")
    with directory(root, names[:-1]) as folder:
        fd = os.open(names[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
                raise ValueError("请选择 512 MiB 以内的 .deb 文件")
            remaining = info.st_size
            with destination.open("wb") as out:
                while remaining:
                    chunk = src.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError("文件已更改，请重新选择")
                    out.write(chunk)
                    remaining -= len(chunk)
                if src.read(1):
                    raise ValueError("文件已更改，请重新选择")
