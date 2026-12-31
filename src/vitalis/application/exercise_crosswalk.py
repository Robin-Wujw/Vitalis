"""Read-only, per-account lookup of Zepp variants and official Xunji movements."""

from collections import Counter, defaultdict

# Reviewed Zepp display name -> official Xunji display name. Muscle families,
# similar spelling and workout order never qualify as exercise equivalence.
REVIEWED_ALIASES: dict[str, str] = {
    "俯身杠铃划船": "杠铃划船",
    "俯身哑铃划船": "哑铃划船",
    "仰卧哑铃肱三头肌屈伸": "仰卧哑铃臂屈伸",
    "肱三头肌下压 - V形杆": "V-Bar 绳索下压",
    "弹力带侧平举": "弹力带-侧平举",
    "标准俯卧撑": "俯卧撑",
    "哑铃推举": "哑铃推肩",
    "哑铃二头弯举": "哑铃弯举",
    "T型杆划船": "T杆划船",
    "固定器械坐姿划船": "器械坐姿划船",
    "绳索飞鸟": "绳索夹胸",
    "杠铃二头弯举": "杠铃弯举",
    "V型杆划船": "V-bar划船",
    "杠铃胯部推举": "杠铃臀冲",
    "壶铃甩摆": "壶铃甩",
    "TRX肱三头肌臂屈伸": "TRX-三头臂屈伸",
    "TRX悬停反向飞鸟": "TRX-后束飞鸟",
    "上斜绳索飞鸟": "上斜绳索夹胸",
    "绳索大飞鸟": "绳索夹胸",
    "史密斯机上斜卧推": "上斜史密斯机卧推",
    "史密斯机下斜卧推": "下斜史密斯机卧推",
    "俯卧两头起": "超人式",
    "跪姿健腹轮训练": "跪姿健腹轮前推",
    "空中蹬车": "空中单车",
    "卷腹摸膝": "触膝卷腹",
    "山峰俯卧撑": "派克俯卧撑",
    "仰卧空中自行车": "空中单车",
    "仰卧举腿": "仰卧抬腿",
    "哑铃相扑深蹲": "哑铃相扑蹲",
    "早安式体前屈": "早安",
    "行进箭步蹲": "箭步走",
    "狮身人面俯卧撑": "肘部俯卧撑",
    "平板支撑转体": "扭转前平板支撑",
    "弹力绳推胸": "弹力绳-前推",
    "哥萨克下蹲": "哥萨克深蹲",
    "反握引体向上": "反手引体向上",
    "死虫式": "死虫",
    "颈后哑铃臂屈伸": "哑铃过头臂屈伸",
    "坐姿弹力带推胸": "弹力带-坐姿前推",
    "曲杆弯举": "EZ杆二头弯举",
    "壶铃高脚杯深蹲": "壶铃杯式深蹲",
    "曲杆正手弯举": "EZ正手杠铃弯举",
    "哑铃蜘蛛弯举": "俯卧上斜哑铃弯举",
    "仰卧屈膝扭转": "屈膝仰卧扭转",
    "弹力带深蹲": "弹力带-深蹲",
    "坐姿弹力带髋外展": "坐姿弹力带外展",
    "仰卧雨刷器": "仰卧抬腿侧摆",
    "泡沫轴大腿后侧放松": "泡沫轴腘绳肌松解",
    "杠铃蜘蛛弯举": "俯卧上斜杠铃弯举",
    "史密斯上斜卧推": "上斜史密斯机卧推",
    "弹力带辅助引体": "弹力带辅助引体向上",
    "阻力带深蹲": "弹力带-深蹲",
    "哑铃高脚杯深蹲": "哑铃酒杯深蹲",
    "健身椅卷腹": "凳上卷腹",
    "杠铃保加利亚深蹲": "杠铃保加利亚蹲",
    "过头哑铃侧平举": "哑铃过头侧平举",
    "阿诺德推举": "阿诺德推肩",
    "弹力带提拉": "弹力带-提拉",
    "坐姿弹力带推举": "弹力带-坐姿推举",
    "弹力带前平举": "弹力带-前平举",
    "坐姿弹力带划船": "弹力带坐姿划船",
    "杠铃反握划船": "反手杠铃划船",
    "弹力绳直臂下拉": "弹力绳-直臂下拉",
    "泡沫轴上背部放松": "泡沫轴上背部放松滚动",
    "弹力带耸肩": "弹力带-弹力带耸肩",
    "上斜仰卧哑铃耸肩": "哑铃上斜仰卧耸肩",
    "单侧地雷杆划船": "地雷杆单手划船",
    "弓箭俯卧撑": "射手俯卧撑",
    "上斜锤式哑铃飞鸟": "上斜哑铃飞鸟（锤式）",
    "上斜反手哑铃卧推": "反手上斜哑铃卧推",
}


