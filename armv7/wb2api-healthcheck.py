#!/usr/bin/env python3
"""Treat an empty upstream account pool as ready when its health body identifies it."""
import sys
import urllib.error
import urllib.request

try:
    response = urllib.request.urlopen('http://127.0.0.1:7863/healthz', timeout=4)
    body = response.read()
    healthy = b'service' in body
except urllib.error.HTTPError as exc:
    body = exc.read()
    healthy = exc.code == 503 and b'service' in body
except Exception:
    healthy = False

sys.exit(0 if healthy else 1)
