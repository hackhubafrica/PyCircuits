#!/usr/bin/env python3
"""Prepare and deploy SISO linearized Modelica plants to an ESP32."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from pycircuits_sim.hardware.telemetry import parse_telemetry_line

from .modelica_parser import (
    parse_linearized_initial_state,
    parse_linearized_model,
)

DEFAULT_PROJECT_DIR = Path(__file__).resolve().parent / "PlantHILProject"
MODEL_ARTIFACTS_ROOT = Path(__file__).resolve().parents[1] / "outputs" / "modelica"
MAX_STATES = 16
MAX_SAMPLE_PERIOD_US = 1_000_000
MAX_SIMULATION_SAMPLES = 1_000_000
MAX_MCU_FLOAT = float(np.finfo(np.float32).max)


class WorkflowError(ValueError):
    """A validation or external-tool failure with a user-facing message."""


@dataclass(frozen=True)
class StateSpacePlant:
    A: np.ndarray
    B: np.ndarray
    C: np.ndarray
    D: np.ndarray
    initial_state: np.ndarray

    @property
    def state_count(self) -> int:
        return int(self.A.shape[0])


def model_artifacts_dir(model_path: Path) -> Path:
    """Return a stable, per-source-model directory under the ignored outputs tree."""
    resolved = model_path.expanduser().resolve()
    readable_name = re.sub(r"[^A-Za-z0-9._-]+", "-", resolved.stem).strip(".-_")
    readable_name = (readable_name or "plant")[:48]
    source_id = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:10]
    return MODEL_ARTIFACTS_ROOT / f"{readable_name}-{source_id}"


def load_deployable_plant(model_path: Path) -> StateSpacePlant:
    """Load and validate the first supported MCU model profile: SISO LTI."""
    try:
        A, B, C, D = parse_linearized_model(model_path)
    except (OSError, ValueError) as error:
        raise WorkflowError(f"Could not parse {model_path}: {error}") from error

    if any(matrix is None for matrix in (A, B, C, D)):
        missing = [
            name
            for name, matrix in zip("ABCD", (A, B, C, D), strict=True)
            if matrix is None
        ]
        raise WorkflowError(
            "The Modelica file must declare numeric A, B, C, and D matrices; "
            f"missing: {', '.join(missing)}. Export/linearize the OMEdit model "
            "to a state-space .mo file before deployment."
        )

    if A is None or B is None or C is None or D is None:
        raise WorkflowError("The Modelica state-space matrices could not be loaded.")
    if A.ndim != 2 or A.shape[0] != A.shape[1]:
        raise WorkflowError(f"A must be square; got shape {A.shape}.")
    state_count = A.shape[0]
    if B.ndim == 1 and B.size == state_count:
        B = B.reshape((state_count, 1))
    if C.ndim == 1 and C.size == state_count:
        C = C.reshape((1, state_count))
    if D.size == 1:
        D = D.reshape((1, 1))
    if not 1 <= state_count <= MAX_STATES:
        raise WorkflowError(
            f"The ESP32 profile supports 1 to {MAX_STATES} states; "
            f"the model has {state_count}."
        )
    expected_shapes = {
        "B": (state_count, 1),
        "C": (1, state_count),
        "D": (1, 1),
    }
    for name, matrix, expected in (
        ("B", B, expected_shapes["B"]),
        ("C", C, expected_shapes["C"]),
        ("D", D, expected_shapes["D"]),
    ):
        if matrix.shape != expected:
            raise WorkflowError(
                f"{name} must have shape {expected} for the supported "
                f"single-input/single-output profile; got {matrix.shape}. "
                "Declare exactly one scalar Modelica input and one scalar "
                "output, then linearize again."
            )
    for name, matrix in (("A", A), ("B", B), ("C", C), ("D", D)):
        if not np.all(np.isfinite(matrix)):
            raise WorkflowError(f"{name} contains a non-finite value.")
        if np.any(np.abs(matrix) > MAX_MCU_FLOAT):
            raise WorkflowError(
                f"{name} contains values outside the ESP32 float32 range."
            )
    try:
        initial_state = parse_linearized_initial_state(model_path, state_count)
    except (OSError, ValueError) as error:
        raise WorkflowError(
            f"Could not parse initial state from {model_path}: {error}"
        ) from error
    if np.any(np.abs(initial_state) > MAX_MCU_FLOAT):
        raise WorkflowError("x0 contains values outside the ESP32 float32 range.")
    return StateSpacePlant(A=A, B=B, C=C, D=D, initial_state=initial_state)


def _cpp_float(value: float) -> str:
    formatted = f"{float(value):.9g}"
    if "." not in formatted and "e" not in formatted.lower():
        formatted += ".0"
    return f"{formatted}f"


def render_model_header(plant: StateSpacePlant) -> str:
    """Render the portable SISO matrices consumed by the PlatformIO firmware."""
    n = plant.state_count
    a_rows = ",\n".join(
        "    {" + ", ".join(_cpp_float(value) for value in row) + "}"
        for row in plant.A
    )
    b_values = ", ".join(_cpp_float(value) for value in plant.B[:, 0])
    c_values = ", ".join(_cpp_float(value) for value in plant.C[0, :])
    return (
        "#pragma once\n"
        "#include <stdint.h>\n\n"
        f"static constexpr uint8_t MODEL_STATE_COUNT = {n};\n"
        "static constexpr float MODEL_A[MODEL_STATE_COUNT][MODEL_STATE_COUNT] = {\n"
        f"{a_rows}\n"
        "};\n"
        "static constexpr float MODEL_X0[MODEL_STATE_COUNT] = {"
        f"{', '.join(_cpp_float(value) for value in plant.initial_state)}"
        "};\n"
        "static constexpr float MODEL_B[MODEL_STATE_COUNT] = {"
        f"{b_values}"
        "};\n"
        "static constexpr float MODEL_C[MODEL_STATE_COUNT] = {"
        f"{c_values}"
        "};\n"
        f"static constexpr float MODEL_D = {_cpp_float(plant.D[0, 0])};\n"
    )


def simulate_plant(
    plant: StateSpacePlant,
    *,
    duration: float,
    sample_period: float,
    input_value: float,
    initial_state: np.ndarray | None = None,
) -> tuple[list[float], list[float], list[float], list[np.ndarray]]:
    """Run a fixed-step RK4 SISO simulation, starting from x0 or a supplied state."""
    if not math.isfinite(duration) or duration <= 0:
        raise WorkflowError("Simulation duration must be finite and positive.")
    if not math.isfinite(input_value):
        raise WorkflowError("Simulation input must be finite.")
    step_us = _positive_period_us(sample_period)
    step = step_us / 1_000_000.0
    if duration / step > MAX_SIMULATION_SAMPLES:
        raise WorkflowError(
            f"Simulation is limited to {MAX_SIMULATION_SAMPLES} samples."
        )
    times = [0.0]
    inputs = [input_value]
    start_state = (
        plant.initial_state.copy()
        if initial_state is None
        else np.asarray(initial_state, dtype=float).copy()
    )
    if start_state.shape != (plant.state_count,) or not np.all(np.isfinite(start_state)):
        raise WorkflowError(
            f"Initial state must contain {plant.state_count} finite values."
        )
    states = [start_state]
    outputs = [
        float(plant.C[0, :] @ start_state + plant.D[0, 0] * input_value)
    ]
    if not math.isfinite(outputs[0]):
        raise WorkflowError("Simulation output became non-finite at t=0.")

    def derivative(state: np.ndarray) -> np.ndarray:
        return plant.A @ state + plant.B[:, 0] * input_value

    while times[-1] < duration:
        current = states[-1]
        next_time = min(duration, times[-1] + step)
        dt = next_time - times[-1]
        k1 = derivative(current)
        k2 = derivative(current + 0.5 * dt * k1)
        k3 = derivative(current + 0.5 * dt * k2)
        k4 = derivative(current + dt * k3)
        next_state = current + (dt / 6.0) * (k1 + 2.0 * k2 + 2.0 * k3 + k4)
        if not np.all(np.isfinite(next_state)):
            raise WorkflowError(
                f"Simulation became non-finite at t={times[-1] + dt:g} seconds."
            )
        times.append(next_time)
        inputs.append(input_value)
        states.append(next_state)
        output = float(plant.C[0, :] @ next_state + plant.D[0, 0] * input_value)
        if not math.isfinite(output):
            raise WorkflowError("Simulation output became non-finite.")
        outputs.append(output)
    return times, inputs, outputs, states


def compare_telemetry(
    plant: StateSpacePlant,
    messages: list[dict[str, object]],
    *,
    sample_period: float,
    expected_input: float | None = None,
) -> dict[str, object]:
    """Compare virtual-device telemetry with a host RK4 replay."""
    telemetry = [message for message in messages if message.get("type") == "telemetry"]
    acknowledgements = [message for message in messages if message.get("type") == "input_ack"]
    if len(telemetry) < 2:
        raise WorkflowError("At least two telemetry samples are required for comparison.")
    if not math.isfinite(sample_period) or sample_period <= 0:
        raise WorkflowError("Sample period must be finite and positive.")

    if any(message.get("type") == "error" for message in messages):
        error = next(message for message in messages if message.get("type") == "error")
        raise WorkflowError(f"Device reported an error: {error.get('message', 'unknown error')}")
    if any(message.get("mode") != "virtual" for message in telemetry):
        raise WorkflowError("Comparison currently supports virtual-mode telemetry only.")

    input_values = np.asarray([message["input"] for message in telemetry], dtype=float)
    if expected_input is not None and not np.allclose(
        input_values, expected_input, rtol=0.0, atol=1e-6
    ):
        raise WorkflowError(
            f"Telemetry input does not match expected input "
            f"{expected_input:g}."
        )

    timestamps = [int(message["timestamp_us"]) for message in telemetry]
    relative_us = [0]
    for previous, current in zip(timestamps[:-1], timestamps[1:], strict=True):
        elapsed = (current - previous) & 0xFFFFFFFF
        if elapsed == 0 or elapsed >= 0x80000000:
            raise WorkflowError(
                "Telemetry timestamps are not increasing within one ESP32 "
                "micros() wrap interval."
            )
        relative_us.append(relative_us[-1] + elapsed)
    device_times = np.asarray(relative_us, dtype=float) / 1_000_000.0
    if device_times[-1] <= 0:
        raise WorkflowError("Telemetry samples must span a positive time interval.")

    if any(len(message["states"]) != plant.state_count for message in telemetry):
        raise WorkflowError(
            f"Telemetry must contain {plant.state_count} states per sample."
        )
    device_states = np.asarray([message["states"] for message in telemetry], dtype=float)
    device_outputs = np.asarray([message["output"] for message in telemetry], dtype=float)

    sample_period_us = _positive_period_us(sample_period)
    events: list[tuple[float, float]] = [(0.0, float(input_values[0]))]
    for acknowledgement in acknowledgements:
        elapsed_us = (
            int(acknowledgement["timestamp_us"]) - timestamps[0]
        ) & 0xFFFFFFFF
        if elapsed_us >= 0x80000000:
            continue
        effective_step = math.ceil(elapsed_us / sample_period_us - 1e-12)
        effective_time = effective_step * sample_period_us / 1_000_000.0
        events.append((effective_time, float(acknowledgement["value"])))
    events.sort(key=lambda event: event[0])
    for telemetry_time, telemetry_input in zip(device_times, input_values, strict=True):
        expected = events[0][1]
        for event_time, event_value in events[1:]:
            if event_time > telemetry_time:
                break
            expected = event_value
        if not math.isclose(
            float(telemetry_input), expected, rel_tol=0.0, abs_tol=1e-6
        ):
            raise WorkflowError(
                "Telemetry input does not match the acknowledged virtual-input "
                "sequence; save a complete JSON-lines capture and retry."
            )

    host_times, host_states = _simulate_input_sequence(
        plant,
        duration=float(device_times[-1]),
        sample_period=sample_period_us / 1_000_000.0,
        input_events=events,
        initial_state=device_states[0],
    )
    host_time_array = np.asarray(host_times, dtype=float)
    host_state_array = np.asarray(host_states, dtype=float)
    output_inputs = np.asarray(
        [
            next(
                (
                    value
                    for event_time, value in reversed(events)
                    if event_time <= sample_time
                ),
                events[0][1],
            )
            for sample_time in device_times
        ],
        dtype=float,
    )
    predicted_states = np.column_stack(
        [
            np.interp(device_times, host_time_array, host_state_array[:, index])
            for index in range(plant.state_count)
        ]
    )
    predicted_outputs = (
        predicted_states @ plant.C[0, :] + plant.D[0, 0] * output_inputs
    )
    output_errors = device_outputs - predicted_outputs
    state_errors = device_states - predicted_states
    return {
        "time_s": device_times,
        "input": input_values,
        "device_output": device_outputs,
        "host_output": predicted_outputs,
        "output_error": output_errors,
        "device_states": device_states,
        "host_states": predicted_states,
        "state_errors": state_errors,
        "telemetry_count": len(telemetry),
        "input_event_count": max(0, len(events) - 1),
        "output_rmse": float(np.sqrt(np.mean(output_errors**2))),
        "output_max_abs_error": float(np.max(np.abs(output_errors))),
        "state_rmse": [
            float(np.sqrt(np.mean(state_errors[:, index] ** 2)))
            for index in range(plant.state_count)
        ],
        "state_max_abs_error": [
            float(np.max(np.abs(state_errors[:, index])))
            for index in range(plant.state_count)
        ],
    }


def _simulate_input_sequence(
    plant: StateSpacePlant,
    *,
    duration: float,
    sample_period: float,
    input_events: list[tuple[float, float]],
    initial_state: np.ndarray,
) -> tuple[list[float], list[np.ndarray]]:
    """Replay piecewise-constant inputs with the firmware's fixed RK4 cadence."""
    if duration <= 0 or duration / sample_period > MAX_SIMULATION_SAMPLES:
        raise WorkflowError("Telemetry duration exceeds the host simulation limit.")
    if not input_events or input_events[0][0] != 0.0:
        raise WorkflowError("The input sequence must start with an initial input at t=0.")
    state = np.asarray(initial_state, dtype=float).copy()
    if state.shape != (plant.state_count,) or not np.all(np.isfinite(state)):
        raise WorkflowError(
            f"Initial state must contain {plant.state_count} finite values."
        )
    if any(
        not math.isfinite(time_s)
        or not math.isfinite(value)
        or time_s < 0
        for time_s, value in input_events
    ):
        raise WorkflowError("Input events must have finite nonnegative times and values.")

    times = [0.0]
    states = [state.copy()]
    event_index = 0
    current_input = input_events[0][1]
    while times[-1] < duration:
        current_time = times[-1]
        while (
            event_index + 1 < len(input_events)
            and input_events[event_index + 1][0] <= current_time + 1e-12
        ):
            event_index += 1
            current_input = input_events[event_index][1]
        next_time = min(duration, current_time + sample_period)
        dt = next_time - current_time

        def derivative(values: np.ndarray, input_value: float) -> np.ndarray:
            return plant.A @ values + plant.B[:, 0] * input_value

        k1 = derivative(state, current_input)
        k2 = derivative(state + 0.5 * dt * k1, current_input)
        k3 = derivative(state + 0.5 * dt * k2, current_input)
        k4 = derivative(state + dt * k3, current_input)
        state = state + (dt / 6.0) * (k1 + 2.0 * k2 + 2.0 * k3 + k4)
        if not np.all(np.isfinite(state)):
            raise WorkflowError(f"Host sequence simulation became non-finite at t={next_time:g}.")
        times.append(next_time)
        states.append(state.copy())
    return times, states


