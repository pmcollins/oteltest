from __future__ import annotations

import json
import logging
import os
import pickle
import runpy
import sys
from pathlib import Path
from textwrap import dedent
from typing import Mapping, Optional, Sequence
from unittest import mock

import pytest
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord
from opentelemetry.proto.metrics.v1.metrics_pb2 import Metric
from opentelemetry.proto.trace.v1.trace_pb2 import Span

from oteltest import OtelTest, telemetry
from oteltest.private import (
    Venv,
    get_next_json_file,
    has_opamp_callback,
    is_test_class,
    load_oteltest_class_for_script,
    run_one_test,
    run_python_script,
    save_telemetry_json,
)
from oteltest.sink import _is_json_content_type, _parse_request
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from oteltest.telemetry import (
    Telemetry,
    count_logs,
    extract_leaves,
    get_attribute,
    get_logs,
    get_metrics,
    get_spans,
    has_log_attribute,
)

# fixtures


@pytest.fixture
def metrics_and_traces_telemetry_fixture() -> Telemetry:
    return load_fixture("metrics_and_traces.pkl")


@pytest.fixture
def logs_telemetry_fixture() -> Telemetry:
    return load_fixture("telemetry_w_logs.pkl")


@pytest.fixture
def client_server_fixture() -> Telemetry:
    return load_fixture("client_server.pkl")


@pytest.fixture
def post_data_fixture():
    return load_fixture("post_data.pkl")


@pytest.fixture
def logs_fixture():
    return load_fixture("logs.pkl")


# tests


def test_get_next_json_file(tmp_path):
    module_name = "my_module_name"
    path_to_dir = str(tmp_path)

    next_file = get_next_json_file(path_to_dir, module_name)
    assert next_file == "my_module_name.0.json"

    save_telemetry_json(path_to_dir, next_file, "")

    next_file = get_next_json_file(path_to_dir, module_name)
    assert next_file == "my_module_name.1.json"

    save_telemetry_json(path_to_dir, next_file, "[1]")

    next_file = get_next_json_file(path_to_dir, module_name)
    assert next_file == "my_module_name.2.json"


def test_is_test_class():
    class K:
        pass

    class MyImpl(OtelTest):
        def requirements(self) -> Sequence[str]:
            pass

        def wrapper_command(self) -> str:
            pass

        def on_start(self) -> Optional[float]:
            pass

        def on_stop(self, tel: Telemetry, stdout: str, stderr: str, returncode: int) -> None:
            pass

        def is_http(self) -> bool:
            pass

    class MyOtelTest:
        pass

    assert not is_test_class(K)
    assert is_test_class(MyImpl)
    assert is_test_class(MyOtelTest)
    assert MyImpl().environment_variables() == {}


def test_has_opamp_callback():
    class NoOpAMPTest(OtelTest):
        def environment_variables(self):
            return {}

        def requirements(self):
            return []

        def wrapper_command(self):
            return ""

        def is_http(self):
            return False

        def on_start(self):
            return None

        def on_stop(self, tel, stdout, stderr, returncode):
            pass

    class OpAMPTest(NoOpAMPTest):
        def on_opamp(
            self, effective_config, remote_config_status, remote_config_error
        ):
            return None

    class InheritedOpAMPTest(OpAMPTest):
        pass

    class NonCallableOpAMPTest(NoOpAMPTest):
        on_opamp = None

    class NameOnlyOtelTest:
        def on_opamp(
            self, effective_config, remote_config_status, remote_config_error
        ):
            return None

    class NameOnlyWithoutCallbackOtelTest:
        pass

    assert not has_opamp_callback(NoOpAMPTest())
    assert has_opamp_callback(OpAMPTest())
    assert has_opamp_callback(InheritedOpAMPTest())
    assert not has_opamp_callback(NonCallableOpAMPTest())
    assert has_opamp_callback(NameOnlyOtelTest())
    assert not has_opamp_callback(NameOnlyWithoutCallbackOtelTest())


def test_load_test_class_for_script():
    path = os.path.join(fixtures_dir, "script.py")
    klass = load_oteltest_class_for_script("script", path, logging.getLogger())
    assert klass is not None


