import io
import json

import gorde.core.logging as glog


def test_json_shape_and_bound_context() -> None:
    buf = io.StringIO()
    glog.configure(log_format="json", level="debug", stream=buf)
    try:
        lg = glog.Logger().bind(job="nightly", run_id="abc")
        lg.warn("lock held", reason="lock_held", pid=42)
        record = json.loads(buf.getvalue())
        assert record["level"] == "warn"
        assert record["message"] == "lock held"
        assert record["job"] == "nightly"
        assert record["run_id"] == "abc"
        assert record["data"] == {"reason": "lock_held", "pid": 42}
        assert "ts" in record
    finally:
        glog.configure(log_format="json", level="debug")


def test_error_serialized_with_stack_and_level_filter() -> None:
    buf = io.StringIO()
    glog.configure(log_format="json", level="warn", stream=buf)
    try:
        lg = glog.Logger()
        lg.info("hidden")
        try:
            raise ValueError("bad")
        except ValueError as e:
            lg.error("failed", error=e)
        lines = buf.getvalue().splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["data"]["error"]["name"] == "ValueError"
        assert "Traceback" in rec["data"]["error"]["stack"]
    finally:
        glog.configure(log_format="json", level="debug")


def test_human_renderer() -> None:
    buf = io.StringIO()
    glog.configure(log_format="human", level="info", stream=buf)
    try:
        glog.Logger({"job": "j"}).info("snapshot created", snapshot="abcd1234")
        out = buf.getvalue()
        assert "INFO  snapshot created [job=j] snapshot=abcd1234" in out
    finally:
        glog.configure(log_format="json", level="debug")
