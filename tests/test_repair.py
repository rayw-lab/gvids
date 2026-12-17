"""The repair zone: control names live in locale files, drift is recorded as shape only, and a repair PR
cannot reach outside the zone."""
import json
import re
import stat
import sys
from pathlib import Path

import pytest

from gvids import drift, errors, locales

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_repair_zone  # noqa: E402


def _rx(*names, prefix=False):
    return re.compile("^(?:" + "|".join(re.escape(n) for n in names) + ")" + ("" if prefix else "$"))


# The patterns session.py used before they moved to the locale files, frozen here verbatim.
BEFORE = {
    "editor.ai_clip": _rx("生成 AI 视频片段", "Generate an AI video clip"),
    "menu.file": _rx("文件", "File"),
    "menu.insert": _rx("插入", "Insert"),
    "menu.download": _rx("下载", "Download", prefix=True),
    "menu.mp4": re.compile("MP4"),
    "dialog.close": _rx("关闭", "Close"),
    "editor.saved": re.compile("已保存到云端硬盘|Saved to Drive", re.I),
    "panel.expand": _rx("展开", "Expand"),
    "panel.ingredients": _rx("添加虚拟形象或素材", "Add avatar or ingredients"),
    "panel.upload": _rx("上传", "Upload"),
    "dialog.agree": _rx("同意", "Agree"),
    "panel.generate": _rx("生成", "Generate"),
    "panel.prompt": re.compile("^(?:指定您想如何使用|描述您的视频|Specify|Describe|Tell)"),
    "editor.zoom": _rx("缩放比例", "Zoom"),
    "editor.video_size": _rx("Video size", "视频尺寸"),
    "dialog.start": _rx("开始", "Getting started"),
    "start.blank": _rx("空白视频", "Blank vid", prefix=True),
    "insert.upload": _rx("上传", "Upload", prefix=True),
    "insert.new_scene": _rx("新场景", "New scene", prefix=True),
    "start.landscape": _rx("创建横屏视频", "Create a landscape video"),
    "start.portrait": _rx("创建竖屏视频", "Create a portrait video"),
    "start.square": _rx("创建方形视频", "Create a square video"),
    "size.landscape": _rx("横向 16:9", "Landscape 16:9"),
    "size.portrait": _rx("纵向 (9:16)", "Portrait 9:16"),
    "size.square": _rx("正方形 1:1", "Square 1:1"),
    "dialog.image_terms": re.compile(r"Workspace.*(图片|[Ii]mage)|(图片|[Ii]mage).*Workspace", re.S),
}
PROBES = ["生成 AI 视频片段", "Generate an AI video clip", "Generate an AI video clip now", "文件", "File", "Files",
          "下载", "下载为 MP4", "Download", "Download as", "MP4 video", "mp4", "关闭", "Close", "已保存到云端硬盘",
          "saved to drive", "Saved to Drive ✓", "展开", "Expand", "添加虚拟形象或素材", "Add avatar or ingredients",
          "上传", "Upload", "Upload files", "上传文件", "同意", "Agree", "生成", "Generate", "指定您想如何使用此图片",
          "描述您的视频", "Describe your video", "Tell us", "Specify how", "缩放比例", "Zoom", "Video size",
          "视频尺寸", "开始", "Getting started", "空白视频", "Blank video", "Blank vid", "新场景", "New scene 2",
          "创建横屏视频", "Create a landscape video", "创建竖屏视频", "Create a portrait video", "创建方形视频",
          "Create a square video", "横向 16:9", "Landscape 16:9", "纵向 (9:16)", "Portrait 9:16", "正方形 1:1",
          "Square 1:1", "Google Workspace 图片条款", "Image terms for Google Workspace", "Workspace\nImage",
          "", "生成 AI", "x"]


def test_ui_regex_moved_verbatim():
    for action, old in BEFORE.items():
        new = locales.match(action)
        for s in PROBES:
            assert bool(old.search(s)) == bool(new.search(s)), (action, s)
    chip_old = [re.compile(rf"^(?:移除图片 {i}|Remove [Ii]mage {i})$") for i in (1, 2, 3)]
    for i, old in enumerate(chip_old, 1):
        new = locales.match("panel.remove_image", i=i)
        for s in ("移除图片 1", "移除图片 2", "Remove image 3", "Remove Image 1", "Remove image 12", "移除图片 3 "):
            assert bool(old.search(s)) == bool(new.search(s)), (i, s)


def test_locales_cover_every_session_action():
    src = (ROOT / "gvids/session.py").read_text()
    used = set(re.findall(r"""_ui\(\s*["']([a-z_]+\.[a-z_]+)["']""", src))
    used |= set(re.findall(r"""locales\.match\(\s*["']([a-z_]+\.[a-z_]+)["']""", src))
    assert used, "session.py should look controls up by action id"
    for lang in locales.LANGS:
        missing = used - set(locales.table(lang))
        assert not missing, (lang, missing)
    assert set(locales.table("en")) == set(locales.table("zh-Hans"))
    # no on-screen wording left in session.py (Chinese names were the tell)
    assert not re.search(r"[一-鿿]", re.sub(r"#.*", "", src)), "Chinese UI text left in session.py"