@pytest.mark.parametrize(
    ("first_test_passes", "use_directory", "expected_exit_code"),
    [(False, False, 1), (False, True, 1), (True, False, 0)],
)
def test_cli_reports_assertion_failures_after_running_all_scripts(
    tmp_path, monkeypatch, caplog, first_test_passes, use_directory, expected_exit_code
):
    source = dedent("""\
        class ScenarioOtelTest:
            def requirements(self):
                return ()

            def on_stop(self, telemetry, stdout, stderr, returncode):
                assert {passes}, "intentional assertion failure"
        """)
    first = tmp_path / "first.py"
    first.write_text(source.format(passes=first_test_passes), encoding="utf-8")
    second = tmp_path / "second.py"
    second.write_text(source.format(passes=True), encoding="utf-8")
    script_paths = [tmp_path] if use_directory else [first, second]
    monkeypatch.setattr(
        sys, "argv", ["oteltest", "-d", str(tmp_path), *map(str, script_paths)]
    )
    monkeypatch.setattr(sys, "path", sys.path.copy())
    caplog.set_level(logging.INFO, logger="oteltest")

    with (
        mock.patch("oteltest.private.GrpcSink"),
        mock.patch("oteltest.private.raise_if_port_in_use"),
        mock.patch("oteltest.private.Venv"),
        mock.patch("oteltest.private.run_python_script", return_value=("", "", 0)),
        pytest.raises(SystemExit) as exit_status,
    ):
        runpy.run_module("oteltest.main", run_name="__main__")

    assert exit_status.value.code == expected_exit_code
    assert "Success: second.py" in caplog.text
    assert (tmp_path / "json" / "first.0.json").is_file()
    assert (tmp_path / "json" / "second.0.json").is_file()


def test_runner_starts_and_stops_opamp_server(tmp_path):
    callback_calls = []
    on_stop_calls = []

    class RunnerOtelTest:
        def environment_variables(self):
            return {}

        def requirements(self):
            return []

        def wrapper_command(self):
            return ""

        def is_http(self):
            return False

        def on_opamp(
            self, effective_config, remote_config_status, remote_config_error
        ):
            callback_calls.append(effective_config)
            return None

        def on_start(self):
            return None

        def on_stop(self, tel, stdout, stderr, returncode):
            on_stop_calls.append((tel, stdout, stderr, returncode))

    handler = mock.Mock()
    handler.telemetry_to_json.return_value = "{}"
    sink = mock.Mock()
    server = mock.Mock()

    with (
        mock.patch(
            "oteltest.private.load_oteltest_class_for_script",
            return_value=RunnerOtelTest,
        ),
        mock.patch("oteltest.private.AccumulatingHandler", return_value=handler),
        mock.patch("oteltest.private.GrpcSink", return_value=sink),
        mock.patch("oteltest.private.OpAMPServer", return_value=server) as server_class,
        mock.patch("oteltest.private.Venv"),
        mock.patch(
            "oteltest.private.run_python_script",
            return_value=("stdout", "stderr", 0),
        ),
        mock.patch("oteltest.private.get_next_json_file", return_value="result.json"),
        mock.patch("oteltest.private.save_telemetry_json"),
        mock.patch("oteltest.private.raise_if_port_in_use"),
    ):
        run_one_test(
            str(tmp_path / "venvs"),
            str(tmp_path),
            "scenario.py",
            "json",
            logging.getLogger(),
        )

    server_class.assert_called_once()
    assert server_class.call_args.args[0].__self__.__class__ is RunnerOtelTest
    server.start.assert_called_once_with()
    server.stop.assert_called_once_with()
    server.raise_callback_error.assert_called_once_with()
    sink.stop.assert_called_once_with()
    assert callback_calls == []
    assert on_stop_calls == [(handler.telemetry, "stdout", "stderr", 0)]


