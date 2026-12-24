"""An eval suite's fixture copy and ``setup_module`` hook, run as a cloud VM's unprivileged user.

In a VM igni is root, and a suite's hook is the project's code; its fixtures can be links. So the copy and the hook
run in a process of the user (``python -m igni_core.core.agent_user.eval_setup``), which reads only what the
person's own shell could, into a work folder that is the user's. A failure comes back with its text.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import shutil
import sys
from pathlib import Path

from igni_core.core.agent_user.eval_setup_schemas import EvalFixture, EvalSetupAnswer, EvalSetupSpec


class EvalSetup:
    """The two halves: igni's, which starts the process, and the process's, which does the work."""

    @staticmethod
    async def run(spec: EvalSetupSpec) -> None:
        """Set ``spec.work_dir`` up in a process of the agent user; raise ``RuntimeError`` with its error."""
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "igni_core.core.agent_user.eval_setup",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await child.communicate(spec.model_dump_json().encode())
        lines = out.decode(errors="replace").strip().splitlines()
        try:
            answer = EvalSetupAnswer.model_validate_json(lines[-1]) if lines else None
        except ValueError:
            answer = None
        if answer is None:
            raise RuntimeError(
                f"the eval setup process ended without an answer (exit code {child.returncode})"
            )
        if answer.error is not None:
            raise RuntimeError(answer.error)

    @staticmethod
    def copy_fixtures(fixtures: list[EvalFixture], fixtures_root: Path, work_dir: Path) -> None:
        """Copy each fixture that exists into ``work_dir``, as the suite names it."""
        for fix in fixtures:
            src = fixtures_root / fix.source
            if not src.exists() or not fix.target:
                continue
            target = work_dir / fix.target
            target.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, target, dirs_exist_ok=True)
            else:
                shutil.copy2(src, target)

    @staticmethod
    async def call_setup(setup_module: str, work_dir: Path, project_dir: Path) -> None:
        """Import ``setup_module`` and call its ``setup(work_dir, project_dir)``, awaited when it is async."""
        module = importlib.import_module(setup_module)
        setup_fn = getattr(module, "setup", None)
        if setup_fn is None:
            raise RuntimeError(f"setup_module {setup_module!r} has no ``setup`` callable")
        result = setup_fn(work_dir, project_dir)
        if inspect.isawaitable(result):
            await result

    @classmethod
    def main(cls) -> int:
        """The process's half: the spec on stdin, the answer as the last line of stdout."""
        answer_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        spec = EvalSetupSpec.model_validate_json(sys.stdin.read())
        answer = EvalSetupAnswer()
        try:
            cls.copy_fixtures(spec.fixtures, spec.fixtures_root, spec.work_dir)
            if spec.setup_module:
                sys.path.insert(0, str(spec.project_dir))
                asyncio.run(cls.call_setup(spec.setup_module, spec.work_dir, spec.project_dir))
        except BaseException as e:  # noqa: BLE001 — every failure is the suite's, and is answered
            answer = EvalSetupAnswer(error=str(e), error_type=type(e).__name__)
        answer_out.write(answer.model_dump_json() + "\n")
        answer_out.flush()
        return 0


if __name__ == "__main__":
    sys.exit(EvalSetup.main())
