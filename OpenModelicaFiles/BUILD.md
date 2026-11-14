# Modelica to ESP32 build workflow

This workflow keeps the Modelica source, OpenModelica desktop products, and
ESP32 firmware products separate. Use OMEdit to author and inspect the
graphical Modelica model; use the Python workflow to linearize a supported
model, simulate the exported state-space form, and build or upload firmware.

## What OpenModelica `Build` and `Linearize` mean

These are different products, even though both can emit generated files:

- **Build / `buildModel(Model)`** translates a Modelica class into native C
  simulation code, a makefile, metadata, and (depending on options) a compiled
  desktop executable. The generated C uses OpenModelica's simulation runtime
  and libraries. It is useful for running/benchmarking a desktop Modelica
  model; it is **not** standalone ESP32 firmware and cannot be copied into
  PlatformIO `src/`.
- **Linearize / `linearize(Model)`** simulates to the chosen operating point
  and derives a local continuous-time state-space approximation:
  `der(x)=A*x+B*u`, `y=C*x+D*u`. OpenModelica may also emit a `.mat` result,
  logs, initialization data, and other intermediate files. The Python workflow
  keeps those files together, extracts the generated Modelica class containing
  numeric matrices, and validates that class before exporting it.
- **ESP32 firmware build** is a third operation. It uses only the validated
  matrices and initial state to generate a small C++ header, then compiles the
  checked-in firmware template with PlatformIO. It does not link the
  OpenModelica runtime.

Use `linearize` for the supported ESP32 path. Use `omc-build` only when you
also need the native OpenModelica desktop build. The two OpenModelica commands
are intentionally isolated into different per-model run folders.

## Requirements

- Python 3.10+ and this repository's dependencies (`python -m pip install -e .`)
- OpenModelica (`omc`) for linearization, `omc-build`, and optional
  `checkModel()` validation
- PlatformIO Core (`pio`) for ESP32 build/upload; the first build downloads the
  Espressif platform, compiler, Arduino framework, and tool packages
- `pyserial` for serial monitoring (`python -m pip install -e ".[hardware]"`)

No OMPython package is required by `modelica_workflow.py`.

## Per-model output layout and Git handling

All workflow defaults are placed in an ignored per-model folder under
`outputs/modelica/`. The directory name combines a readable source filename
and a stable path fingerprint so two files named `Plant.mo` do not overwrite
each other:

```text
outputs/modelica/<plant-name>-<source-id>/
├── linearized/<Class>_linearized.mo
├── simulation.csv
├── openmodelica/
│   ├── linearize-runs/run-<unique>/
│   │   ├── linearize.mos
│   │   └── OpenModelica-generated files...
│   └── build-runs/run-<unique>/
│       ├── build.mos
│       └── OpenModelica-generated files...
└── firmware/
    ├── platformio.ini
    ├── src/
    │   ├── main.cpp
    │   ├── plant_model.h
    │   └── firmware_config.h
    └── .pio/build/esp32dev/...
```

The source firmware template remains in
`OpenModelicaFiles/PlantHILProject/`; the workflow copies its `main.cpp` and
`platformio.ini` into the model workspace before adding generated headers.
Generated headers are no longer written into the shared template. `outputs/`
and legacy OpenModelica generated-file locations are Git-ignored. Modelica
source files and the reusable firmware source remain normal tracked inputs.

For each command, pass `--output PATH` (linearize/simulate) or `--project-dir
PATH` (deploy) to override its default destination. The OpenModelica
intermediate run folders are retained for diagnosis and are never written into
the source model's directory.

## 1. Author a model in OMEdit

1. Open or create a Modelica model in OMEdit and use Diagram View to place and
   connect components from the Modelica Standard Library or an installed
   library.
2. Save the `.mo` source. A physical plant model still needs its proper
   references/grounds, sources, and component connections to simulate.
3. Check and transient-simulate the model in OMEdit first. Review
   initialization warnings; linearization depends on a valid initialized
   operating point.
4. For this firmware profile, expose exactly one scalar continuous input and
   one scalar output, and choose a meaningful operating point and
   linearization time. For a package class, use its fully qualified name.

## 2. Linearize and export

From the repository root:

```sh
python -m OpenModelicaFiles.modelica_workflow linearize \
  --model path/to/MyPlant.mo \
  --model-class MyPlant
```

The command prints the exported model path. To choose another destination or
adjust the time window:

```sh
python -m OpenModelicaFiles.modelica_workflow linearize \
  --model path/to/MyPlant.mo \
  --model-class MyPackage.MyPlant \
  --output outputs/my-test/plant_linearized.mo \
  --start-time 0 --stop-time 1 --intervals 500
```

OpenModelica must be on `PATH`. If translation/linearization or profile
validation fails, the command reports the reason and retains that attempt's
`.mos`, logs, and generated files under this model's
`openmodelica/linearize-runs/` folder. This helps inspect extra files emitted
by different OpenModelica versions without cluttering or overwriting the
source folder.

