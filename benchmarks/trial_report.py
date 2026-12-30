# SPDX-License-Identifier: Apache-2.0
"""Descriptive statistics for matched, fixed-deadline shift trials.

Only public labels and aggregate measurements leave this module. Never embed
task IDs, arbitrary server strings, account details or a copy of the input.
"""

from collections import Counter
import math
import re
from statistics import median


_ARMS = {"plain": "Обычный Codex", "night": "Ночь", "autonomous": "Автономный день",
         "hybrid": "Гибридный день"}
_STATES = ("ok", "failed", "timeout", "quota", "blocked")
_COUNTS = ("attempts", "failures", "regressions", "interventions")
_TOKENS = ("totalTokens", "inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")
_LIMITS = ("jobs", "cpu_percent", "memory_mib", "reserve_mib", "codex_reserve_percent")
_SENSORS = {"cpu_peak_pct": max, "free_min_mib": min, "rss_peak_mib": max, "quota_min_pct": min,
            "interactive_p95_ms": median, "wait_s": median}


def _count(value):
    return type(value) is int and value >= 0


def _measurement(value):
    return _count(value) or type(value) is float and math.isfinite(value) and value >= 0


def _index(data):
    """Do not silently count duplicate runs, tasks or re-accepted retries."""
    rounds, tasks = data["rounds"], data["tasks"]
    if (type(data["simulated"]) is not bool or not _count(rounds) or not rounds
            or not _count(data["budget_s"]) or not data["budget_s"]
            or not isinstance(tasks, list) or not tasks or not all(isinstance(t, str) and t for t in tasks)
            or len(set(tasks)) != len(tasks)):
        raise ValueError("invalid trial plan")
    expected = frozenset(tasks)
    index = {name: {} for name in _ARMS}
    for row in data["runs"]:
        arm, number, accepted = row["arm"], row["round"], row["accepted"]
        if (arm not in index or not _count(number) or not 1 <= number <= rounds
                or number in index[arm] or row["status"] not in _STATES):
            raise ValueError("invalid or duplicate trial arm and round")
        if (not isinstance(accepted, list) or not all(isinstance(t, str) and t in expected for t in accepted)
                or len(set(accepted)) != len(accepted)):
            raise ValueError("invalid accepted tasks")
        if (not _measurement(row["wall_s"]) or not all(_count(row[k]) for k in _COUNTS)
                or any(row.get(k) is not None and not _measurement(row[k]) for k in _SENSORS)):
            raise ValueError("invalid trial measurement")
        usage = row.get("usage")
        if usage is not None and (
                not isinstance(usage, dict) or not all(_count(usage.get(k)) for k in _TOKENS)
                or usage["cachedInputTokens"] > min(usage["totalTokens"], usage["inputTokens"])
                or usage["reasoningOutputTokens"] > usage["outputTokens"]):
            raise ValueError("invalid token counters")
        index[arm][number] = row
    return index


def _ratio(value, denominator, scale=1):
    return value * scale / denominator if denominator else None


def _median(values):
    return median(values) if values else None


def _complete(row, size):
    return row["status"] == "ok" and len(row["accepted"]) == size and not row["regressions"]


def _clean(row, size):
    return _complete(row, size) and not row["failures"] and not row["interventions"]


def _aggregate(rows, size, rounds):
    runs = len(rows)
    states = Counter(row["status"] for row in rows)
    accepted = [len(row["accepted"]) for row in rows]
    wall = [row["wall_s"] for row in rows]
    complete = [row for row in rows if _complete(row, size)]
    usage = [row["usage"] for row in rows if row.get("usage") is not None]
    tokens = None
    if runs and len(usage) == runs:
        tokens = {k: sum(item[k] for item in usage) for k in _TOKENS}
        tokens["uncachedInputTokens"] = tokens["inputTokens"] - tokens["cachedInputTokens"]
        tokens["tokens_per_accepted"] = _ratio(tokens["totalTokens"], sum(accepted))
    readings = {k: [row[k] for row in rows if row.get(k) is not None] for k in _SENSORS}
    settings = {}
    for key in _LIMITS:
        values = [(row.get("settings") or {}).get(key) for row in rows]
        if values and all(_count(v) and v == values[0] for v in values):
            settings[key] = values[0]
    return dict(
        runs=runs, missing=rounds - runs, statuses={name: states[name] for name in _STATES},
        planned=runs * size, accepted=sum(accepted), accepted_median=_median(accepted),
        accepted_pct=_ratio(sum(accepted), runs * size, 100),
        full_successes=len(complete), unattended_full=sum(not row["interventions"] for row in complete),
        clean_successes=sum(_clean(row, size) for row in rows),
        success_pct=_ratio(len(complete), runs, 100),
        wall_s=sum(wall), wall_median_s=_median(wall),
        goodput_per_h=_ratio(sum(accepted), sum(wall), 3600),
        usage_runs=len(usage), usage=tokens, settings=settings,
        sensor_runs={k: len(v) for k, v in readings.items()},
        wait_total_s=sum(readings["wait_s"]) if runs and len(readings["wait_s"]) == runs else None,
        human_minutes=None,
        **{k: f(readings[k]) if readings[k] else None for k, f in _SENSORS.items()},
        **{k: sum(row[k] for row in rows) for k in _COUNTS},
    )


