from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from OpenModelicaFiles.modelica_parser import (
    parse_linearized_initial_state,
    parse_linearized_model,
)
from OpenModelicaFiles.modelica_workflow import (
    StateSpacePlant,
    WorkflowError,
    _capture_telemetry,
    _read_input_sequence,
    build_model,
    compare_telemetry,
    linearize_model,
    load_deployable_plant,
    main,
    model_artifacts_dir,
    render_firmware_config,
    render_model_header,
    simulate_plant,
)
from pycircuits_sim.hardware.telemetry import (
    encode_input_command,
    parse_telemetry_line,
)

MODEL_TEXT = """\
model DeployablePlant
  parameter Integer n = 2 "number of states";
  parameter Integer m = 1 "number of inputs";
  parameter Integer p = 1 "number of outputs";
  parameter Real x0[n] = {0.25, -0.5};
  parameter Real A[n, n] = [-1.0, 0.0; 0.0, -2.0];
  parameter Real B[n, m] = {1.0; 0.5};
  parameter Real C[p, n] = [1.0, 0.0];
  parameter Real D[p, m] = zeros(p, m);
end DeployablePlant;
"""


class ModelicaParserTests(unittest.TestCase):
    def test_reads_modelica_matrix_literals_and_zero_dimensions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "plant.mo"
            path.write_text(MODEL_TEXT, encoding="utf-8")

            matrices = parse_linearized_model(path)
            initial_state = parse_linearized_initial_state(path, 2)
            plant = load_deployable_plant(path)

        A, B, C, D = matrices
        np.testing.assert_array_equal(A, [[-1.0, 0.0], [0.0, -2.0]])
        np.testing.assert_array_equal(B, [[1.0], [0.5]])
        np.testing.assert_array_equal(C, [[1.0, 0.0]])
        np.testing.assert_array_equal(D, [[0.0]])
        np.testing.assert_array_equal(initial_state, [0.25, -0.5])
        _, _, outputs, states = simulate_plant(
            plant,
            duration=0.01,
            sample_period=0.01,
            input_value=0.0,
        )
        np.testing.assert_array_equal(states[0], [0.25, -0.5])
        self.assertEqual(outputs[0], 0.25)

    def test_missing_initial_state_defaults_to_zero(self):
        source = MODEL_TEXT.replace("  parameter Real x0[n] = {0.25, -0.5};\n", "")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "plant.mo"
            path.write_text(source, encoding="utf-8")

            initial_state = parse_linearized_initial_state(path, 2)

        np.testing.assert_array_equal(initial_state, [0.0, 0.0])

    def test_normalizes_single_state_linearizer_matrices(self):
        source = """\
model OneState
  parameter Integer n = 1 "number of states";
  parameter Integer m = 1 "number of inputs";
  parameter Integer p = 1 "number of outputs";
  parameter Real x0[n] = {0};
  parameter Real A[n, n] = [-20];
  parameter Real B[n, m] = [20];
  parameter Real C[p, n] = [1];
  parameter Real D[p, m] = [0];
end OneState;
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "one_state.mo"
            path.write_text(source, encoding="utf-8")
            plant = load_deployable_plant(path)

        self.assertEqual(plant.A.shape, (1, 1))
        self.assertEqual(plant.B.shape, (1, 1))
        self.assertEqual(plant.C.shape, (1, 1))
        self.assertEqual(plant.D.shape, (1, 1))

    def test_rejects_non_deployable_zero_input_linearization(self):
        content = MODEL_TEXT.replace("m = 1", "m = 0")
        content = content.replace("{1.0; 0.5}", "zeros(n, m)")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "no_input.mo"
            path.write_text(content, encoding="utf-8")

            with self.assertRaisesRegex(WorkflowError, "B must have shape"):
                load_deployable_plant(path)


class FirmwareGenerationTests(unittest.TestCase):
    def test_generates_model_and_safe_virtual_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "plant.mo"
            path.write_text(MODEL_TEXT, encoding="utf-8")
            plant = load_deployable_plant(path)

        model_header = render_model_header(plant)
        config = render_firmware_config(
            mode="virtual",
            sample_period_us=1_000,
            telemetry_interval_us=100_000,
            virtual_input=1.0,
            adc_pin=None,
            pwm_pin=None,
            input_min=0.0,
            input_max=3.3,
            output_min=0.0,
            output_max=3.3,
        )
        self.assertIn("MODEL_STATE_COUNT = 2", model_header)
        self.assertIn("1.0f", model_header)
        self.assertIn("MODEL_X0[MODEL_STATE_COUNT] = {0.25f, -0.5f}", model_header)
        self.assertIn("#define MODEL_MODE_VIRTUAL 1", config)
        self.assertIn("#define IO_CONFIG_VALID 0", config)
        self.assertIn("#define PWM_PIN -1", config)

    def test_real_io_requires_valid_distinct_pins(self):
        options = {
            "mode": "io",
            "sample_period_us": 1_000,
            "telemetry_interval_us": 100_000,
            "virtual_input": 0.0,
            "adc_pin": None,
            "pwm_pin": None,
            "input_min": 0.0,
            "input_max": 3.3,
            "output_min": 0.0,
            "output_max": 3.3,
        }
        with self.assertRaisesRegex(WorkflowError, "requires both"):
            render_firmware_config(**options)

        options.update(adc_pin=32, pwm_pin=32)
        with self.assertRaisesRegex(WorkflowError, "different"):
            render_firmware_config(**options)
        options.update(adc_pin=34, pwm_pin=6)
        with self.assertRaisesRegex(WorkflowError, "reserved"):
            render_firmware_config(**options)

    def test_prepare_only_writes_headers_without_platformio(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model_path = root / "plant.mo"
            model_path.write_text(MODEL_TEXT, encoding="utf-8")
            project = root / "pio"
            source = project / "src"
            source.mkdir(parents=True)

            result = main([
                "deploy",
                "--model",
                str(model_path),
                "--project-dir",
                str(project),
                "--prepare-only",
            ])

            self.assertEqual(result, 0)
            self.assertTrue((source / "plant_model.h").is_file())
            self.assertTrue((source / "firmware_config.h").is_file())
            self.assertTrue((source / "main.cpp").is_file())
            self.assertTrue((project / "platformio.ini").is_file())
            self.assertFalse((project / ".pio").exists())

    def test_default_deploy_builds_in_per_model_artifacts_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model_path = root / "plant.mo"
            model_path.write_text(MODEL_TEXT, encoding="utf-8")
            output_root = root / "outputs" / "modelica"

            with patch(
                "OpenModelicaFiles.modelica_workflow.MODEL_ARTIFACTS_ROOT",
                output_root,
            ):
                result = main([
                    "deploy",
                    "--model",
                    str(model_path),
                    "--prepare-only",
                ])
                artifacts_dir = model_artifacts_dir(model_path)

            self.assertEqual(result, 0)
            self.assertTrue(
                (artifacts_dir / "firmware" / "src" / "plant_model.h").is_file()
            )
            self.assertTrue(
                (artifacts_dir / "firmware" / "src" / "main.cpp").is_file()
            )
            self.assertTrue(
                (artifacts_dir / "firmware" / "platformio.ini").is_file()
            )
            self.assertNotEqual(artifacts_dir / "firmware", Path(__file__).parent)

    def test_build_model_keeps_openmodelica_outputs_in_per_run_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model_path = root / "plant.mo"
            model_path.write_text("model Plant end Plant;", encoding="utf-8")
            artifacts_dir = root / "per-plant"

            def fake_run(command, *, cwd, **kwargs):
                (Path(cwd) / "Plant.c").write_text("/* generated */", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="built", stderr="")

            with (
                patch("OpenModelicaFiles.modelica_workflow.shutil.which", return_value="/usr/bin/omc"),
                patch("OpenModelicaFiles.modelica_workflow.subprocess.run", side_effect=fake_run),
            ):
                run_dir = build_model(
                    model_path,
                    model_class="Plant",
                    artifacts_dir=artifacts_dir,
                )

            self.assertTrue(run_dir.is_relative_to(artifacts_dir))
            self.assertTrue((run_dir / "build.mos").is_file())
            self.assertTrue((run_dir / "Plant.c").is_file())

    def test_simulate_writes_state_and_output_columns(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model_path = root / "plant.mo"
            model_path.write_text(MODEL_TEXT, encoding="utf-8")
            output_path = root / "simulation.csv"

            result = main([
                "simulate",
                "--model",
                str(model_path),
                "--duration",
                "0.02",
                "--sample-period",
                "0.01",
                "--output",
                str(output_path),
            ])

            self.assertEqual(result, 0)
            rows = output_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(rows[0], "time_s,input,output,x1,x2")
            self.assertEqual(len(rows), 4)

    def test_linearize_exports_supported_omc_artifact(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "graphical_plant.mo"
            source.write_text("model GraphicalPlant end GraphicalPlant;", encoding="utf-8")
            output = root / "generated" / "linearized.mo"

            def fake_run(command, *, cwd, **kwargs):
                artifact = Path(cwd) / "GraphicalPlant_linearized_model.mo"
                artifact.write_text(MODEL_TEXT, encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch("OpenModelicaFiles.modelica_workflow.shutil.which", return_value="/usr/bin/omc"),
                patch("OpenModelicaFiles.modelica_workflow.subprocess.run", side_effect=fake_run),
            ):
                result = linearize_model(
                    source,
                    model_class="GraphicalPlant",
                    output_path=output,
                    artifacts_dir=root / "omc-artifacts",
                )

            self.assertEqual(result, output)
            self.assertEqual(output.read_text(encoding="utf-8"), MODEL_TEXT)
            run_dirs = list((root / "omc-artifacts" / "openmodelica" / "linearize-runs").iterdir())
            self.assertEqual(len(run_dirs), 1)
            self.assertTrue((run_dirs[0] / "linearize.mos").is_file())
            self.assertTrue((run_dirs[0] / "GraphicalPlant_linearized_model.mo").is_file())


class TelemetryProtocolTests(unittest.TestCase):
    def test_validates_firmware_telemetry_and_encodes_input_command(self):
        message = parse_telemetry_line(
            b'{"type":"telemetry","timestamp_us":1234,"input":0.5,'
            b'"output":1.0,"mode":"virtual","states":[0.25,-0.5]}\n'
        )
        self.assertEqual(message["states"], [0.25, -0.5])
        self.assertEqual(
            encode_input_command(2.0),
            b'{"type": "set_input", "value": 2.0}\n',
        )

    def test_rejects_malformed_or_non_finite_telemetry(self):
        with self.assertRaisesRegex(ValueError, "Invalid telemetry"):
            parse_telemetry_line(b"not-json")
        with self.assertRaisesRegex(ValueError, "finite"):
            parse_telemetry_line(
                b'{"type":"telemetry","timestamp_us":1,"input":NaN,'
                b'"output":0,"mode":"virtual","states":[0]}\n'
            )
        with self.assertRaisesRegex(ValueError, "finite"):
            encode_input_command(float("nan"))

    def test_validates_input_acknowledgement(self):
        message = parse_telemetry_line(
            b'{"type":"input_ack","timestamp_us":1234,"value":0.5}\n'
        )
        self.assertEqual(message["value"], 0.5)
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            parse_telemetry_line(
                b'{"type":"input_ack","timestamp_us":1,"value":NaN}\n'
            )
        with self.assertRaisesRegex(ValueError, "uint32"):
            parse_telemetry_line(
                b'{"type":"input_ack","timestamp_us":4294967296,"value":1}\n'
            )

    def test_reads_strictly_increasing_input_sequence(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "sequence.json"
            path.write_text(
                '[{"time_s":0,"value":0},{"time_s":1,"value":1}]',
                encoding="utf-8",
            )
            self.assertEqual(_read_input_sequence(path), [(0.0, 0.0), (1.0, 1.0)])

            path.write_text(
                '[{"time_s":0,"value":0},{"time_s":0,"value":1}]',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(WorkflowError, "strictly increasing"):
                _read_input_sequence(path)

    def test_replays_saved_telemetry_and_writes_comparison_artifacts(self):
        project_root = Path(__file__).resolve().parents[1]
        model = project_root / "OpenModelicaFiles" / "esp32_demo.mo"
        capture = project_root / "examples" / "hil_demo_telemetry.jsonl"
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir) / "comparison"
            result = main([
                "hil-compare",
                "--model",
                str(model),
                "--telemetry-file",
                str(capture),
                "--output-dir",
                str(output_dir),
                "--expected-input",
                "1",
            ])

            self.assertEqual(result, 0)
            for name in ("telemetry.jsonl", "comparison.csv", "comparison.png", "summary.json"):
                self.assertTrue((output_dir / name).is_file())
            summary = json.loads(
                (output_dir / "summary.json").read_text(encoding="utf-8")
            )
            self.assertFalse(summary["hardware_validated"])
            self.assertEqual(summary["sample_count"], 4)
            self.assertLess(summary["output_max_abs_error"], 1e-5)

    def test_replays_acknowledged_virtual_input_sequence(self):
        plant = StateSpacePlant(
            A=np.array([[-1.0]]),
            B=np.array([[1.0]]),
            C=np.array([[1.0]]),
            D=np.array([[0.0]]),
            initial_state=np.array([0.0]),
        )
        messages = [
            {"type": "telemetry", "timestamp_us": 100_000, "input": 0.0,
             "output": 0.0, "mode": "virtual", "states": [0.0]},
            {"type": "telemetry", "timestamp_us": 200_000, "input": 0.0,
             "output": 0.0, "mode": "virtual", "states": [0.0]},
            {"type": "input_ack", "timestamp_us": 250_000, "value": 1.0},
            {
                "type": "telemetry",
                "timestamp_us": 300_000,
                "input": 1.0,
                "output": 1.0 - np.exp(-0.05),
                "mode": "virtual",
                "states": [1.0 - np.exp(-0.05)],
            },
            {
                "type": "telemetry",
                "timestamp_us": 400_000,
                "input": 1.0,
                "output": 1.0 - np.exp(-0.15),
                "mode": "virtual",
                "states": [1.0 - np.exp(-0.15)],
            },
        ]

        result = compare_telemetry(plant, messages, sample_period=0.001)
        self.assertEqual(result["input_event_count"], 1)
        self.assertLess(result["output_max_abs_error"], 1e-6)

    def test_rejects_input_changes_without_matching_acknowledgements(self):
        plant = StateSpacePlant(
            A=np.array([[-1.0]]),
            B=np.array([[1.0]]),
            C=np.array([[1.0]]),
            D=np.array([[0.0]]),
            initial_state=np.array([0.0]),
        )
        messages = [
            {"type": "telemetry", "timestamp_us": 100_000, "input": 0.0,
             "output": 0.0, "mode": "virtual", "states": [0.0]},
            {"type": "telemetry", "timestamp_us": 200_000, "input": 1.0,
             "output": 0.0, "mode": "virtual", "states": [0.0]},
        ]
        with self.assertRaisesRegex(WorkflowError, "acknowledged"):
            compare_telemetry(plant, messages, sample_period=0.001)

    def test_captures_serial_input_acknowledgement_with_mock_runner(self):
        class FakeRunner:
            def __init__(self, *, port, baudrate, on_message):
                self.on_message = on_message

            def start(self):
                self.on_message(
                    {"type": "telemetry", "timestamp_us": 100_000, "input": 0.0,
                     "output": 0.0, "mode": "virtual", "states": [0.0]}
                )

            def send_input(self, value):
                self.on_message(
                    {"type": "input_ack", "timestamp_us": 150_000, "value": value}
                )
                self.on_message(
                    {"type": "telemetry", "timestamp_us": 200_000, "input": value,
                     "output": 0.0, "mode": "virtual", "states": [0.0]}
                )

            def stop(self):
                pass

        with patch("pycircuits_sim.hardware.HILRunner", FakeRunner):
            received = _capture_telemetry(
                port="mock",
                baudrate=115200,
                duration=0.1,
                input_sequence=[(0.0, 1.0)],
            )

        self.assertIn(
            {"type": "input_ack", "timestamp_us": 150_000, "value": 1.0},
            received,
        )


if __name__ == "__main__":
    unittest.main()