def _name(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def is_rest_interval(item: dict, crosswalk: dict[int, dict]) -> bool:
    """A different source or changed label must never hide a recorded set."""
    code = item.get("vendor_exercise_code")
    if item.get("source") != "lap_62" or type(code) is not int or code != 108:
        return False
    entry = crosswalk.get(code)
    return bool(entry and entry.get("match") == "rest" and entry.get("code") == code
                and item.get("exercise_name") == entry.get("zepp_name") == "组间行走")


def _names(entries: list[dict]) -> Counter[str]:
    return Counter(name for item in entries if isinstance(item, dict) and (name := _name(item.get("name"))))


def build_crosswalk(
    zepp: dict[int, tuple[str, str | None]],
    movements: list[dict],
    custom: list[dict],
    overrides: list[dict],
    *,
    day: str,
) -> list[dict]:
    """Resolve one activity day using a single account's complete catalogs.

    The lap_62 code identifies a variant even when a shared or missing canonical
    ID cannot. Each code has at most one target. More than one Zepp variant
    can refer to that same target without competing for its display name.
    """
    # A body-part selector is not an exercise unless this owner explicitly uses it as one.
    active = [rule for rule in overrides if rule.get("day") in (None, day)]
    opted_in = {rule["code"] for rule in active if type(rule.get("code")) is int}
    sources = {
        code: (_name(label), canonical)
        for code, (label, canonical) in zepp.items()
        if type(code) is int and 0 < code < 2**31 and _name(label)
        and (not 42 <= code <= 58 or code in opted_in)
    }
    source_counts = Counter(label for label, _ in sources.values())
    official, personal_names = _names(movements), _names(custom)
    by_category = Counter((_name(m.get("name")), _name(m.get("type")))
                          for m in movements if isinstance(m, dict))
    designated = defaultdict(list)
    for rule in active:
        code = rule.get("code")
        if type(code) is int and code in sources:
            designated[code].append(rule)

    def resolve(code, name):
        if source_counts[name] != 1:
            return "ambiguous", None
        if code in designated:
            if len(designated[code]) != 1:
                return "ambiguous", None
            rule = designated[code][0]
            if (code == 108 and name == rule.get("zepp_name") == "组间行走"
                    and rule.get("rest_only") is True and "xunji_name" not in rule):
                return "rest", None
            target = _name(rule.get("xunji_name"))
            match = "session" if rule.get("day") else "personal"
            if not target or _name(rule.get("zepp_name")) != name:
                return "ambiguous", None
            category = _name(rule.get("xunji_type"))
            if category and target not in personal_names:
                return (match, target) if by_category[target, category] == 1 else ("ambiguous", None)
        else:
            target = name if name in official or name in personal_names else REVIEWED_ALIASES.get(name)
            if not target or target not in official and target not in personal_names:
                return "unmatched", None
            match = "exact" if target == name else "alias"
        if official[target] != 1 or target in personal_names:
            return "ambiguous", None
        return match, target

    rows = []
    for code, (name, canonical) in sorted(sources.items()):
        match, target = resolve(code, name)
        rows.append({
            "code": code, "zepp_name": name, "vitalis_id": f"vitalis:zepp:lap_62:{code}",
            "canonical_id": canonical, "xunji_name": target, "match": match,
        })
        if 42 <= code <= 58:
            rows[-1].update(selector=True, canonical_id=None)
        if match in ("personal", "session"):
            rule = designated[code][0]
            if category := _name(rule.get("xunji_type")):
                rows[-1]["xunji_type"] = category
            if rule.get("zero_is_bodyweight") is True:
                rows[-1]["zero_is_bodyweight"] = True
    return rows
