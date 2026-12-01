import os

from jkl.collector import ingest_capture, read_capture
from jkl.db import connect
from jkl.replay import ReplayData, view_at
from jkl.timeutil import iso_to_us

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


_OPEN = []


def close_all():
    while _OPEN:
        _OPEN.pop().close()


def load(name):
    conn = connect(":memory:")
    _OPEN.append(conn)
    ingest_capture(conn, read_capture(os.path.join(FIX, f"{name}.jsonl")), note=name)
    return conn


def at(conn, iso, prev_iso=None, source="orderbook"):
    data = ReplayData(conn, source)
    return view_at(data, iso_to_us(iso), iso_to_us(prev_iso) if prev_iso else -1)


def us(iso):
    return iso_to_us(iso)
