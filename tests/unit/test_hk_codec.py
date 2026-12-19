"""HK emitter/sink round-trip over a real loopback UDP socket (BRIEF §6.12)."""
import pytest

from orbitedge.common.hk import HkEmitter, HkSink, parse_endpoint


def test_parse_endpoint_ok():
    assert parse_endpoint("127.0.0.1:52001") == ("127.0.0.1", 52001)
    assert parse_endpoint("localhost:9") == ("localhost", 9)


def test_parse_endpoint_bad():
    for bad in ("no-colon", ":5", "host:", ""):
        with pytest.raises(ValueError):
            parse_endpoint(bad)


def test_hk_roundtrip():
    sink = HkSink("127.0.0.1:0")  # ephemeral port
    try:
        emitter = HkEmitter("oe-test", f"127.0.0.1:{sink.port}")
        try:
            assert emitter.send("IMAGING", 7, ts_mission_ns=123, fields={"q": 3})
            frame = sink.recv(timeout=2.0)
        finally:
            emitter.close()
    finally:
        pass

    assert frame is not None
    assert frame["component"] == "oe-test"
    assert frame["mode"] == "IMAGING"
    assert frame["heartbeat"] == 7
    assert frame["ts_mission_ns"] == 123
    assert frame["fields"]["q"] == 3
    assert isinstance(frame["ts_wall_ns"], int)
    assert isinstance(frame["pid"], int)
    sink.close()


def test_hk_mission_time_null():
    sink = HkSink("127.0.0.1:0")
    emitter = HkEmitter("oe-test", f"127.0.0.1:{sink.port}")
    assert emitter.send("IDLE", 0)
    frame = sink.recv(timeout=2.0)
    assert frame is not None
    assert frame["ts_mission_ns"] is None
    emitter.close()
    sink.close()
