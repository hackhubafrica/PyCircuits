"""Compatibility entry point for an isolated OpenModelica buildModel run."""

from __future__ import annotations

from pathlib import Path

from OpenModelicaFiles.modelica_workflow import WorkflowError, build_model


def compile_and_organize(mo_file: str | Path, model_name: str) -> Path:
    """Build a Modelica class without copying OpenModelica C into PlatformIO."""
    run_dir = build_model(Path(mo_file), model_class=model_name)
    print(f"OpenModelica build artifacts are isolated in {run_dir}.")
    return run_dir


if __name__ == "__main__":
    try:
        compile_and_organize("MassSpringDamperPlant.mo", "MassSpringDamperPlant")
    except WorkflowError as error:
        raise SystemExit(f"Error: {error}") from error
