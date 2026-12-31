"""Check the staged source tree with Python 3.10+ before committing."""
from hashlib import sha256
from pathlib import PurePosixPath
import re
import subprocess
import sys


# Only the two reviewed Inter subsets may be non-text. A font update needs review.
FONTS = {
    "xfield_mcp/family/assets/inter-cyrillic-wght-normal.woff2": "62cc01daef72c3ea76a258445368d2f4ab8d05a91f91c53fd12f7c42e3325942",
    "xfield_mcp/family/assets/inter-latin-wght-normal.woff2": "f052ee44c3728dfd23aba8a4567150bc314d23903026fbb6ad089422c2df56af",
}


def git(*args):
    return subprocess.check_output(["git", *args])


def check():
    errors = []
    patterns = {
        "user home": rb"(?i)(?:[a-z]:[\\/]+users|/home|/users)[\\/]+[^/\\\s]+[\\/]",
        "key": rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        "token": rb"(?:github_pat_|gh[pousr]_|sk-(?:proj-)?)[a-zA-Z0-9_-]{24,}",
        "embedded media": rb"(?i)data:(?:image|audio|video)/[\w.+-]+;base64,[a-z0-9+/]{256}",
    }
    for item in git("ls-files", "--stage", "-z").split(b"\0"):
        if not item:
            continue
        meta, raw = item.split(b"\t", 1)
        mode, oid, stage = meta.decode().split()
        path = PurePosixPath(raw.decode())
        if mode not in ("100644", "100755") or stage != "0":
            errors.append((path, "unexpected mode or unmerged file"))
            continue
        if path.as_posix() in FONTS:
            if sha256(git("cat-file", "blob", oid)).hexdigest() != FONTS[path.as_posix()]:
                errors.append((path, "unexpected font checksum"))
            continue
        if (path.suffix.lower() not in {".py", ".mjs", ".js", ".ts", ".jsx", ".tsx", ".css",
                                        ".html", ".json", ".md", ".yml", ".yaml", ".ps1", ".toml", ".txt"}
                and path.name not in {"LICENSE", ".gitignore", ".gitattributes"}):
            errors.append((path, "unexpected file type"))
        if any(p.lower() in {"node_modules", ".venv", "dist", ".local", ".env", "build",
                             "coverage", "private", "artifacts", ".codex", ".amp"} or
               p.lower().startswith(".env.") for p in path.parts):
            errors.append((path, "local or generated file"))
        data = git("cat-file", "blob", oid)
        try:
            data.decode()
        except UnicodeDecodeError:
            errors.append((path, "invalid UTF-8"))
        if b"\0" in data or len(data) > 512 * 1024:
            errors.append((path, "binary or oversized file"))
        for reason, pattern in patterns.items():
            if re.search(pattern, data):
                errors.append((path, reason))
    for path, reason in errors:
        print(f"{path}: {reason}", file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(check())