def test_drift_record_has_no_values(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path))
    secret = "a prompt about a volcano"
    expected = ["DOC_ID_TEST", None, [secret, 10, ["720p", {"k": "v"}]]]
    got = '{"error": {"code": 400, "message": "' + secret + '", "details": [1, 2, 3]}}'
    f = drift.record("genai/generate", expected, got)
    text = f.read_text()
    assert secret not in text and "DOC_ID_TEST" not in text and "720p" not in text
    doc = json.loads(text)
    assert doc["expected"] == ["str", None, ["str", "int", ["str", {"k": "str"}]]]
    assert doc["got"]["error"]["details"] == ["int", "int", "int"]
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert drift.skeleton(")]}'\n" + json.dumps([400, "secret reason"])) == ["int", "str"]
    f2 = drift.record("same", [1], [2])
    f3 = drift.record("same", [1], [2])
    assert f2 != f3 and f2.exists() and f3.exists()
    deep = drift.skeleton([[[[[[[["x"]]]]]]]])
    assert "..." in json.dumps(deep)


def test_brief_names_file_and_test_to_add(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path))
    f = drift.record("ui:panel.generate", {"role": "button", "name": "str"}, {"buttons": ["str", "str"]},
                     kind="ui", action="panel.generate")
    b = drift.brief(f)
    assert "gvids/data/locales/en.json" in b and "zh-Hans.json" in b
    assert "def test_locale_panel_generate_matches_new_name" in b and "check_repair_zone" in b
    w = drift.brief(drift.record("genai/generate", [1, "a"], [1, "a", "b"]))
    assert "gvids/wire.py" in w and "length 2 -> 3" in w and "def test_" in w
    r = drift.brief(drift.record("genai/generate", [1, None, "a"], [400, "a", [["a", ["a", "a"]]]],
                                 pair="request/reply"))
    assert "request: `[\"int\", null, \"str\"]`" in r and "reply: `[\"int\", \"str\"" in r
    assert "length" not in r  # a request and an error reply are not two versions of one thing


def test_repair_zone_rejects_frozen_change():
    ok = ["gvids/data/locales/en.json", "gvids/data/templates/image.json", "gvids/wire.py", "gvids/locales.py",
          "tests/test_wire.py", "tests/fixtures/synth.py"]
    assert check_repair_zone.outside(ok) == []
    bad = ["gvids/auth.py", "gvids/store.py", "gvids/admission.py", "gvids/session.py",
           "scripts/check_public_tree.py", "gvids/wire_extra.py", ".github/workflows/ci.yml"]
    assert check_repair_zone.outside(ok + bad) == bad


def _git(repo, *args):
    import subprocess
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t" + "@example.invalid", *args], cwd=repo,
                   check=True, capture_output=True)


def test_repair_zone_on_a_real_git_diff(tmp_path, monkeypatch):
    """Audit M5 P1-1: renames into the zone, symlinks, odd paths and non-ASCII names, on a real repository."""
    repo = tmp_path / "r"
    (repo / "gvids/data").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "gvids/auth.py").write_text("frozen\n")
    (repo / "gvids/data/features.json").write_text("{}\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    monkeypatch.chdir(repo)

    def branch(name, change):
        _git(repo, "checkout", "-q", "-b", name, "main")
        change()
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", name)
        return check_repair_zone.problems("main", name)

    assert branch("ok", lambda: ((repo / "gvids/data/中文.json").write_text("{}\n"),
                                 (repo / "tests/test_x.py").write_text("x = 1\n"))) == []
    assert branch("moved", lambda: _git(repo, "mv", "gvids/auth.py", "gvids/data/x2.py")) == ["gvids/auth.py"]

    def link():
        (repo / "gvids/data/link").symlink_to("../auth.py")
    assert branch("link", link) == ["gvids/data/link (symlink)"]
    assert check_repair_zone.outside(["gvids/data/../auth.py", "tests/../gvids/auth.py", "/gvids/wire.py",
                                      "gvids//data/x", "gvids/data\\x"]) == [
        "gvids/data/../auth.py", "tests/../gvids/auth.py", "/gvids/wire.py", "gvids//data/x", "gvids/data\\x"]


def test_ui_drift_writes_record_and_prints_brief(tmp_path, monkeypatch):
    """A ui_drift error that reaches the CLI leaves a drift file; --json names it, the human mode prints the brief."""
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path))
    from click.testing import CliRunner

    from gvids import cli, ops

    async def drifted(sess, store):
        e = errors.ui_drift("the editor's Generate button was not found")
        e.drift = {"where": "ui:panel.generate", "kind": "ui", "action": "panel.generate",
                   "expected": {"role": "button", "name": "Generate"}, "got": {"buttons": ["Make", "Cancel"]}}
        raise e

    class Ctx:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(cli, "Session", Ctx)
    monkeypatch.setattr(ops, "quota", drifted)
    r = CliRunner().invoke(cli.main, ["--json", "quota"])
    out = json.loads(r.stdout)
    f = Path(out["detail"]["drift_file"])
    assert f.is_file() and "Generate" not in f.read_text() and "Make" not in f.read_text()
    r2 = CliRunner().invoke(cli.main, ["quota"])
    assert "gvids/data/locales" in r2.stderr and "def test_" in r2.stderr
    r3 = CliRunner().invoke(cli.main, ["--json", "drift", "brief"])
    assert json.loads(r3.stdout)["brief"].startswith("# gvids drift")