def _read_telemetry_file(path: Path) -> list[dict[str, object]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise WorkflowError(f"Could not read telemetry file {path}: {error}") from error
    messages = []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            messages.append(parse_telemetry_line(line))
        except ValueError as error:
            raise WorkflowError(
                f"Invalid telemetry at {path}:{line_number}: {error}"
            ) from error
    return messages


def _capture_telemetry(
    *,
    port: str,
    baudrate: int,
    duration: float,
    input_sequence: list[tuple[float, float]],
) -> list[dict[str, object]]:
    try:
        from pycircuits_sim.hardware import HILRunner
    except ImportError as error:
        raise WorkflowError(
            "Serial capture requires pyserial; install with "
            "'python -m pip install -e \".[hardware]\"'."
        ) from error

    messages: list[dict[str, object]] = []
    lock = threading.Lock()
    first_telemetry_at: float | None = None

    def receive(message: dict[str, object]) -> None:
        nonlocal first_telemetry_at
        with lock:
            messages.append(message)
            if (
                message.get("type") == "telemetry"
                and first_telemetry_at is None
            ):
                first_telemetry_at = time.monotonic()

    runner = HILRunner(port=port, baudrate=baudrate, on_message=receive)
    try:
        runner.start()
    except (OSError, RuntimeError) as error:
        raise WorkflowError(f"Could not open ESP32 serial port {port}: {error}") from error

    deadline = time.monotonic() + duration + 10.0
    sequence_index = 0
    capture_start: float | None = None
    try:
        while time.monotonic() < deadline:
            with lock:
                snapshot = list(messages)
            device_errors = [message for message in snapshot if message.get("type") == "error"]
            if device_errors:
                raise WorkflowError(
                    f"ESP32 reported an error: {device_errors[0].get('message', 'unknown error')}"
                )
            samples = [message for message in snapshot if message.get("type") == "telemetry"]
            if samples:
                if capture_start is None:
                    capture_start = first_telemetry_at
                    if capture_start is None:
                        raise WorkflowError(
                            "Received telemetry without a recorded arrival time."
                        )
                elapsed_wall = time.monotonic() - capture_start
                while (
                    sequence_index < len(input_sequence)
                    and input_sequence[sequence_index][0] <= elapsed_wall
                ):
                    _, value = input_sequence[sequence_index]
                    try:
                        runner.send_input(value)
                    except (OSError, RuntimeError) as error:
                        raise WorkflowError(f"Could not send virtual input: {error}") from error
                    sequence_index += 1
            if len(samples) >= 2:
                elapsed = (
                    int(samples[-1]["timestamp_us"])
                    - int(samples[0]["timestamp_us"])
                ) & 0xFFFFFFFF
                if elapsed >= duration * 1_000_000:
                    if sequence_index < len(input_sequence):
                        raise WorkflowError(
                            "Capture ended before the complete input sequence was sent."
                        )
                    return snapshot
            time.sleep(0.02)
        raise WorkflowError(
            f"Timed out waiting for {duration:g} seconds of ESP32 telemetry. "
            "Check the port, baud rate, firmware mode, and telemetry interval."
        )
    finally:
        runner.stop()


def _read_input_sequence(path: Path) -> list[tuple[float, float]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise WorkflowError(f"Could not read input sequence {path}: {error}") from error
    if not isinstance(payload, list) or not payload:
        raise WorkflowError("Input sequence JSON must be a non-empty array.")
    events: list[tuple[float, float]] = []
    for index, event in enumerate(payload):
        if not isinstance(event, dict):
            raise WorkflowError(f"Input sequence entry {index} must be an object.")
        time_s = event.get("time_s")
        value = event.get("value")
        if (
            isinstance(time_s, bool)
            or not isinstance(time_s, (int, float))
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(time_s)
            or not math.isfinite(value)
            or time_s < 0
        ):
            raise WorkflowError(
                f"Input sequence entry {index} requires finite nonnegative time_s "
                "and finite numeric value."
            )
        if events and time_s <= events[-1][0]:
            raise WorkflowError("Input sequence times must be strictly increasing.")
        events.append((float(time_s), float(value)))
    return events


def _write_hil_comparison(
    output_dir: Path,
    model_path: Path,
    telemetry: list[dict[str, object]],
    comparison: dict[str, object],
    *,
    sample_period: float,
    source: str,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    telemetry_path = output_dir / "telemetry.jsonl"
    with telemetry_path.open("w", encoding="utf-8") as output_file:
        for message in telemetry:
            output_file.write(json.dumps(message, allow_nan=False) + "\n")

    csv_path = output_dir / "comparison.csv"
    time_values = comparison["time_s"]
    device_states = comparison["device_states"]
    host_states = comparison["host_states"]
    state_errors = comparison["state_errors"]
    with csv_path.open("w", newline="", encoding="utf-8") as output_file:
        writer = csv.writer(output_file)
        writer.writerow(
            [
                "time_s",
                "input",
                "device_output",
                "host_output",
                "output_error",
                *(
                    field
                    for index in range(len(device_states[0]))
                    for field in (
                        f"device_x{index + 1}",
                        f"host_x{index + 1}",
                        f"x{index + 1}_error",
                    )
                ),
            ]
        )
        for sample_index, time_s in enumerate(time_values):
            writer.writerow(
                [
                    float(time_s),
                    float(comparison["input"][sample_index]),
                    float(comparison["device_output"][sample_index]),
                    float(comparison["host_output"][sample_index]),
                    float(comparison["output_error"][sample_index]),
                    *(
                        value
                        for state_index in range(len(device_states[sample_index]))
                        for value in (
                            float(device_states[sample_index][state_index]),
                            float(host_states[sample_index][state_index]),
                            float(state_errors[sample_index][state_index]),
                        )
                    ),
                ]
            )

    summary = {
        "comparison_source": source,
        "hardware_validated": source == "esp32_serial",
        "model": str(model_path),
        "sample_period_s": sample_period,
        "initial_input": float(comparison["input"][0]),
        "sample_count": comparison["telemetry_count"],
        "input_event_count": comparison["input_event_count"],
        "duration_s": float(time_values[-1]),
        "validation_scope": (
            "ESP32 virtual-plant firmware" if source == "esp32_serial" else "offline replay"
        ),
        "output_rmse": comparison["output_rmse"],
        "output_max_abs_error": comparison["output_max_abs_error"],
        "state_rmse": comparison["state_rmse"],
        "state_max_abs_error": comparison["state_max_abs_error"],
    }
    summary_path = output_dir / "summary.json"
    summary_path.write_text(
        json.dumps(summary, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    import matplotlib.pyplot as plt

    figure, axes = plt.subplots(2, 1, sharex=True, figsize=(9, 6), layout="constrained")
    axes[0].plot(time_values, comparison["device_output"], label="Device")
    axes[0].plot(time_values, comparison["host_output"], "--", label="Host RK4")
    axes[0].set_ylabel("Output")
    axes[0].legend(loc="best")
    axes[1].plot(time_values, comparison["output_error"], label="Output error")
    for index in range(len(comparison["state_max_abs_error"])):
        axes[1].plot(
            time_values,
            state_errors[:, index],
            label=f"x{index + 1} error",
        )
    axes[1].set_xlabel("Time from first telemetry sample (s)")
    axes[1].set_ylabel("Device - host")
    axes[1].legend(loc="best")
    for axis in axes:
        axis.grid(True, alpha=0.25)
    figure.suptitle("ESP32 virtual-plant comparison")
    figure.savefig(output_dir / "comparison.png", dpi=160)
    plt.close(figure)


def _write_simulation_csv(
    output_path: Path,
    plant: StateSpacePlant,
    *,
    duration: float,
    sample_period: float,
    input_value: float,
) -> None:
    times, inputs, outputs, states = simulate_plant(
        plant,
        duration=duration,
        sample_period=sample_period,
        input_value=input_value,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as output_file:
        writer = csv.writer(output_file)
        header = [
            "time_s",
            "input",
            "output",
            *(f"x{index + 1}" for index in range(plant.state_count)),
        ]
        writer.writerow(header)
        for time_s, input_value, output, state in zip(
            times, inputs, outputs, states, strict=True
        ):
            writer.writerow([time_s, input_value, output, *state.tolist()])


def _validate_io_pin(pin: int, name: str) -> None:
    if name == "ADC_PIN" and 32 <= pin <= 39:
        return
    if name == "PWM_PIN" and 0 <= pin <= 33 and pin not in {
        0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 15
    }:
        return
    if name == "ADC_PIN":
        raise WorkflowError("ADC_PIN must be an ESP32 ADC1 GPIO (32-39).")
    raise WorkflowError(
        "PWM_PIN must be a usable ESP32 output GPIO (0-33), excluding pins "
        "reserved for flash, UART, or boot strapping."
    )


def render_firmware_config(
    *,
    mode: str,
    sample_period_us: int,
    telemetry_interval_us: int,
    virtual_input: float,
    adc_pin: int | None,
    pwm_pin: int | None,
    input_min: float,
    input_max: float,
    output_min: float,
    output_max: float,
) -> str:
    if mode not in {"virtual", "io"}:
        raise WorkflowError("Mode must be 'virtual' or 'io'.")
    if not 1 <= sample_period_us <= MAX_SAMPLE_PERIOD_US:
        raise WorkflowError(
            f"Sample period must be between 1 and {MAX_SAMPLE_PERIOD_US} "
            "microseconds."
        )
    if not sample_period_us <= telemetry_interval_us <= MAX_SAMPLE_PERIOD_US:
        raise WorkflowError(
            "Telemetry interval must be at least one sample period and no more "
            f"than {MAX_SAMPLE_PERIOD_US} microseconds."
        )
    values = {
        "virtual input": virtual_input,
        "input minimum": input_min,
        "input maximum": input_max,
        "output minimum": output_min,
        "output maximum": output_max,
    }
    for label, value in values.items():
        if not math.isfinite(value):
            raise WorkflowError(f"{label.capitalize()} must be finite.")
        if abs(value) > MAX_MCU_FLOAT:
            raise WorkflowError(
                f"{label.capitalize()} exceeds the ESP32 float32 range."
            )
    if input_min >= input_max:
        raise WorkflowError("Input minimum must be less than input maximum.")
    if output_min >= output_max:
        raise WorkflowError("Output minimum must be less than output maximum.")

    configured = mode == "io" and adc_pin is not None and pwm_pin is not None
    if mode == "io" and not configured:
        raise WorkflowError(
            "Real-I/O mode requires both --adc-pin and --pwm-pin; "
            "outputs remain disabled otherwise."
        )
    if configured:
        _validate_io_pin(adc_pin, "ADC_PIN")
        _validate_io_pin(pwm_pin, "PWM_PIN")
        if adc_pin == pwm_pin:
            raise WorkflowError("ADC and PWM pins must be different.")

    mode_virtual = 1 if mode == "virtual" else 0
    return (
        "#pragma once\n"
        "#include <stdint.h>\n\n"
        f"#define MODEL_MODE_VIRTUAL {mode_virtual}\n"
        f"#define IO_CONFIG_VALID {1 if configured else 0}\n"
        f"#define SAMPLE_PERIOD_US {sample_period_us}UL\n"
        f"#define TELEMETRY_INTERVAL_US {telemetry_interval_us}UL\n"
        f"#define VIRTUAL_INPUT_VALUE {_cpp_float(virtual_input)}\n"
        f"#define ADC_PIN {adc_pin if configured else -1}\n"
        f"#define PWM_PIN {pwm_pin if configured else -1}\n"
        f"#define INPUT_MIN {_cpp_float(input_min)}\n"
        f"#define INPUT_MAX {_cpp_float(input_max)}\n"
        f"#define OUTPUT_MIN {_cpp_float(output_min)}\n"
        f"#define OUTPUT_MAX {_cpp_float(output_max)}\n"
    )


def _run_openmodelica_check(model_path: Path, model_class: str | None) -> None:
    omc = shutil.which("omc")
    if omc is None:
        raise WorkflowError(
            "OpenModelica's 'omc' executable was not found on PATH. "
            "Install OpenModelica or omit --omc-check."
        )
    if model_class is None:
        content = model_path.read_text(encoding="utf-8")
        match = re.search(
            r"^\s*(?:model|block|class)\s+([A-Za-z_]\w*)",
            content,
            re.MULTILINE,
        )
        if match is None:
            raise WorkflowError(
                "Could not infer a Modelica class name; pass --model-class."
            )
        model_class = match.group(1)
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", model_class):
        raise WorkflowError("Model class must be a qualified Modelica identifier.")

    model_string = str(model_path.resolve()).replace("\\", "\\\\").replace('"', '\\"')
    with tempfile.TemporaryDirectory(prefix="pycircuits-omc-") as temp_dir:
        script = Path(temp_dir) / "check.mos"
        script.write_text(
            f'loadFile("{model_string}");\n'
            f"checkModel({model_class});\n"
            "getErrorString();\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [omc, str(script)],
            cwd=model_path.resolve().parent,
            check=False,
            capture_output=True,
            text=True,
        )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    if (
        result.returncode != 0
        or re.search(r"\b[1-9]\d*\s+errors?\b", output)
        or re.search(r"\bError:", output, re.IGNORECASE)
    ):
        raise WorkflowError(
            "OpenModelica checkModel failed:\n" + (output.strip() or "No output")
        )
    print(output.strip() or f"OpenModelica checkModel passed for {model_class}.")


def build_model(
    model_path: Path,
    *,
    model_class: str,
    artifacts_dir: Path | None = None,
) -> Path:
    """Run OpenModelica buildModel() in an isolated, persistent per-model folder."""
    omc = shutil.which("omc")
    if omc is None:
        raise WorkflowError(
            "OpenModelica's 'omc' executable was not found on PATH. "
            "Install OpenModelica before running the omc-build command."
        )
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", model_class):
        raise WorkflowError("Model class must be a qualified Modelica identifier.")

    model_path = model_path.expanduser().resolve()
    if not model_path.is_file():
        raise WorkflowError(f"Model file does not exist: {model_path}")
    model_dir = (artifacts_dir or model_artifacts_dir(model_path)).expanduser().resolve()
    run_root = model_dir / "openmodelica" / "build-runs"
    run_root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=run_root))
    escaped_model = str(model_path).replace("\\", "\\\\").replace('"', '\\"')
    script_path = run_dir / "build.mos"
    script_path.write_text(
        f'loadFile("{escaped_model}");\n'
        f"buildModel({model_class});\n"
        "getErrorString();\n",
        encoding="utf-8",
    )
    try:
        result = subprocess.run(
            [omc, str(script_path)],
            cwd=run_dir,
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired as error:
        raise WorkflowError(
            "OpenModelica buildModel exceeded the 10-minute timeout. "
            f"Build artifacts are preserved in {run_dir}."
        ) from error
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    if (
        result.returncode != 0
        or re.search(r"\b[1-9]\d*\s+errors?\b", output)
        or re.search(r"\bError:", output, re.IGNORECASE)
    ):
        raise WorkflowError(
            "OpenModelica buildModel failed; build artifacts are preserved in "
            f"{run_dir}:\n" + (output.strip() or "No compiler output")
        )
    return run_dir


def linearize_model(
    model_path: Path,
    *,
    model_class: str,
    output_path: Path | None = None,
    artifacts_dir: Path | None = None,
    start_time: float = 0.0,
    stop_time: float = 1.0,
    intervals: int = 500,
) -> Path:
    """Run OpenModelica linearize() and export its supported state-space model."""
    omc = shutil.which("omc")
    if omc is None:
        raise WorkflowError(
            "OpenModelica's 'omc' executable was not found on PATH. "
            "Install OpenModelica before running the linearize command."
        )
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", model_class):
        raise WorkflowError("Model class must be a qualified Modelica identifier.")
    if not math.isfinite(start_time) or not math.isfinite(stop_time):
        raise WorkflowError("Linearization times must be finite.")
    if start_time >= stop_time:
        raise WorkflowError("Linearization stop time must be after start time.")
    if intervals < 1:
        raise WorkflowError("Linearization intervals must be a positive integer.")

    model_path = model_path.expanduser().resolve()
    model_dir = (artifacts_dir or model_artifacts_dir(model_path)).expanduser().resolve()
    if output_path is None:
        class_name = model_class.rsplit(".", 1)[-1]
        output_path = model_dir / "linearized" / f"{class_name}_linearized.mo"
    output_path = output_path.expanduser().resolve()
    if not model_path.is_file():
        raise WorkflowError(f"Model file does not exist: {model_path}")
    if output_path == model_path:
        raise WorkflowError("Linearized output must not overwrite the source model.")
    escaped_model = str(model_path).replace("\\", "\\\\").replace('"', '\\"')

    run_root = model_dir / "openmodelica" / "linearize-runs"
    run_root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=run_root))
    script_path = run_dir / "linearize.mos"
    script_path.write_text(
        f'loadFile("{escaped_model}");\n'
        f"linearize({model_class}, startTime={start_time:.17g}, "
        f"stopTime={stop_time:.17g}, numberOfIntervals={intervals});\n"
        "getErrorString();\n",
        encoding="utf-8",
    )
    try:
        result = subprocess.run(
            [omc, str(script_path)],
            cwd=run_dir,
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired as error:
        raise WorkflowError(
            f"OpenModelica linearization exceeded the 10-minute timeout. "
            f"Run artifacts are preserved in {run_dir}."
        ) from error
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    if (
        result.returncode != 0
        or re.search(r"\b[1-9]\d*\s+errors?\b", output)
        or re.search(r"\bError:", output, re.IGNORECASE)
    ):
        raise WorkflowError(
            "OpenModelica linearization failed; run artifacts are preserved in "
            f"{run_dir}:\n" + (output.strip() or "No compiler output")
        )

    candidates: list[Path] = []
    for candidate in run_dir.rglob("*.mo"):
        if candidate == script_path:
            continue
        try:
            matrices = parse_linearized_model(candidate)
        except (OSError, ValueError):
            continue
        if matrices[0] is not None:
            candidates.append(candidate)

    if len(candidates) != 1:
        found = ", ".join(candidate.name for candidate in candidates) or "none"
        detail = output.strip()
        raise WorkflowError(
            "Could not identify one OpenModelica linearized .mo artifact "
            f"(found: {found}). The model may not have linearizable states "
            "or OpenModelica may have changed its output format. Run artifacts "
            f"are preserved in {run_dir}."
            + (f"\nOpenModelica output:\n{detail}" if detail else "")
        )

    artifact = candidates[0]
    try:
        load_deployable_plant(artifact)
    except WorkflowError as error:
        raise WorkflowError(
            "OpenModelica produced a linearized model, but it does not fit "
            f"the ESP32 SISO profile: {error} Run artifacts are preserved in "
            f"{run_dir}."
        ) from error
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(artifact.read_text(encoding="utf-8"), encoding="utf-8")

    return output_path


def _run_platformio(project_dir: Path, *, upload_port: str | None = None) -> None:
    pio = shutil.which("pio")
    if pio is None:
        raise WorkflowError(
            "PlatformIO CLI ('pio') was not found on PATH. Install PlatformIO "
            "Core, then rerun the workflow."
        )
    command = [pio, "run", "--project-dir", str(project_dir)]
    if upload_port is not None:
        command.extend(["--target", "upload", "--upload-port", upload_port])
    print("$ " + " ".join(command))
    result = subprocess.run(command, cwd=project_dir.parent, check=False)
    if result.returncode != 0:
        action = "upload" if upload_port is not None else "build"
        raise WorkflowError(f"PlatformIO {action} failed with exit code {result.returncode}.")


def _positive_period_us(sample_period: float) -> int:
    if not math.isfinite(sample_period) or sample_period <= 0:
        raise WorkflowError("Sample period must be a finite positive number.")
    sample_period_us = round(sample_period * 1_000_000)
    if not 1 <= sample_period_us <= MAX_SAMPLE_PERIOD_US:
        raise WorkflowError(
            f"Sample period must round to 1..{MAX_SAMPLE_PERIOD_US} microseconds."
        )
    return sample_period_us


def _telemetry_interval_us(interval: float, sample_period_us: int) -> int:
    if not math.isfinite(interval) or interval <= 0:
        raise WorkflowError("Telemetry interval must be a finite positive number.")
    interval_us = round(interval * 1_000_000)
    if not sample_period_us <= interval_us <= MAX_SAMPLE_PERIOD_US:
        raise WorkflowError(
            "Telemetry interval must be at least one sample period and no more "
            f"than {MAX_SAMPLE_PERIOD_US} microseconds."
        )
    return interval_us


def _add_model_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--model",
        type=Path,
        required=True,
        help="Linearized Modelica .mo file",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        help=(
            "Generated PlatformIO project directory "
            "(default: this model's outputs/modelica folder)"
        ),
    )
    parser.add_argument("--mode", choices=("virtual", "io"), default="virtual")
    parser.add_argument("--sample-period", type=float, default=0.001, help="Seconds")
    parser.add_argument(
        "--telemetry-period",
        type=float,
        default=0.1,
        help="Seconds between serial telemetry packets",
    )
    parser.add_argument("--virtual-input", type=float, default=1.0)
    parser.add_argument("--adc-pin", type=int)
    parser.add_argument("--pwm-pin", type=int)
    parser.add_argument("--input-min", type=float, default=0.0)
    parser.add_argument("--input-max", type=float, default=3.3)
    parser.add_argument("--output-min", type=float, default=0.0)
    parser.add_argument("--output-max", type=float, default=3.3)
    parser.add_argument(
        "--omc-check",
        action="store_true",
        help="Also run OpenModelica checkModel() on the input class",
    )
    parser.add_argument("--model-class", help="Class name for --omc-check")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate a linearized Modelica .mo model and build safe ESP32 "
            "firmware with PlatformIO."
        )
    )
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="Check the SISO state-space model")
    validate.add_argument("--model", type=Path, required=True)
    validate.add_argument("--omc-check", action="store_true")
    validate.add_argument("--model-class")

    linearize = commands.add_parser(
        "linearize",
        help="Linearize a graphical Modelica model and export state-space .mo",
    )
    linearize.add_argument(
        "--model",
        type=Path,
        required=True,
        help="Source Modelica .mo",
    )
    linearize.add_argument(
        "--model-class",
        required=True,
        help="Modelica class to linearize",
    )
    linearize.add_argument(
        "--output",
        type=Path,
        help="Output linearized .mo (default: this model's artifacts folder)",
    )
    linearize.add_argument("--start-time", type=float, default=0.0, help="Seconds")
    linearize.add_argument("--stop-time", type=float, default=1.0, help="Seconds")
    linearize.add_argument("--intervals", type=int, default=500)

    omc_build = commands.add_parser(
        "omc-build",
        help="Run OpenModelica buildModel() in a per-model artifacts folder",
    )
    omc_build.add_argument("--model", type=Path, required=True, help="Source Modelica .mo")
    omc_build.add_argument(
        "--model-class",
        required=True,
        help="Modelica class to build",
    )

    simulate = commands.add_parser(
        "simulate",
        help="Simulate the supported SISO model on the host and write CSV",
    )
    simulate.add_argument("--model", type=Path, required=True)
    simulate.add_argument("--duration", type=float, default=1.0, help="Seconds")
    simulate.add_argument("--sample-period", type=float, default=0.001, help="Seconds")
    simulate.add_argument("--input", type=float, default=1.0, help="Constant model input")
    simulate.add_argument(
        "--output",
        type=Path,
        help="CSV output path (default: this model's artifacts folder)",
    )

    deploy = commands.add_parser(
        "deploy",
        help="Generate model headers and build; upload only when --upload is given",
    )
    _add_model_arguments(deploy)
    deploy.add_argument("--prepare-only", action="store_true", help="Generate headers only")
    deploy.add_argument("--upload", action="store_true", help="Explicitly flash firmware")
    deploy.add_argument("--port", help="Serial port; required with --upload")
    monitor = commands.add_parser("monitor", help="Print validated ESP32 telemetry")
    monitor.add_argument("--port", required=True, help="Serial port")
    monitor.add_argument("--baudrate", type=int, default=115200)
    hil_compare = commands.add_parser(
        "hil-compare",
        help="Compare virtual ESP32 telemetry with the host RK4 model",
    )
    hil_compare.add_argument("--model", type=Path, required=True)
    source = hil_compare.add_mutually_exclusive_group(required=True)
    source.add_argument("--port", help="ESP32 serial port")
    source.add_argument(
        "--telemetry-file",
        type=Path,
        help="Replay a saved ESP32 JSON-lines telemetry capture",
    )
    hil_compare.add_argument("--baudrate", type=int, default=115200)
    hil_compare.add_argument(
        "--duration",
        type=float,
        default=5.0,
        help="Seconds of telemetry to capture from the first report (serial mode)",
    )
    hil_compare.add_argument(
        "--sample-period",
        type=float,
        default=0.001,
        help="Firmware RK4 period in seconds; must match the deployed build",
    )
    hil_compare.add_argument("--expected-input", type=float)
    hil_compare.add_argument(
        "--input-sequence",
        type=Path,
        help=(
            "JSON array of {time_s, value} input changes relative to the first "
            "telemetry sample (serial mode only)"
        ),
    )
    hil_compare.add_argument(
        "--output-dir",
        type=Path,
        help="Artifact folder (default: model's outputs/modelica folder)",
    )
    return parser


