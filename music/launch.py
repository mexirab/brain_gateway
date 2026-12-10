"""Start ACE-Step's Gradio UI with its REST API on, the key read from the environment.

systemd loads ACESTEP_API_KEY from /etc/acestep.env (root-only, mode 600). Passing it
as --api-key in ExecStart would put it in /proc/<pid>/cmdline, which every local user
can read; here it is appended to sys.argv inside the process instead
(/proc/<pid>/environ is readable by labadmin and root only).

Refuses to start without a key of at least 32 characters: the API would otherwise
answer anyone on the tailnet.
"""

import os
import runpy
import sys

key = os.environ.pop("ACESTEP_API_KEY", "").strip()
if len(key) < 32:
    sys.exit("ACESTEP_API_KEY is missing or shorter than 32 characters; not starting the API without a key.")
sys.argv = ["acestep", *sys.argv[1:], "--enable-api", "--api-key", key]
del key
runpy.run_module("acestep.acestep_v15_pipeline", run_name="__main__", alter_sys=True)
