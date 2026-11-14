# ESP32 Hardware-in-the-Loop architecture and limits

## What this HIL setup is

The ESP32 runs a numerical model of a plant. An external controller or
low-voltage test circuit can drive the model input and read its output:

```text
OMEdit graphical model (.mo)
        │
        ▼
OpenModelica linearize() ──► numeric A/B/C/D and x0
        │
        ▼
Python validates and emits portable model headers
        │
        ▼
PlatformIO builds isolated per-model firmware ──► ESP32
                                                   │
External controller output ─► protected ADC input ─► RK4 plant model
External controller input  ◄─ interface/filter ◄── PWM output
                                                   │
                                                   └── USB serial telemetry
                                                        to host monitor
```

In **virtual mode**, the firmware evolves the model using a configurable
serial-settable input. It does not read or drive GPIO; this is the safest
bring-up mode. In **real-I/O mode**, the ADC reading becomes the model input
and the model output becomes a PWM duty command. This lets a controller under
test interact with a simulated plant. It is not, by itself, a general-purpose
data-acquisition or actuator-control framework.

The board firmware uses the continuous explicit linear state-space equations
`dx/dt = A*x + B*u` and `y = C*x + D*u`, with a fixed-step RK4 integrator.
OpenModelica's full generated simulation C is not linked into the ESP32
firmware.

## Existing I/O path

- One scalar input is read from one classic ESP32 ADC1 pin (workflow accepts
  GPIO 32–39). A linear range mapping converts ADC counts to model units.
- One scalar output is clamped to the configured output range and mapped to
  an 8-bit PWM duty value. The current firmware uses Arduino `analogWrite`;
  PWM frequency/resolution are not exposed as workflow settings.
- Default sample interval is 1 ms; default telemetry interval is 100 ms at
  115200 baud. Serial JSON-lines reports timestamp, mode, input, output, and
  state vector. Virtual mode accepts `{"type":"set_input","value":1.25}`.
- Real-I/O builds require both distinct ADC and PWM pins and valid ranges.
  Virtual mode is the default, with no GPIO output enabled.
- PlatformIO project copies and compiler outputs are stored under the ignored
  per-model folder described in [BUILD.md](BUILD.md); one plant cannot overwrite
  another plant's generated headers.

## What kinds of physical systems can the model represent?

The equations can approximate many **low-order, continuous, locally linear**
systems when their response can be represented by no more than 16 states, one
input, and one output. Examples include:

- a small-signal RC/RL filter or a linearized electrical load;
- a mass-spring-damper or one-axis mechanical motion model;
- a first-order thermal process near a fixed operating temperature;
- a simplified pressure, level, or flow process near one operating point;
- a motor's linearized speed response, if the model's input/output are chosen
  appropriately and the driver/sensor interface is handled externally.

The ESP32 is simulating the **mathematical approximation**, not replacing the
physical system's equations with a full Modelica solver. A linearization is
local: nonlinear friction, saturation, switching, changing operating points,
and large excursions may make it inaccurate. Validate it against the original
Modelica simulation and the intended controller/test envelope.

The current deployment contract is:

- continuous-time, explicit linear state-space only;
- exactly one scalar input and one scalar output;
- 1–16 states;
- finite numeric A/B/C/D and optional finite x0 that fit 32-bit float;
- constant input in the host-side Python simulation; real-time ADC input or
  virtual serial input on the ESP32.

It does not currently deploy general nonlinear models, implicit DAEs,
algebraic loops, arbitrary Modelica component diagrams, discrete events or
zero-crossing logic, variable-step integration, MIMO systems, or general
Modelica libraries. The workflow does not automatically account for
quantization, sensor noise, dead zones, hysteresis, actuator delay, or
calibration in the mathematical plant.

## ESP32-specific engineering limits

- **Timing:** the current loop checks `micros()` cooperatively. It is not a
  hard-real-time scheduler or deadline guarantee. USB/serial work, interrupts,
  Wi-Fi/Bluetooth, flash activity, and other tasks can add jitter. Do not use
  it as a safety controller or assume a 1 ms setting is an exact cadence.
  High-frequency control (for example 20 kHz PWM/control) needs timer-driven
  execution, measured worst-case execution time, and likely a different
  real-time target.
