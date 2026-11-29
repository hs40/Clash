"""ENG-02 分层规则编译器（从 build.py 抽离的独立编译模块）。"""

from yaml_io import PlatformError

# 规则层的固定顺序：层顺序优先于层内优先级（docs/REQUIREMENTS.md §5）。
RULE_LAYERS = ("special", "business", "base", "fallback")

# ENG-02 支持的规则类型。嵌套逻辑规则（AND/OR/NOT）不在本期范围。
RULE_TYPES = (
    "DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "GEOIP",
    "IP-CIDR", "IP-CIDR6", "SRC-IP-CIDR",
    "DST-PORT", "SRC-PORT", "PROCESS-NAME", "PROCESS-PATH",
    "NETWORK", "RULE-SET", "MATCH",
)

# Mihomo 内置策略，允许出现在成员与规则目标中。
BUILTIN_POLICIES = ("DIRECT", "REJECT", "REJECT-DROP", "PASS")


def _sorted_entries(entries, layer, error_cls):
    """校验单层条目并按 priority 升序返回 (priority, rule, where)。"""
    if not isinstance(entries, list):
        raise error_cls("rules.%s：必须是列表" % layer)
    seen = set()
    items = []
    for index, entry in enumerate(entries, start=1):
        where = "rules.%s：第 %d 条规则" % (layer, index)
        if not isinstance(entry, dict):
            raise error_cls("%s必须是映射" % where)
        unknown = sorted(set(entry) - {"priority", "rule"})
        if unknown:
            raise error_cls("%s含未登记的键：%s" % (where, ", ".join(unknown)))
        priority = entry.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise error_cls("%s的 priority 必须是整数" % where)
        rule = entry.get("rule")
        if not isinstance(rule, str) or not rule:
            raise error_cls("%s的 rule 必须是非空字符串" % where)
        if priority in seen:
            raise error_cls("%s的 priority 重复：%d" % (where, priority))
        seen.add(priority)
        items.append((priority, rule, where))
    return sorted(items, key=lambda item: item[0])


def _validate_rule(rule, where, group_names, provider_names, error_cls):
    """校验规则语法与目标策略，返回规则类型。"""
    parts = rule.split(",")
    if len(parts) < 2 or any(not part or part != part.strip() for part in parts):
        raise error_cls("%s格式错误：%r" % (where, rule))
    rule_type = parts[0]
    if rule_type not in RULE_TYPES:
        raise error_cls("%s类型不受支持：%r" % (where, rule_type))
    if rule_type == "RULE-SET":
        if len(parts) != 3:
            raise error_cls("%s格式错误：%r" % (where, rule))
        provider = parts[1]
        if provider not in provider_names:
            raise error_cls("%s引用了未登记的 Provider：%r" % (where, provider))
    if rule_type == "MATCH":
        if len(parts) != 2:
            raise error_cls("%s格式错误：%r" % (where, rule))
        target = parts[1]
    else:
        if len(parts) < 3:
            raise error_cls("%s格式错误：%r" % (where, rule))
        target = parts[2]
    if target not in group_names and target not in BUILTIN_POLICIES:
        raise error_cls("%s引用了不存在的策略：%r" % (where, target))
    return rule_type


def compile_rules(rules, group_names, provider_names=(), error_cls=PlatformError):
    """把四层规则编译成 Mihomo 的扁平规则列表。

    层顺序固定；层内按 priority 升序；输出不保留 priority 元数据。
    """
    if not isinstance(rules, dict):
        raise error_cls("rules 必须是按层组织的映射")
    unknown = sorted(set(rules) - set(RULE_LAYERS))
    if unknown:
        raise error_cls("rules：未知的规则层：%s" % ", ".join(unknown))
    missing = [layer for layer in RULE_LAYERS if layer not in rules]
    if missing:
        raise error_cls("rules：缺少规则层：%s" % ", ".join(missing))
    group_names = set(group_names)
    provider_names = set(provider_names)
    compiled = []
    for layer in RULE_LAYERS:
        for _priority, rule, where in _sorted_entries(rules[layer], layer, error_cls):
            rule_type = _validate_rule(
                rule, where, group_names, provider_names, error_cls
            )
            if rule_type == "MATCH" and layer != "fallback":
                raise error_cls("%s：MATCH 只能出现在 fallback 层" % where)
            compiled.append(rule)
    if not compiled or compiled[-1].split(",", 1)[0] != "MATCH":
        raise error_cls("rules：MATCH 必须是最后一条规则")
    if sum(1 for rule in compiled if rule.split(",", 1)[0] == "MATCH") != 1:
        raise error_cls("rules：MATCH 必须且只能有一条")
    return compiled
