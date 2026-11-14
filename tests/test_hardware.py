import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from pycircuits_sim.hardware import HILRunner
from pycircuits_sim.hardware.telemetry import encode_input_command


class HILRunnerTests(unittest.TestCase):
    def test_sends_firmware_set_input_command(self):
        serial_port = Mock(is_open=True)
        serial_port.write.return_value = len(encode_input_command(1.25))
        runner = HILRunner("/dev/test")
        runner._serial_lib = SimpleNamespace(Serial=Mock(return_value=serial_port))

        self.assertEqual(runner.send_input(1.25), len(encode_input_command(1.25)))
        serial_port.write.assert_called_once_with(encode_input_command(1.25))

    def test_start_passes_valid_telemetry_to_callback(self):
        received = []
        telemetry = (
            b'{"type":"telemetry","timestamp_us":42,"input":0.5,'
            b'"output":1.0,"mode":"virtual","states":[0.25]}\n'
        )
        serial_port = Mock(is_open=True)
        lines = [telemetry]
        serial_port.readline.side_effect = lambda: lines.pop(0) if lines else b""
        delivered = threading.Event()

        def on_message(message):
            received.append(message)
            delivered.set()

        runner = HILRunner("/dev/test", on_message=on_message)
        runner._serial_lib = SimpleNamespace(Serial=Mock(return_value=serial_port))

        try:
            runner.start()
            self.assertTrue(delivered.wait(timeout=1.0))
            self.assertEqual(received[0]["timestamp_us"], 42)
            self.assertEqual(received[0]["states"], [0.25])
        finally:
            runner.stop()
        serial_port.close.assert_called_once()

    def test_missing_pyserial_has_install_hint(self):
        runner = HILRunner("/dev/test")
        runner._serial_lib = None

        with self.assertRaisesRegex(RuntimeError, r"\[hardware\]"):
            runner.start()


if __name__ == "__main__":
    unittest.main()