- **Integrator stability:** RK4 uses a fixed step. Stiff or fast poles can
  require a much smaller step; the utility does not estimate a stable step or
  detect model stiffness in advance. Compare outputs at smaller time steps
  against OpenModelica and monitor for divergence.
- **Precision and range:** the firmware uses `float32`, not desktop double
  precision. Poorly scaled states/coefficients can lose accuracy or overflow.
- **Memory and compute:** the configured state cap is 16. The state and
  coefficient arrays are small at this size, but CPU cost increases with the
  square of the state count because matrix-vector products repeat during RK4.
  Measure timing on the selected ESP32 under the final telemetry and radio
  configuration.
- **ADC:** the code assumes a 12-bit reading mapped linearly to configured
  units. ADC accuracy, nonlinearity, attenuation limits, noise, and board
  layout vary. On classic ESP32, GPIO 34–39 are input-only; pin capability is
  board-specific. Never apply a signal above the board's allowed voltage.
- **PWM:** the code provides one PWM duty output, not a true analog output.
  Resolution is 8-bit in the current mapping; frequency is not configurable
  from the CLI. This is not sufficient for arbitrary DAC, servo, audio, or
  complementary motor-control requirements.
- **Fail-safe scope:** invalid firmware configuration keeps outputs disabled,
  and non-finite math stops the output/reset states. This is not a safety
  certification, independent watchdog design, or hardware emergency stop.

## Low-cost interface components and what they enable

Use modules only when their electrical levels and signal type match the
firmware's current ADC/PWM interface. Common low-cost pieces can improve a
bench setup:

| Component/interface | Example use | Current support and caveat |
|---|---|---|
| Potentiometer divider | Exercise a virtual/real analog plant input | Direct ADC input is possible with a suitable supply and common ground; do not exceed input limits. |
| Analog temperature sensor (e.g. TMP36/LM35) | Slow thermal response experiment | ADC reads voltage, not calibrated temperature; convert/scale externally or add sensor calibration code. |
| NTC thermistor + resistor divider | Thermal plant feedback | Nonlinear resistance-to-temperature conversion is not in the current firmware; use a conditioned/linearized signal or extend input conversion. |
| Analog Hall/current sensor module | Low-voltage current sensing | Check range, bandwidth, supply, isolation, and output voltage; many cheap modules are not isolated or accurate enough for mains. |
| RC low-pass filter | Smooth PWM into a low-bandwidth voltage for a controller input | Adds lag/ripple trade-off and output impedance; buffer it if the receiving input loads it. It is not a power DAC. |
| Logic-level MOSFET module | Switch a small DC load from PWM | Requires an appropriate gate driver, flyback protection for inductive loads, current/thermal ratings, and separate supply design. |
| TB6612FNG / DRV8833 motor driver | Low-voltage DC motor bench tests | These typically need direction/enable signals in addition to PWM; current firmware exposes only one PWM output. Use a fixed-direction interface or extend the GPIO API first. |
| Relay module | Slow on/off experiments | Not suitable for fast control loops; verify isolation and coil/load ratings. |
| ADS1115, INA219, MCP4725, HX711, I2C/SPI encoder | Higher-resolution ADC, current/voltage readout, DAC, load cell, encoder | Not supported by the present single-ADC/single-PWM firmware. They need explicit bus drivers, timing, configuration, and tests. |

For a robust setup, add a small interface board with input divider/buffer,
RC filtering where appropriate, current limiting, reverse-polarity and
transient protection, and an isolated interface if grounds cannot safely be
shared. Use a separate properly rated driver for loads. Add a fuse,
independent hardware enable/kill switch, and current/temperature limits for
actuator experiments. Never connect mains or high-energy power electronics
directly to an ESP32 or breadboard; use qualified isolation and supervision.

