"""Finder tags and comments, so that Spotlight finds photos without any other app."""
import plistlib, subprocess

TAGS = "com.apple.metadata:_kMDItemUserTags"
COMMENT = "com.apple.metadata:kMDItemFinderComment"
MAX_COMMENT = 700


def _write(path, name, value):
    data = plistlib.dumps(value, fmt=plistlib.FMT_BINARY).hex()
    return subprocess.run(["/usr/bin/xattr", "-wx", name, data, str(path)], capture_output=True).returncode == 0


def label(path, tags, comment=""):
    """Метки и комментарий файла. Содержимое файла не меняется."""
    ok = _write(path, TAGS, [f"{t}\n0" for t in tags])
    if comment:
        ok = _write(path, COMMENT, " ".join(comment.split())[:MAX_COMMENT]) and ok
    return ok


def clear(path):
    for name in (TAGS, COMMENT):
        subprocess.run(["/usr/bin/xattr", "-d", name, str(path)], capture_output=True)