def test_runner_stops_both_servers_after_failure(tmp_path):
    class RunnerOtelTest:
        def requirements(self):
            return []

        def is_http(self):
            return False

        def on_opamp(
            self, effective_config, remote_config_status, remote_config_error
        ):
            return None

    sink = mock.Mock()
    server = mock.Mock()

    with (
        mock.patch(
            "oteltest.private.load_oteltest_class_for_script",
            return_value=RunnerOtelTest,
        ),
        mock.patch("oteltest.private.AccumulatingHandler"),
        mock.patch("oteltest.private.GrpcSink", return_value=sink),
        mock.patch("oteltest.private.OpAMPServer", return_value=server),
        mock.patch("oteltest.private.Venv"),
        mock.patch(
            "oteltest.private.run_python_script",
            side_effect=RuntimeError("subject failed"),
        ),
        mock.patch("oteltest.private.raise_if_port_in_use"),
        pytest.raises(RuntimeError, match="subject failed"),
    ):
        run_one_test(
            str(tmp_path / "venvs"),
            str(tmp_path),
            "scenario.py",
            "json",
            logging.getLogger(),
        )

    server.stop.assert_called_once_with()
    sink.stop.assert_called_once_with()


def test_telemetry_functions(metrics_and_traces_telemetry_fixture: Telemetry):
    assert telemetry.count_spans(metrics_and_traces_telemetry_fixture) == 10
    assert telemetry.count_metrics(metrics_and_traces_telemetry_fixture) == 21
    assert telemetry.get_metric_names(metrics_and_traces_telemetry_fixture) == {
        "loop-counter",
        "process.runtime.cpython.context_switches",
        "process.runtime.cpython.cpu.utilization",
        "process.runtime.cpython.cpu_time",
        "process.runtime.cpython.gc_count",
        "process.runtime.cpython.memory",
        "process.runtime.cpython.thread_count",
        "system.cpu.time",
        "system.cpu.utilization",
        "system.disk.io",
        "system.disk.operations",
        "system.disk.time",
        "system.memory.usage",
        "system.memory.utilization",
        "system.network.dropped_packets",
        "system.network.errors",
        "system.network.io",
        "system.network.packets",
        "system.swap.usage",
        "system.swap.utilization",
        "system.thread_count",
    }
    span = telemetry.first_span(metrics_and_traces_telemetry_fixture)
    assert span.trace_id.hex() == "0adffbc2cb9f3cdb09f6801a788da973"


def foreach_span(tel, f):
    spans = get_spans(tel)
    for span in spans:
        f(span)


def all_spans_have_resource_attribute(tel: Telemetry, attrname):
    trace_reqs = tel.get_trace_requests()
    for req in trace_reqs:
        for span in req.pbreq.resource_spans:
            attr = get_attribute(span.resource.attributes, attrname)
            if attr is None:
                return False
    return True


def test_all_spans_have_resource_attribute(metrics_and_traces_telemetry_fixture: Telemetry):
    assert all_spans_have_resource_attribute(metrics_and_traces_telemetry_fixture, "service.name")
    assert not all_spans_have_resource_attribute(metrics_and_traces_telemetry_fixture, "foo")


def test_span_attribute_by_name(client_server_fixture: Telemetry):
    span = telemetry.first_span(client_server_fixture)
    assert telemetry.span_attribute_by_name(span, "http.method") == "GET"


def test_run_python_script():
    env_store = {"aaa": "bbb"}

    class Tester:
        def __init__(self):
            self.python_script_cmd = None
            self.env = None

        def start_subprocess(self, python_script_cmd, env):
            self.python_script_cmd = python_script_cmd
            self.env = env
            return FakeSubProcess()

    t = Tester()
    logger = logging.getLogger()
    run_python_script(
        t.start_subprocess,
        "script_dir",
        "script",
        FakeOtelTest(env=env_store),
        Venv("venv_dir", logger),
        logger,
    )
    expected_python = Venv("venv_dir", logger).path_to_executable("python")
    assert t.python_script_cmd == [
        expected_python,
        "script_dir/script",
    ]
    assert t.env == env_store