def _monitor(port: str, baudrate: int) -> None:
    if baudrate <= 0:
        raise WorkflowError("Baud rate must be a positive integer.")
    try:
        from pycircuits_sim.hardware import HILRunner
    except ImportError as error:
        raise WorkflowError(
            "Telemetry monitoring requires the project and its hardware extra. "
            "Install with 'python -m pip install -e \".[hardware]\"'."
        ) from error

    def show_message(message: dict[str, object]) -> None:
        print(message, flush=True)

    runner = HILRunner(port=port, baudrate=baudrate, on_message=show_message)
    try:
        runner.start()
    except RuntimeError as error:
        raise WorkflowError(str(error)) from error
    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        runner.stop()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "monitor":
            _monitor(args.port, args.baudrate)
            return 0

        model_path = args.model.expanduser().resolve()
        if not model_path.is_file():
            raise WorkflowError(f"Model file does not exist: {model_path}")
        if args.command == "linearize":
            output_path = linearize_model(
                model_path,
                model_class=args.model_class,
                output_path=args.output,
                start_time=args.start_time,
                stop_time=args.stop_time,
                intervals=args.intervals,
            )
            print(f"Exported linearized model to {output_path}.")
            return 0
        if args.command == "omc-build":
            build_dir = build_model(model_path, model_class=args.model_class)
            print(f"OpenModelica buildModel artifacts are in {build_dir}.")
            return 0
        if getattr(args, "omc_check", False):
            _run_openmodelica_check(model_path, args.model_class)
        plant = load_deployable_plant(model_path)

        if args.command == "validate":
            print(
                f"Valid SISO state-space model: {plant.state_count} states, "
                "one input, one output."
            )
            return 0
        if args.command == "simulate":
            output_path = (
                args.output.expanduser().resolve()
                if args.output is not None
                else model_artifacts_dir(model_path) / "simulation.csv"
            )
            _write_simulation_csv(
                output_path,
                plant,
                duration=args.duration,
                sample_period=args.sample_period,
                input_value=args.input,
            )
            print(f"Wrote {output_path}.")
            return 0
        if args.command == "hil-compare":
            sample_period_us = _positive_period_us(args.sample_period)
            sample_period = sample_period_us / 1_000_000.0
            if not math.isfinite(args.duration) or args.duration <= 0:
                raise WorkflowError("Capture duration must be finite and positive.")
            if args.duration / sample_period > MAX_SIMULATION_SAMPLES:
                raise WorkflowError(
                    "Capture duration exceeds the host simulation sample limit."
                )
            if args.baudrate <= 0:
                raise WorkflowError("Baud rate must be a positive integer.")
            if args.expected_input is not None and not math.isfinite(args.expected_input):
                raise WorkflowError("Expected input must be finite.")

            if args.telemetry_file is not None:
                if args.input_sequence is not None:
                    raise WorkflowError(
                        "--input-sequence is only used during serial capture; "
                        "saved captures contain their own input acknowledgements."
                    )
                telemetry_path = args.telemetry_file.expanduser().resolve()
                telemetry = _read_telemetry_file(telemetry_path)
                source = "telemetry_file_replay"
            else:
                input_sequence = (
                    _read_input_sequence(args.input_sequence.expanduser().resolve())
                    if args.input_sequence is not None
                    else []
                )
                if (
                    input_sequence
                    and input_sequence[-1][0] >= args.duration
                ):
                    raise WorkflowError(
                        "Every input-sequence time must be less than the capture duration."
                    )
                if input_sequence and args.expected_input is not None:
                    raise WorkflowError(
                        "--expected-input cannot be combined with --input-sequence."
                    )
                telemetry = _capture_telemetry(
                    port=args.port,
                    baudrate=args.baudrate,
                    duration=args.duration,
                    input_sequence=input_sequence,
                )
                source = "esp32_serial"
            comparison = compare_telemetry(
                plant,
                telemetry,
                sample_period=sample_period,
                expected_input=args.expected_input,
            )
            output_dir = (
                args.output_dir.expanduser().resolve()
                if args.output_dir is not None
                else model_artifacts_dir(model_path) / "hil-validation"
            )
            _write_hil_comparison(
                output_dir,
                model_path,
                telemetry,
                comparison,
                sample_period=sample_period,
                source=source,
            )
            print(
                f"Compared {comparison['telemetry_count']} virtual telemetry samples "
                f"and {comparison['input_event_count']} acknowledged input changes; "
                f"output RMSE={comparison['output_rmse']:.6g}, "
                f"max |error|={comparison['output_max_abs_error']:.6g}."
            )
            print(f"Wrote telemetry, CSV, summary, and plot to {output_dir}.")
            if source != "esp32_serial":
                print("Replay only: this result does not validate physical ESP32 hardware.")
            return 0

        if args.upload and not args.port:
            raise WorkflowError("--upload requires an explicit --port.")
        if args.prepare_only and args.upload:
            raise WorkflowError("--prepare-only cannot be combined with --upload.")

        project_dir = (
            args.project_dir.expanduser().resolve()
            if args.project_dir is not None
            else model_artifacts_dir(model_path) / "firmware"
        )
        if project_dir == DEFAULT_PROJECT_DIR.resolve():
            raise WorkflowError(
                "The checked-in PlantHILProject is a firmware template. "
                "Builds must use a per-model output directory, not the template."
            )
        project_dir.mkdir(parents=True, exist_ok=True)
        source_dir = project_dir / "src"
        source_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DEFAULT_PROJECT_DIR / "platformio.ini", project_dir / "platformio.ini")
        shutil.copy2(DEFAULT_PROJECT_DIR / "src" / "main.cpp", source_dir / "main.cpp")
        sample_period_us = _positive_period_us(args.sample_period)
        telemetry_interval_us = _telemetry_interval_us(
            args.telemetry_period,
            sample_period_us,
        )
        model_header = render_model_header(plant)
        firmware_config = render_firmware_config(
            mode=args.mode,
            sample_period_us=sample_period_us,
            telemetry_interval_us=telemetry_interval_us,
            virtual_input=args.virtual_input,
            adc_pin=args.adc_pin,
            pwm_pin=args.pwm_pin,
            input_min=args.input_min,
            input_max=args.input_max,
            output_min=args.output_min,
            output_max=args.output_max,
        )
        (source_dir / "plant_model.h").write_text(model_header, encoding="utf-8")
        (source_dir / "firmware_config.h").write_text(
            firmware_config,
            encoding="utf-8",
        )
        print(
            f"Prepared {plant.state_count}-state {args.mode} firmware in "
            f"{project_dir}."
        )

        if args.prepare_only:
            return 0
        _run_platformio(
            project_dir,
            upload_port=args.port if args.upload else None,
        )
        return 0
    except (OSError, WorkflowError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
