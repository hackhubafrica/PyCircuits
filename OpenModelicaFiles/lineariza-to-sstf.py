"""Compatibility entry point for per-model OpenModelica linearization."""

from __future__ import annotations

from pathlib import Path

from OpenModelicaFiles.modelica_workflow import WorkflowError, linearize_model


def linearize_and_organize(
    mo_file: str | Path,
    model_name: str,
    output_path: str | Path | None = None,
) -> Path:
    """Linearize a class and preserve compiler outputs outside the source tree."""
    exported = linearize_model(
        Path(mo_file),
        model_class=model_name,
        output_path=Path(output_path) if output_path is not None else None,
    )
    print(f"Linearized state-space model exported to {exported}.")
    return exported


if __name__ == "__main__":
    try:
        linearize_and_organize("MassSpringDamperPlant.mo", "MassSpringDamperPlant")
    except WorkflowError as error:
        raise SystemExit(f"Error: {error}") from error
