"""A folder trusted as ``/Users/x/Proj`` is trusted when opened as ``/users/x/proj`` on a case-insensitive disk."""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.workspace_trust import WorkspaceIdentity, WorkspaceTrust, WorkspaceTrustStore
from igni_core.core.workspace_trust.disk_spelling import DiskSpelling

pytestmark = pytest.mark.workspace_trust


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path.resolve()


def _case_insensitive(root: Path) -> bool:
    probe = root / "CaseProbe"
    probe.mkdir()
    try:
        return (root / "caseprobe").exists()
    finally:
        probe.rmdir()


def _other_case(path: Path) -> Path:
    return Path(str(path).swapcase())


def _service(root: Path) -> WorkspaceTrust:
    return WorkspaceTrust(store=WorkspaceTrustStore(path=root / "trust.json"))


def test_the_same_folder_in_another_case_is_trusted(root: Path) -> None:
    if not _case_insensitive(root):
        pytest.skip("the disk tells cases apart: another case is another folder")
    folder = root / "Proj"
    folder.mkdir()
    service = _service(root)
    service.trust(folder)
    assert service.decide(_other_case(folder)).state == "trusted"
    assert service.decide(Path(str(folder).lower())).state == "trusted"


def test_trusting_it_in_another_case_trusts_its_real_spelling(root: Path) -> None:
    if not _case_insensitive(root):
        pytest.skip("the disk tells cases apart: another case is another folder")
    folder = root / "Proj"
    folder.mkdir()
    service = _service(root)
    service.trust(_other_case(folder))
    assert service.decide(folder).state == "trusted"
    assert WorkspaceIdentity.of(_other_case(folder)).path == str(folder)


def test_a_different_folder_is_not_trusted(root: Path) -> None:
    (root / "Proj").mkdir()
    (root / "Project").mkdir()
    service = _service(root)
    service.trust(root / "Proj")
    assert service.decide(root / "Project").state == "ask"
    assert service.decide(root / "project").state == "ask"


def test_a_folder_that_differs_only_in_case_on_a_case_sensitive_disk_is_another_folder(
    root: Path,
) -> None:
    if _case_insensitive(root):
        pytest.skip("the disk folds cases: there cannot be two such folders")
    (root / "Proj").mkdir()
    (root / "proj").mkdir()
    service = _service(root)
    service.trust(root / "Proj")
    assert service.decide(root / "proj").state == "ask"
    assert service.decide(root / "PROJ").state == "ask"


def test_a_path_that_does_not_exist_keeps_its_spelling(root: Path) -> None:
    (root / "Proj").mkdir()
    missing = root / "Proj" / "Not" / "Here"
    assert DiskSpelling.of(missing) == missing
    if _case_insensitive(root):
        assert DiskSpelling.of(root / "PROJ" / "Not") == root / "Proj" / "Not"