def test_run_python_script_uses_temporary_declarative_configuration():
    configuration = """
        file_format: "1.0"
        resource:
          attributes_list: ${OTEL_RESOURCE_ATTRIBUTES}
    """
    original_environment = {"OTEL_RESOURCE_ATTRIBUTES": "service.name=test"}
    received_environment = None
    received_configuration = None

    class DeclarativeOtelTest(FakeOtelTest):
        def declarative_configuration(self):
            return configuration

    def start_subprocess(python_script_cmd, environment):
        nonlocal received_environment, received_configuration
        del python_script_cmd
        received_environment = environment
        config_path = environment["OTEL_CONFIG_FILE"]
        assert os.path.isabs(config_path)
        assert config_path.endswith(".yaml")
        received_configuration = Path(config_path).read_text(encoding="utf-8")
        return FakeSubProcess()

    run_python_script(
        start_subprocess,
        "script_dir",
        "script",
        DeclarativeOtelTest(env=original_environment),
        Venv("venv_dir", logging.getLogger()),
        logging.getLogger(),
    )

    assert received_configuration == (
        '\nfile_format: "1.0"\n'
        "resource:\n"
        "  attributes_list: ${OTEL_RESOURCE_ATTRIBUTES}\n"
    )
    assert received_environment["OTEL_RESOURCE_ATTRIBUTES"] == "service.name=test"
    assert "OTEL_CONFIG_FILE" not in original_environment
    assert not Path(received_environment["OTEL_CONFIG_FILE"]).exists()


def test_run_python_script_defaults_to_empty_environment():
    received_environment = None

    class NameOnlyOtelTest:
        def wrapper_command(self):
            return ""

        def on_start(self):
            return None

    def start_subprocess(python_script_cmd, environment):
        nonlocal received_environment
        del python_script_cmd
        received_environment = environment
        return FakeSubProcess()

    run_python_script(
        start_subprocess,
        "script_dir",
        "script",
        NameOnlyOtelTest(),
        Venv("venv_dir", logging.getLogger()),
        logging.getLogger(),
    )

    assert received_environment == {}


def test_run_python_script_removes_declarative_configuration_after_failure():
    config_path = None

    class DeclarativeOtelTest(FakeOtelTest):
        def declarative_configuration(self):
            return 'file_format: "1.0"'

    def start_subprocess(python_script_cmd, environment):
        nonlocal config_path
        del python_script_cmd
        config_path = Path(environment["OTEL_CONFIG_FILE"])
        raise RuntimeError("subject did not start")

    with pytest.raises(RuntimeError, match="subject did not start"):
        run_python_script(
            start_subprocess,
            "script_dir",
            "script",
            DeclarativeOtelTest(),
            Venv("venv_dir", logging.getLogger()),
            logging.getLogger(),
        )

    assert config_path is not None
    assert not config_path.exists()


@pytest.mark.parametrize(
    "variable_name",
    ("OTEL_CONFIG_FILE", "OTEL_EXPERIMENTAL_CONFIG_FILE"),
)
def test_run_python_script_rejects_declarative_configuration_file_conflict(
    variable_name,
):
    class DeclarativeOtelTest(FakeOtelTest):
        def declarative_configuration(self):
            return 'file_format: "1.0"'

    with pytest.raises(ValueError, match=variable_name):
        run_python_script(
            mock.Mock(),
            "script_dir",
            "script",
            DeclarativeOtelTest(env={variable_name: "external.yaml"}),
            Venv("venv_dir", logging.getLogger()),
            logging.getLogger(),
        )


def test_run_python_script_rejects_non_string_declarative_configuration():
    class DeclarativeOtelTest(FakeOtelTest):
        def declarative_configuration(self):
            return {"file_format": "1.0"}

    with pytest.raises(
        TypeError,
        match=r"declarative_configuration\(\) must return a string or None",
    ):
        run_python_script(
            mock.Mock(),
            "script_dir",
            "script",
            DeclarativeOtelTest(),
            Venv("venv_dir", logging.getLogger()),
            logging.getLogger(),
        )