## Suggested staged bring-up

1. **Desktop reference:** validate the Modelica class in OMEdit, linearize at
   the intended operating point, and compare host RK4 results with the
   OpenModelica response at multiple step sizes.
2. **Firmware build:** use `--mode virtual --prepare-only`, inspect that
   model's generated matrices/config in `outputs/modelica/<plant>/firmware/`,
   then build without upload.
3. **Virtual hardware smoke test:** flash only with explicit `--upload` and a
   confirmed USB port. Open the serial monitor; check that telemetry has the
   expected mode, finite values, sample progression, and convergence. Send a
   small virtual input command and verify the response.
4. **Protected analog loop:** start with a potentiometer or signal generator
   and a high-impedance/low-voltage receiving input. Measure ADC scaling and
   PWM/filter output with a meter or oscilloscope before connecting a
   controller.
5. **Driver/load testing:** only after signal-level checks, use an appropriate
   driver with a disconnected or current-limited low-voltage load. Confirm
   polarity, clamping, thermal behavior, and hardware shutdown independently.
6. **Record and characterize:** document board/revision, pin map, supply,
   interface circuit, sample period, measured timing jitter, operating point,
   calibration, and test results. Never infer real-time performance solely
   from the configured interval.

## Current commands

See [BUILD.md](BUILD.md) for full options. The normal route is:

```sh
python -m OpenModelicaFiles.modelica_workflow linearize \
  --model path/to/MyPlant.mo --model-class MyPlant
python -m OpenModelicaFiles.modelica_workflow validate --model path/to/linearized.mo
python -m OpenModelicaFiles.modelica_workflow deploy \
  --model path/to/linearized.mo --mode virtual
python -m OpenModelicaFiles.modelica_workflow deploy \
  --model path/to/linearized.mo --mode virtual --upload --port /dev/ttyUSB0
python -m OpenModelicaFiles.modelica_workflow monitor --port /dev/ttyUSB0
```

### Capture and compare the virtual ESP32 plant

Install the project's hardware extra before serial capture:

```sh
python -m pip install -e ".[hardware]"
```

`hil-compare` captures JSON-lines from the board, replays its virtual-input
history through host RK4 using the deployed sample period, and writes
`telemetry.jsonl`, `comparison.csv`, `comparison.png`, and `summary.json`:

```sh
python -m OpenModelicaFiles.modelica_workflow hil-compare \
  --model path/to/linearized.mo \
  --port /dev/ttyUSB0 \
  --duration 5 \
  --sample-period 0.001 \
  --output-dir outputs/hil-test
```

For a reproducible input step, pass a JSON array of strictly increasing
`time_s`/`value` objects. Times are offsets from the first telemetry sample;
an entry at zero sets the initial test input immediately after that report.
The device's `input_ack` timestamp—not the host's scheduling time—anchors
each input event in the comparison:

```json
[
  {"time_s": 0, "value": 0},
  {"time_s": 1, "value": 1}
]
```

```sh
python -m OpenModelicaFiles.modelica_workflow hil-compare \
  --model path/to/linearized.mo \
  --port /dev/ttyUSB0 \
  --duration 5 \
  --sample-period 0.001 \
  --input-sequence path/to/input-sequence.json
```

The sample period must match the firmware build. Input-sequence changes must
fall strictly before the capture duration. Run a saved JSON-lines capture
without a board using:

```sh
python -m OpenModelicaFiles.modelica_workflow hil-compare \
  --model OpenModelicaFiles/esp32_demo.mo \
  --telemetry-file examples/hil_demo_telemetry.jsonl \
  --expected-input 1 \
  --output-dir outputs/hil-replay
```

Saved-file results are explicitly marked `offline replay` and do not validate
hardware. Serial results validate only the ESP32's **virtual-plant firmware**
against the host model; they do not validate a physical plant, sensor,
controller, electrical interface, or real-I/O timing. Check timestamp
continuity and model tolerances before interpreting differences. The serial
capture loop is best-effort Python/USB scheduling, not a hard-real-time test.
