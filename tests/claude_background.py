"""Stands in for the `claude` command as far as sessions in the background go, as a trial of 2.1.353 has it: it chooses a
session's id, says the short form of it, and copies a session that is running rather than resume it. A test runs the session itself.
"""

import json
import os
import sys
import uuid
from pathlib import Path

known = Path(os.environ["TEST_SESSIONS"])
sessions, asked = json.loads(known.read_text()), sys.argv[1:]
if asked[0] == "agents":
    print(json.dumps([s for s in sessions if s["sessionId"]]))
    sys.exit()
if known.with_suffix(".broken").exists():
    sys.exit("it can't be started")
assert asked[0] == "--bg"
session = asked[asked.index("--resume") + 1] if "--resume" in asked else str(uuid.uuid4())
sessions.append({"id": session[:8], "sessionId": session, "asked": asked, "in": os.getcwd()})
known.write_text(json.dumps(sessions))
print(f"backgrounded · {session[:8]}\n  claude agents             list sessions")
