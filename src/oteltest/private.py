from __future__ import annotations

import glob
import importlib
import importlib.util
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import venv
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from logging import Logger

from oteltest import OtelTest
from oteltest.opamp import OpAMPServer
from oteltest.sink import GrpcSink, HttpSink, raise_if_port_in_use
from oteltest.sink.handler import AccumulatingHandler
from oteltest.version import __version__


def run_scripts(
    script_paths: list[str], venv_parent_dir: str, json_dir: str, logger: Logger
) -> bool:
    logger.info("oteltest version %s", __version__)

    temp_dir = venv_parent_dir or tempfile.mkdtemp()
    logger.info("Using temp dir for venvs: %s", temp_dir)

    all_tests_passed = True
    for script_path in script_paths:
        if os.path.isdir(script_path):
            script_dir = script_path
            scripts = ls_scripts(script_dir)
        elif os.path.isfile(script_path):
            script_dir, script_name = os.path.split(script_path)
            scripts = [script_name]
        else:
            logger.warning("argument %s does not exist", script_path)
            continue

        sys.path.append(script_dir)
        for script in scripts:
            logger.info(
                "Setting up environment for script %s", os.path.join(script_dir, script)
            )
            if not run_one_test(temp_dir, script_dir, script, json_dir, logger):
                all_tests_passed = False

    return all_tests_passed


def ls_scripts(script_dir):
    original_dir = os.getcwd()
    os.chdir(script_dir)
    scripts = glob.glob("*.py")
    os.chdir(original_dir)
    return scripts


def run_one_test(
    venv_parent: str, script_dir: str, script: str, json_dir_base: str, logger: Logger
) -> bool:
    """Return False if an assertion fails in on_stop() or on_opamp()."""
    module_name = script[:-3]
    module_path = os.path.join(script_dir, script)
    oteltest_class = load_oteltest_class_for_script(module_name, module_path, logger)
    if oteltest_class is None:
        logger.info("No oteltest class present in [%s]", module_name)
        return True
    oteltest_instance = oteltest_class()

    handler = AccumulatingHandler()
    if hasattr(oteltest_instance, "is_http") and oteltest_instance.is_http():
        raise_if_port_in_use(4318)
        sink = HttpSink(handler, logger)
    else:
        raise_if_port_in_use(4317)
        sink = GrpcSink(handler, logger)
    sink_started = False
    opamp_server = None
    opamp_server_stopped = False
    try:
        sink.start()
        sink_started = True

        if has_opamp_callback(oteltest_instance):
            raise_if_port_in_use(4320)
            opamp_server = OpAMPServer(
                oteltest_instance.on_opamp,
                logger,
            )
            opamp_server.start()

        script_venv = Venv(str(Path(venv_parent) / module_name), logger)
        script_venv.create()

        pip_path = script_venv.path_to_executable("pip")

        reqs = list(oteltest_instance.requirements())
        if reqs:
            logger.info("Will install requirements: %s", reqs)
            run_subprocess([pip_path, "install", *reqs], logger)

        stdout, stderr, returncode = run_python_script(
            start_subprocess, script_dir, script, oteltest_instance, script_venv, logger
        )
        print_subprocess_result(stdout, stderr, returncode, logger)

        json_dir = os.path.join(script_dir, json_dir_base)
        filename = get_next_json_file(json_dir, module_name)
        logger.info("Will save telemetry to %s", filename)
        save_telemetry_json(json_dir, filename, handler.telemetry_to_json())

        if opamp_server is not None:
            opamp_server.stop()
            opamp_server_stopped = True

        try:
            oteltest_instance.on_stop(handler.telemetry, stdout, stderr, returncode)
            if opamp_server is not None:
                opamp_server.raise_callback_error()
        except AssertionError as ae:
            logger.info("❌️AssertionError: %s %s", script, ae)
            return False

        logger.info("✅️Success: %s", script)
        return True
    finally:
        if opamp_server is not None and not opamp_server_stopped:
            opamp_server.stop()
        if sink_started:
            sink.stop()


def get_next_json_file(path_str: str, module_name: str):
    path = Path(path_str)
    path.mkdir(exist_ok=True)
    max_index = -1
    for file in path.glob(f"{module_name}.*.json"):
        last_part = file.stem.split(".")[-1]
        if last_part.isdigit():
            index = int(last_part)
            if index > max_index:
                max_index = index
    return f"{module_name}.{max_index + 1}.json"


def save_telemetry_json(script_dir: str, file_name: str, json_str: str):
    path = Path(script_dir) / file_name
    with open(str(path), "w", encoding="utf-8") as file:
        file.write(json_str)


def run_python_script(
    start_subprocess_func,
    script_dir: str,
    script: str,
    oteltest_instance,
    script_venv,
    logger: Logger,
) -> tuple[str, str, int]:
    logger.info("Running python script: %s", script)
    python_script_cmd = [
        script_venv.path_to_executable("python"),
        str(Path(script_dir) / script),
    ]

    wrapper_script = oteltest_instance.wrapper_command()
    if wrapper_script:
        python_script_cmd.insert(0, script_venv.path_to_executable(wrapper_script))

    # typically python_script_cmd will be ["opentelemetry-instrument", "python", "foo.py"] but with full paths
    logger.info("Start subprocess: %s", python_script_cmd)
    environment = _environment_variables(oteltest_instance)
    configuration = _declarative_configuration(oteltest_instance)
    if configuration is None:
        return _run_script_process(
            start_subprocess_func,
            python_script_cmd,
            environment,
            oteltest_instance,
            script,
            logger,
        )

    _reject_config_file_environment_variables(environment)
    with _temporary_declarative_configuration(configuration) as config_path:
        environment["OTEL_CONFIG_FILE"] = str(config_path)
        logger.info("Using declarative configuration file: %s", config_path)
        return _run_script_process(
            start_subprocess_func,
            python_script_cmd,
            environment,
            oteltest_instance,
            script,
            logger,
        )