def _paired(plain, candidate, size):
    numbers = sorted(n for n in plain.keys() & candidate.keys()
                     if all(_clean(row, size) and row["wall_s"] > 0 for row in (plain[n], candidate[n])))
    pairs = [(plain[n], candidate[n]) for n in numbers]

    def relative(metric):
        changes = []
        for base, other in pairs:
            before, after = metric(base), metric(other)
            if before and after is not None:
                changes.append((after - before) * 100 / before)
        return _median(changes), len(changes)

    wall, _ = relative(lambda row: row["wall_s"])
    tokens, token_pairs = relative(lambda row: (row.get("usage") or {}).get("totalTokens"))
    latency, latency_pairs = relative(lambda row: row.get("interactive_p95_ms"))
    return dict(pairs=len(pairs), rounds=numbers, wall_delta_pct=wall,
                wall_saved_s=_median([a["wall_s"] - b["wall_s"] for a, b in pairs]),
                tokens_delta_pct=tokens, token_pairs=token_pairs,
                interactive_p95_delta_pct=latency, latency_pairs=latency_pairs)


def summary(data):
    """Aggregate observed runs, including partial work, with separate paired effects."""
    index = _index(data)
    size, rounds = len(data["tasks"]), data["rounds"]
    return dict(simulated=data["simulated"], rounds=rounds, task_count=size, budget_s=data["budget_s"],
                arms={k: _aggregate(list(v.values()), size, rounds) for k, v in index.items()},
                paired_vs_plain={k: _paired(index["plain"], v, size) for k, v in index.items() if k != "plain"})


def _fmt(number, suffix="", *, signed=False):
    if number is None:
        return "—"
    text = f"{number:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return ("+" if signed and number > 0 else "") + text + suffix


def _row(*values):
    return "| " + " | ".join(map(str, values)) + " |"


def _table(title, columns, rows):
    return ["", "## " + title, "", _row("Режим", *columns), _row("---", *(["---:"] * len(columns))),
            *[_row(_ARMS[key], *values) for key, values in rows]]


def _reading(arm, field):
    count = arm["sensor_runs"][field]
    label = _fmt(arm[field])
    return label if not count or count == arm["runs"] else f"{label} ({count}/{arm['runs']})"


def _labels(data):
    suite = data.get("suite")
    if suite == "PublicDemo" and data["simulated"]:
        suite = "Открытый контрольный пример"
    elif suite not in ("AutPlay", "AutShift", "AutShift Next"):
        suite = "Закрытый набор"
    model = data.get("model") or ""
    if not re.fullmatch(r"(?:gpt-\d(?:\.\d+)?(?:-(?:codex|luna|mini|max|spark|nano|pro))*|o[134](?:-mini)?)", model):
        model = "—"
    effort = data.get("effort")
    if effort not in ("minimal", "low", "medium", "high", "xhigh", "auto", "default"):
        effort = "—"
    fingerprint = data.get("fingerprint") or ""
    tag = fingerprint[:12] if re.fullmatch("[a-fA-F0-9]{64}", fingerprint) else "—"
    return f"{suite} · модель {model} · уровень рассуждения {effort} · отпечаток набора `{tag}`"


