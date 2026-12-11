#!/usr/bin/env python3
"""Codex's adapter. Codex runs this for each hook event that integrations/codex-hooks.json names, sending the event as
JSON on stdin and reading the reply from stdout. Codex's hooks speak the engine's protocol as it stands, so this hands
the event unchanged to the project's daemon, which answers it, through engine/client.py, which loads nothing else.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import os
import sys

ENGINE = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "engine")

if __name__ == "__main__":
    assert os.path.isfile(os.path.join(ENGINE, "client.py")), f"no engine at {ENGINE}; install the plugin with its engine directory"
    # The client lives beside the engine, so its directory goes on the path before it loads.
    sys.path.insert(0, ENGINE)
    import client
    assert client.DAEMON.startswith(ENGINE), f"loaded the client from {client.__file__}, not from {ENGINE}"
    client.main()
