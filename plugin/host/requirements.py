"""What the plugin needs besides Python: the packages `requirements.txt` names, each pure Python and imported straight
from the archive it is published in. A machine with Python isn't sure to have pip, a venv or a compiler.
"""

import hashlib
import os
import re
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

NAMED = Path(__file__).parent.parent / "requirements.txt"
_LINE = re.compile(r"(?P<name>\S+) @ (?P<url>\S+\.zip)#subdirectory=(?P<within>[^&\s]+)&sha256=(?P<sha256>\w+)")


def provide(data: Path) -> None:
    """Make every requirement importable, fetching into ``data`` those it doesn't hold yet."""
    for line in NAMED.read_text().splitlines():
        needed = _LINE.fullmatch(line)
        held = data / f"{needed['name']}-{hashlib.sha256(needed['url'].encode()).hexdigest()[:12]}.zip"
        if not held.exists():
            _fetch(needed["url"], needed["sha256"], held)
        with zipfile.ZipFile(held) as archive:
            top = archive.namelist()[0].split("/")[0]
        sys.path.append(f"{held}/{top}/{needed['within']}")


def _fetch(url: str, sha256: str, to: Path) -> None:
    # A session's hook, tools and listener all start at once and may each fetch it, so it is put in place whole.
    with tempfile.NamedTemporaryFile(dir=to.parent, delete=False) as part:
        with urllib.request.urlopen(url, timeout=20) as response:
            fetched = response.read()
        if hashlib.sha256(fetched).hexdigest() != sha256:
            os.unlink(part.name)
            raise OSError(f"{url} isn't what it was when this version of the plugin was made")
        part.write(fetched)
    os.replace(part.name, to)