def test_venv_path_to_executable_unix():
    with mock.patch.object(sys, "platform", "linux"):
        v = Venv("/my/venv", logging.getLogger())
        assert v.path_to_executable("pip") == "/my/venv/bin/pip"
        assert v.path_to_executable("python") == "/my/venv/bin/python"


def test_venv_path_to_executable_windows():
    with mock.patch.object(sys, "platform", "win32"):
        v = Venv("/my/venv", logging.getLogger())
        assert v.path_to_executable("pip") == "/my/venv/Scripts/pip.exe"
        assert v.path_to_executable("python") == "/my/venv/Scripts/python.exe"


def test_get_traces(metrics_and_traces_telemetry_fixture):
    spans = get_spans(metrics_and_traces_telemetry_fixture)
    assert len(spans) == 10
    for span in spans:
        assert type(span) is Span


def test_get_metrics(metrics_and_traces_telemetry_fixture):
    metrics = get_metrics(metrics_and_traces_telemetry_fixture)
    assert len(metrics) == 21
    for metric in metrics:
        assert type(metric) is Metric


def test_logs_fixture(logs_fixture):
    assert count_logs(logs_fixture) == 16


def test_get_logs(logs_fixture):
    logs = get_logs(logs_fixture)
    assert len(logs) == 16
    for log in logs:
        assert type(log) is LogRecord


def test_has_log_attribute(logs_telemetry_fixture):
    assert has_log_attribute(logs_telemetry_fixture, "profiling.data.format")


def test_extract_leaves(metrics_and_traces_telemetry_fixture):
    tel = metrics_and_traces_telemetry_fixture
    leaves = extract_leaves(tel, "trace_requests", "pbreq", "resource_spans", "resource", "attributes")
    assert len(leaves) == 18


# utils


fixtures_dir = os.path.join(os.path.dirname(__file__), "fixtures")


def load_fixture(fname):
    with open(get_path_to_fixture(fname), "rb") as file:
        return pickle.load(file)


def get_path_to_fixture(fname):
    return os.path.join(fixtures_dir, fname)


def telemetry_from_json(json_str: str) -> telemetry.Telemetry:
    return telemetry_from_dict(json.loads(json_str))


def telemetry_from_dict(d) -> telemetry.Telemetry:
    return telemetry.Telemetry(
        log_requests=d["log_requests"],
        metric_requests=d["metric_requests"],
        trace_requests=d["trace_requests"],
    )


class FakeOtelTest:
    def __init__(self, env=None, reqs=None, wrapper=None):
        self.env = env or {}
        self.reqs = reqs or []
        self.wrapper = wrapper or ""

    def environment_variables(self) -> Mapping[str, str]:
        return self.env

    def requirements(self) -> Sequence[str]:
        return self.reqs

    def wrapper_command(self) -> str:
        return self.wrapper

    def on_start(self) -> Optional[float]:
        pass

    def on_stop(self, tel: Telemetry, stdout: str, stderr: str, returncode: int) -> None:
        pass


class FakeSubProcess:
    returncode = 0

    def communicate(self, timeout):
        stdout = ""
        stderr = ""
        return stdout, stderr

    def kill(self):
        pass


def test_is_json_content_type():
    assert _is_json_content_type({"Content-Type": "application/json"})
    assert _is_json_content_type({"Content-Type": "application/json; charset=utf-8"})
    assert _is_json_content_type({"Content-Type": "APPLICATION/JSON"})
    assert not _is_json_content_type({"Content-Type": "application/x-protobuf"})
    assert not _is_json_content_type({"Content-Type": "text/plain"})
    assert not _is_json_content_type({})


def test_parse_request_protobuf():
    req = ExportTraceServiceRequest()
    post_data = req.SerializeToString()
    headers = {"Content-Type": "application/x-protobuf"}
    parsed = _parse_request(post_data, headers, ExportTraceServiceRequest)
    assert isinstance(parsed, ExportTraceServiceRequest)


def test_parse_request_json():
    json_data = b'{"resourceSpans": []}'
    headers = {"Content-Type": "application/json"}
    parsed = _parse_request(json_data, headers, ExportTraceServiceRequest)
    assert isinstance(parsed, ExportTraceServiceRequest)
