"""Structured JSON logging (BRIEF §13)."""
import json

from orbitedge.common.log import Logger


def test_log_emits_json_line(capsys):
    lg = Logger("oe-x")
    lg.info("hello", foo=1, bar="baz")
    out = capsys.readouterr().out.strip()
    rec = json.loads(out)
    assert rec["component"] == "oe-x"
    assert rec["event"] == "hello"
    assert rec["level"] == "info"
    assert rec["foo"] == 1
    assert rec["bar"] == "baz"
    assert rec["ts_mission"] is None
    assert isinstance(rec["ts_wall"], int)


def test_log_mission_time(capsys):
    lg = Logger("oe-x")
    lg.set_mission_time(999)
    lg.warn("tick")
    rec = json.loads(capsys.readouterr().out.strip())
    assert rec["ts_mission"] == 999
    assert rec["level"] == "warn"