The exported `.mo` must contain finite numeric `A`, `B`, `C`, and `D` matrices.
The workflow also uses `x0` when OpenModelica emits it; otherwise it starts
states at zero.

## 3. Validate and simulate on the host

Use the printed linearized model path, or specify an output explicitly:

```sh
python -m OpenModelicaFiles.modelica_workflow validate \
  --model outputs/modelica/<plant-folder>/linearized/MyPlant_linearized.mo

python -m OpenModelicaFiles.modelica_workflow simulate \
  --model outputs/modelica/<plant-folder>/linearized/MyPlant_linearized.mo
```

`validate` checks matrix presence, dimensions, finite values, and the MCU
numeric range. Add `--omc-check --model-class MyPlant` when validating a
Modelica class directly. `simulate` performs fixed-step RK4 with constant
input, begins at `x0`, and saves time, input, output, and states to
`simulation.csv` in the same model's output folder (maximum one million
samples). Its default simulation is a host-side numerical check, not an
OpenModelica rerun.

## 4. Optional OpenModelica desktop build

If you also want OpenModelica's native C simulation build:

```sh
python -m OpenModelicaFiles.modelica_workflow omc-build \
  --model path/to/MyPlant.mo \
  --model-class MyPlant
```

Generated C, makefiles, and executable files remain in that model's
`openmodelica/build-runs/run-.../` folder. This is separate from the
linearization output and separate from the ESP32 firmware directory. It does
not copy the generated C into PlatformIO or produce deployable MCU code.

## 5. Prepare/build ESP32 firmware

Build the virtual mode first; it does not drive GPIO:

```sh
python -m OpenModelicaFiles.modelica_workflow deploy \
  --model outputs/modelica/<plant-folder>/linearized/MyPlant_linearized.mo \
  --mode virtual
```

This prepares that model's isolated PlatformIO project and builds it. To
generate just the headers/project without invoking PlatformIO:

```sh
python -m OpenModelicaFiles.modelica_workflow deploy \
  --model outputs/modelica/<plant-folder>/linearized/MyPlant_linearized.mo \
  --mode virtual --prepare-only
```

Select another PlatformIO board by changing `board` in the generated
`firmware/platformio.ini`, or update the checked-in template at
`OpenModelicaFiles/PlantHILProject/platformio.ini`; each deploy copies the
template afresh. Set a matching PlatformIO board ID and compatible ESP32
framework for the exact board. `esp32dev` targets common classic ESP32 DevKit
boards, not every ESP32-S2/S3/C3/C6 board.

## 6. Explicit upload and telemetry

Only upload when the correct board/port is confirmed:

```sh
python -m OpenModelicaFiles.modelica_workflow deploy \
  --model outputs/modelica/<plant-folder>/linearized/MyPlant_linearized.mo \
  --mode virtual --upload --port /dev/ttyUSB0

python -m OpenModelicaFiles.modelica_workflow monitor --port /dev/ttyUSB0
```

Use the actual device path (`/dev/ttyUSB*`, `/dev/ttyACM*`, or the platform's
equivalent). Close serial monitors before flashing or monitoring.

Real-I/O mode currently maps one ADC1 reading to one model input and the model
output to one 8-bit PWM duty command:

```sh
python -m OpenModelicaFiles.modelica_workflow deploy \
  --model outputs/modelica/<plant-folder>/linearized/MyPlant_linearized.mo \
  --mode io --adc-pin 34 --pwm-pin 25 \
  --input-min 0 --input-max 3.3 \
  --output-min 0 --output-max 3.3 \
  --upload --port /dev/ttyUSB0
```

For the classic ESP32 target, the workflow permits ADC1 GPIO 32–39 and checks
the PWM pin against a conservative reserved-pin list. Confirm pin capability
for the exact board. The input/output scaling is only a linear mapping; it
does not provide sensor calibration, isolation, over-current protection,
actuator interlocks, or a safety-rated stop.

## Supported model contract and known limits

- Continuous, explicit linear state-space model; SISO only.
- One to 16 states, one scalar input, one scalar output.
- Finite numeric `A`, `B`, `C`, `D`, and optional `x0`, representable in
  ESP32 `float32`.
- Firmware integrates with fixed-step RK4. It does not automatically choose a
  stable step for stiff dynamics or guarantee hard real-time deadlines.
- General nonlinear equations, DAEs, discrete events/zero crossings, multiple
  inputs/outputs, arbitrary Modelica libraries, and their runtime-generated C
  are not supported by this ESP32 workflow.

For detailed HIL topology, component examples, timing and electrical
limitations, see [HIL.md](HIL.md). For telemetry framing, see
[TELEMETRY.md](TELEMETRY.md).