def _environment_variables(oteltest_instance) -> dict[str, str]:
    get_environment = getattr(oteltest_instance, "environment_variables", None)
    return {} if get_environment is None else dict(get_environment())


def _declarative_configuration(oteltest_instance) -> str | None:
    get_configuration = getattr(oteltest_instance, "declarative_configuration", None)
    if not callable(get_configuration):
        return None

    configuration = get_configuration()
    if configuration is None:
        return None
    if not isinstance(configuration, str):
        raise TypeError("declarative_configuration() must return a string or None")
    return configuration


def _run_script_process(
    start_subprocess_func,
    python_script_cmd: list[str],
    environment: dict[str, str],
    oteltest_instance,
    script: str,
    logger: Logger,
) -> tuple[str, str, int]:
    proc = start_subprocess_func(python_script_cmd, environment)
    timeout_seconds = oteltest_instance.on_start()
    if timeout_seconds is None:
        logger.info("Will wait for %s to finish by itself", script)
    else:
        logger.info("Will wait for %d seconds for %s to finish", timeout_seconds, script)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as ex:
        proc.kill()
        logger.info("Script %s terminated", script)
        return decode(ex.stdout), decode(ex.stderr), proc.returncode
    else:
        return stdout, stderr, proc.returncode


@contextmanager
def _temporary_declarative_configuration(
    configuration: str,
) -> Iterator[Path]:
    config_path = _write_declarative_configuration(configuration)
    try:
        yield config_path
    finally:
        config_path.unlink(missing_ok=True)


def _reject_config_file_environment_variables(environment: Mapping[str, str]) -> None:
    conflicting_names = (
        "OTEL_CONFIG_FILE",
        "OTEL_EXPERIMENTAL_CONFIG_FILE",
    )
    conflicts = [name for name in conflicting_names if name in environment]
    if conflicts:
        names = ", ".join(conflicts)
        raise ValueError(
            "declarative_configuration() cannot be used with environment "
            f"variable configuration file settings: {names}"
        )


def _write_declarative_configuration(configuration: str) -> Path:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="oteltest-",
        suffix=".yaml",
        delete=False,
    ) as config_file:
        config_file.write(textwrap.dedent(configuration))
        return Path(config_file.name).resolve()


def start_subprocess(python_script_cmd, env):
    return subprocess.Popen(
        python_script_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def decode(b: bytes | None) -> str:
    return b.decode("utf-8") if b else ""


def run_subprocess(args, logger: Logger):
    logger.info("Subprocess: %s", args)
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        check=True,
    )
    print_subprocess_result(result.stdout, result.stderr, result.returncode, logger)


def print_subprocess_result(stdout: str, stderr: str, returncode: int, logger: Logger):
    logger.info("Return Code: [%s]", returncode)  # %s because can be None
    logger.info("Standard Output:")
    if stdout:
        print(stdout)
    logger.info("Standard Error:")
    if stderr:
        print(stderr)
    logger.info("End Subprocess")


def load_oteltest_class_for_script(module_name, module_path, logger: Logger):
    logger.debug(
        "loading spec from file: module_name [%s] module_path [%s]",
        module_name,
        module_path,
    )
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    logger.debug("spec loaded: [%s]", spec)
    module = importlib.util.module_from_spec(spec)
    logger.debug("module loaded: [%s]", module)
    spec.loader.exec_module(module)
    for attr_name in dir(module):
        value = getattr(module, attr_name)
        if is_test_class(value):
            logger.debug("found test class: [%s]", value)
            return value
    return None


def is_test_class(value):
    return inspect.isclass(value) and (is_strict_subclass(value) or "OtelTest" in value.__name__)


def is_strict_subclass(value):
    return issubclass(value, OtelTest) and value is not OtelTest and not inspect.isabstract(value)


def has_opamp_callback(instance) -> bool:
    implementation = getattr(type(instance), "on_opamp", None)
    if isinstance(instance, OtelTest):
        return (
            callable(implementation)
            and implementation is not OtelTest.on_opamp
        )
    return callable(implementation)


class Venv:
    def __init__(self, venv_dir, logger: Logger):
        self.venv_dir = venv_dir
        self.logger = logger

    def create(self):
        if os.path.exists(self.venv_dir):
            self.logger.info(
                "Path to virtual env [%s] already exists, skipping creation",
                self.venv_dir,
            )
        else:
            venv.create(self.venv_dir, with_pip=True)

    def path_to_executable(self, executable_name: str) -> str:
        if sys.platform == "win32":
            return str(Path(self.venv_dir) / "Scripts" / f"{executable_name}.exe")
        return str(Path(self.venv_dir) / "bin" / executable_name)

    def rm(self):
        shutil.rmtree(self.venv_dir)