def markdown(data):
    """Produce a standalone Russian report using only whitelisted fields."""
    report = summary(data)
    arms, pairs = report["arms"], report["paired_vs_plain"]
    title = "ИМИТАЦИЯ · " if report["simulated"] else ""
    lines = [f"# {title}AutShift Next · сравнение режимов", "", _labels(data), "",
             f"Запланировано раундов на режим — {report['rounds']}. Задач в очереди — {report['task_count']}. "
             f"Срок на один запуск — {report['budget_s']} с."]
    if report["simulated"]:
        lines += ["", "**Имитация.** Прогон проверяет стенд. По этим данным нельзя оценивать "
                  "производительность реальных чатов, расход подписки или пользу смены."]
    lines += _table("Приёмка в срок", ["Запуски", "Принято", "Доля, %", "Полный успех", "Без вмешательств",
                                     "Медиана задач", "Задач/ч", "Медиана времени, с"],
                    ((k, (f"{a['runs']}/{report['rounds']}", f"{a['accepted']}/{a['planned']}",
                          _fmt(a["accepted_pct"]), a["full_successes"], a["unattended_full"],
                          _fmt(a["accepted_median"]), _fmt(a["goodput_per_h"]), _fmt(a["wall_median_s"])))
                     for k, a in arms.items()))
    lines += ["", "Полный успех требует принятия всей очереди в срок, успешного завершения и отсутствия "
              "регрессий. В столбце «Без вмешательств» учтены только такие запуски. Производительность равна "
              "числу принятых в срок задач, делённому на суммарные часы всех наблюдаемых запусков, включая "
              "неудачные. Пропущенные раунды в знаменатель не входят."]
    lines += _table("Сбои и участие человека", ["Попытки", "Неудачные", "Регрессии", "Вмешательства",
                    "Сбой", "Тайм-аут", "Лимит", "Блокировка"],
                    ((k, [a[x] for x in _COUNTS] + [a["statuses"][x] for x in _STATES[1:]])
                     for k, a in arms.items()))
    lines += ["", "Последние четыре столбца показывают исходы запусков. Вмешательства учитывают фактические "
              "ручные действия. Запросы помощи могли остаться незамеченными. **Время работы человека не "
              "измерялось.** Вывод об экономии труда пока невозможен."]
    lines += _table("Нагрузка и лимиты", ["Пик CPU, %", "Мин. свободно, МиБ", "Пик RSS, МиБ",
                    "Мин. остаток Codex, %", "Отклик p95, мс", "Ожидание, с"],
                    ((k, tuple(_reading(a, field) for field in _SENSORS)) for k, a in arms.items()))
    lines += ["", "CPU и доступная память относятся ко всей машине. RSS суммируется по дереву процессов "
              "стенда, так что общие страницы могут учитываться несколько раз. "
              "Минимум остатка Codex относится ко всему аккаунту. В двух последних столбцах показаны медианы "
              "по запускам для p95 искусственной операции (пробуждение потока и разбор одного модуля Python) "
              "и суммы ожиданий очереди. Параллельные ожидания "
              "могут пересекаться. В скобках указано неполное покрытие замерами. Прочерк означает отсутствие оценки."]
    if any(a["settings"] for a in arms.values()):
        lines += _table("Настройки запусков", ["Слоты", "CPU, %", "Бюджет памяти, МиБ", "Резерв RAM, МиБ",
                        "Резерв Codex, %"],
                        ((k, [_fmt(a["settings"].get(field)) for field in _LIMITS]) for k, a in arms.items()))
        lines += ["", "Показаны совпадающие настройки всех наблюдаемых запусков режима. Бюджеты относятся "
                  "к управляемым процессам. В переносимом режиме ОС жёсткие квоты не применяются."]
    lines += _table("Расход токенов", ["Учёт", "Всего", "Ввод без кэша", "Из кэша", "Вывод",
                    "Из них рассуждение", "Всего на принятую задачу"],
                    ((k, [f"{a['usage_runs']}/{a['runs']}", *[_fmt((a["usage"] or {}).get(field))
                          for field in ("totalTokens", "uncachedInputTokens", "cachedInputTokens",
                                        "outputTokens", "reasoningOutputTokens", "tokens_per_accepted")]])
                     for k, a in arms.items()))
    lines += ["", "При неполном учёте токенов итог неизвестен. Кэш уже входит во ввод, рассуждение входит "
              "в вывод. По токенам нельзя определить списание лимитов или стоимость."]
    lines += _table("Парные изменения относительно обычного Codex",
                    ["Пары", "Время, %", "Сэкономлено, с", "Пары по токенам", "Токены, %",
                     "Пары по отклику", "Отклик p95, %"],
                    ((k, (p["pairs"], _fmt(p["wall_delta_pct"], signed=True), _fmt(p["wall_saved_s"]),
                          p["token_pairs"], _fmt(p["tokens_delta_pct"], signed=True), p["latency_pairs"],
                          _fmt(p["interactive_p95_delta_pct"], signed=True))) for k, p in pairs.items()))
    lines += ["", "Сопоставлены только полные успехи одного раунда с положительной длительностью, без "
              "неудачных попыток и ручных действий в обоих режимах. Показаны медианы индивидуальных изменений. "
              "Проценты рассчитаны от обычного Codex при известной ненулевой базе. Отрицательный процент "
              "означает уменьшение показателя. Отбор полных успехов может скрывать цену сбоев."]
    if any(a["missing"] or a["clean_successes"] != a["runs"] for a in arms.values()):
        lines += ["", "**Есть пропуски или запуски вне парного сравнения.** Учитывайте результаты всей очереди."]
    if any(p["pairs"] < 2 for p in pairs.values()):
        lines += ["", "**Повторных пар недостаточно для оценки устойчивости.**"]
    lines += ["", "## Как применять результаты", "",
              "- **Ночь.** Смотрите, сколько задач принято к сроку и сколько раз вся очередь прошла без "
              "вмешательств. Короткий запуск нельзя экстраполировать на полную ночь.",
              "- **Автономный день.** Сопоставляйте принятые задачи в час с ожиданиями, регрессиями и остатком Codex.",
              "- **Гибридный день.** Сопоставляйте отклик p95 с обычным Codex, пиком CPU и минимумом доступной "
              "памяти. Для оценки совместной работы нужны отдельные замеры времени человека."]
    return "\n".join(lines) + "\n"
