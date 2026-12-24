"""The live GUI starts with its own narrowly scoped FreeCAD preference."""

from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from tests.live_gui import conftest as live


def test_each_live_gui_launch_uses_a_private_renderer_preference(tmp_path, monkeypatch):
    launches = []

    def setup(_argv, *, env, **_kwargs):
        profile = Path(env["FREECAD_MCP_PROFILE_DIR"])
        profile.mkdir()
        (profile / "existing-setting").write_text("preserved")
        if profile.parent.name == "1":
            (profile / "user.cfg").write_text(
                '<FCParameters><FCParamGroup Name="Root">'
                '<FCParamGroup Name="BaseApp"><FCParamGroup Name="Preferences">'
                '<FCParamGroup Name="View"><FCBool Name="Gradient" Value="1"/>'
                '<FCBool Name="WarnOnSoftwareRenderer" Value="1"/>'
                '</FCParamGroup></FCParamGroup></FCParamGroup></FCParamGroup>'
                '</FCParameters>'
            )

    class Launched(Exception):
        pass

    def popen(argv, *, env, **_kwargs):
        profile = Path(env["FREECAD_MCP_PROFILE_DIR"])
        assert (profile / "existing-setting").read_text() == "preserved"
        assert argv.count("--user-cfg") == 1
        config = Path(argv[argv.index("--user-cfg") + 1])
        assert config == profile / "user.cfg"
        root = ET.parse(config).getroot()
        assert root.tag == "FCParameters"
        groups = list(root)
        for name in ("Root", "BaseApp", "Preferences", "View"):
            assert len(groups) == 1
            assert groups[0].tag == "FCParamGroup"
            assert groups[0].attrib == {"Name": name}
            groups = list(groups[0])
        values = {item.attrib["Name"]: (item.tag, item.attrib["Value"]) for item in groups}
        assert values == ({"WarnOnSoftwareRenderer": ("FCBool", "0")} if profile.parent.name == "0"
                          else {"Gradient": ("FCBool", "1"),
                                "WarnOnSoftwareRenderer": ("FCBool", "0")})
        launches.append((profile, config))
        raise Launched

    monkeypatch.setattr(live, "_require_environment", lambda: None)
    monkeypatch.setattr(live.subprocess, "run", setup)
    monkeypatch.setattr(live.subprocess, "Popen", popen)
    counter = iter(range(2))

    def mktemp(_name):
        path = tmp_path / str(next(counter))
        path.mkdir()
        return path

    for _ in range(2):
        with pytest.raises(Launched), live._launch_live_gui(SimpleNamespace(mktemp=mktemp)):
            pass
    assert launches[0][0] != launches[1][0]
    assert launches[0][1] != launches[1][1]


def test_live_gui_rejects_malformed_existing_user_config(tmp_path, monkeypatch):
    def setup(_argv, *, env, **_kwargs):
        profile = Path(env["FREECAD_MCP_PROFILE_DIR"])
        profile.mkdir()
        (profile / "user.cfg").write_text("<invalid")

    monkeypatch.setattr(live, "_require_environment", lambda: None)
    monkeypatch.setattr(live.subprocess, "run", setup)
    monkeypatch.setattr(live.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("unexpected launch"))
    with pytest.raises(ET.ParseError), live._launch_live_gui(SimpleNamespace(mktemp=lambda _: tmp_path)):
        pass
