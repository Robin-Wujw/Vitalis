"""Exercise synonyms must preserve the variant named by the device."""

import json
from importlib.resources import files

import pytest

from vitalis.application.exercise_crosswalk import REVIEWED_ALIASES, build_crosswalk


@pytest.fixture(scope="module")
def catalog():
    path = files("vitalis").joinpath("adapters", "zepp", "data", "strength_exercises.json")
    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    return {
        item["vendor_code"]: (item["labels"]["zh-CN"], item["canonical_exercise_id"])
        for item in entries if item["verification"] == "verified"
    }


def test_reviewed_names_are_real_catalog_actions(catalog):
    valid = {name for code, (name, _) in catalog.items() if code not in range(42, 59)}
    assert REVIEWED_ALIASES.keys() <= valid
    assert all(target.strip() == target and target and source != target
               for source, target in REVIEWED_ALIASES.items())


@pytest.mark.parametrize("code, target", [
    (116, "TRX-后束飞鸟"),
    (121, "绳索夹胸"),
    (1147, "肘部俯卧撑"),
    (1153, "扭转前平板支撑"),
    (1156, "弹力绳-前推"),
    (1281, "俯卧上斜哑铃弯举"),
    (1367, "仰卧抬腿侧摆"),
    (1433, "俯卧上斜杠铃弯举"),
])
def test_reviewed_equivalent_requires_unique_official_target(catalog, code, target):
    source = {code: catalog[code]}
    official = [{"name": target}]
    row, = build_crosswalk(source, official, [], [], day="2026-01-01")
    assert (row["match"], row["xunji_name"]) == ("alias", target)
    assert row["canonical_id"] == catalog[code][1]
    duplicate, = build_crosswalk(source, official, [{"name": target}], [], day="2026-01-01")
    assert (duplicate["match"], duplicate["xunji_name"]) == ("ambiguous", None)


@pytest.mark.parametrize("code, alternatives", [
    (113, ["蝴蝶机飞鸟", "蝴蝶机反向飞鸟", "把手式蝴蝶机飞鸟", "蝴蝶机夹胸（版本2）"]),
    (116, ["吊环反向飞鸟", "TRX-面拉"]),
    (121, ["上斜绳索夹胸", "下斜绳索夹胸"]),
    (1147, ["跪姿俯卧撑", "俯卧撑（负重）"]),
    (1153, ["侧平板抬腿", "平板支撑"]),
    (1156, ["弹力绳-上推", "弹力绳-卧推", "弹力带-坐姿前推"]),
    (1281, ["俯卧上斜杠铃弯举", "俯卧上斜哑铃锤式弯举", "上斜哑铃弯举"]),
    (1367, ["屈膝仰卧扭转", "仰卧抬腿"]),
    (1433, ["俯卧上斜哑铃弯举", "杠铃弯举"]),
])
def test_missing_equivalent_never_falls_back_to_similar_variant(catalog, code, alternatives):
    rows = build_crosswalk(
        {code: catalog[code]}, [{"name": name} for name in alternatives], [], [], day="2026-01-01",
    )
    assert rows[0]["match"] == "unmatched"
    assert rows[0]["xunji_name"] is None
