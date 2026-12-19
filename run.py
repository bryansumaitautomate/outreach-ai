#!/usr/bin/env python3
"""Start the Outreach local server (loopback only).

Usage:
    python3 run.py            # serve on 127.0.0.1:8765
    OUTREACH_PORT=9000 python3 run.py
"""
from outreach.server import main

if __name__ == "__main__":
    main()
