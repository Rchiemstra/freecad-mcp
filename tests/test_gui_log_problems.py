"""Unit coverage for live GUI output filtering."""

import pytest

from tests.live_gui._support import GuiLog


@pytest.mark.unit
def test_gui_log_ignores_its_run_folder_only_for_problem_matching(tmp_path):
    workdir = tmp_path / ".mcp-gui-logs.wBZWRN" / "live_gui0"
    workdir.mkdir(parents=True)
    log_path = workdir / "freecad.log"
    log_path.touch()
    log = GuiLog([log_path])
    clean = [
        f"Log: writing to {workdir}/profile",
        f"Log: writing to {workdir.parent}/test_save0/part.FCStd",
    ]
    problems = [
        f"Wrn: problem in {workdir}/profile",
        f"Err: problem in {workdir}/profile",
        f"Exception in {workdir}/profile",
        f"Log: {workdir}/profile error elsewhere /other/location",
        "Err: problem outside the folder /other/location",
    ]
    log_path.write_text("\n".join([*clean, *problems]) + "\n", encoding="utf-8")

    assert log.problems() == problems
    assert log.problems([r"Wrn:"]) == problems[1:]
