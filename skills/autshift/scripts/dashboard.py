# SPDX-License-Identifier: Apache-2.0
"""Offline, script-free shift snapshot. Never serialize the raw ledger into HTML."""

from collections import Counter
from datetime import datetime, timezone
from html import escape


_PROFILE = {"night": "Ночная смена", "autonomous": "Автономный день", "hybrid": "Гибридный день"}
_KIND = {"review": "Анализ", "edit": "Разработка", "test": "Тесты", "build-test": "Сборка и тесты"}
_FILTERS = {"all": "Все", "running": "В работе", "waiting": "Ожидают",
            "done": "Готовы", "issue": "Требуют внимания", "cancelled": "Отменены"}
_REASONS = {
    "codex_unmeasured": "Ожидаем замер лимитов", "codex_stale": "Нужен новый замер",
    "codex_denied": "Запуск чатов недоступен", "codex_unknown": "Лимиты неизвестны",
    "codex_reserve": "Достигнут резерв Codex", "codex_serial": "Чаты по одному",
    "codex_model_reserve": "Достигнут резерв модели", "codex_model_unknown": "Нет данных модели",
    "codex_model_serial": "Один чат на модель", "codex_model_denied": "Модель недоступна",
    "shared_stale": "Нужна сверка общего резерва", "shared_busy": "Общие места заняты",
    "shared_reserve": "Достигнут общий резерв",
    "dependency_pending": "Ожидание зависимостей", "jobs_full": "Все места заняты",
    "snapshot_stale": "Замер устарел", "check_jobs": "Проверки заняты", "paused": "На паузе",
    "edits_disabled": "Правки отключены", "next_dispatch": "Следующая выдача",
    "insufficient_cpu": "Не хватает CPU", "insufficient_memory_mib": "Не хватает памяти",
    "insufficient_disk_mib": "Не хватает места", "insufficient_vram_mib": "Не хватает видеопамяти",
    "unknown_cpu": "Нет данных CPU", "unknown_memory_mib": "Нет данных памяти",
    "unknown_disk_mib": "Нет данных диска", "unknown_vram_mib": "Нет данных видеопамяти",
}
_OUTLOOK = {
    "insufficient_history": "Мало замеров", "no_change": "Расход пока не виден",
    "reset_before_reserve": "Лимит обновится раньше резерва",
    "reset_before_exhaustion": "Лимит обновится раньше исчерпания",
    "exhausted": "Лимит исчерпан", "reset_unknown": "Неизвестен срок обновления",
    "denied": "Запуск чатов недоступен", "unknown": "Нет данных", "stale": "Данные устарели",
}


def _number(value):
    return type(value) in (float, int) and 0 <= value < 1e20


def _fmt(value, unit=""):
    if not _number(value):
        return "—"
    text = f"{value:,.1f}".removesuffix(".0").replace(",", " ").replace(".", ",")
    return text + unit


def _duration(value):
    if not _number(value):
        return "—"
    if value < 60:
        return _fmt(value, " с")
    minutes = round(value / 60)
    if minutes < 60:
        return f"{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"


def _when(value):
    try:
        at = datetime.fromtimestamp(value, timezone.utc) if _number(value) else datetime.fromisoformat(value)
        if at.tzinfo:
            return at.astimezone(timezone.utc).strftime("%d.%m.%Y · %H:%M:%S UTC")
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return "Время замера неизвестно"


def _bar(value, total=100):
    if not _number(value) or not _number(total) or not total:
        return ""
    width = min(100, 100 * value / total)
    return f'<div class="bar" aria-hidden="true"><i style="width:{width:.2f}%"></i></div>'


def _facts(pairs):
    return "<dl>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"


def _card(title, value, note, pairs, bar=""):
    return (f'<article><h2>{title}</h2><strong>{value}</strong>{bar}'
            f'<p>{note}</p>{_facts(pairs)}</article>')


def _cards(cap, forecasts, resources):
    host = cap.get("host") or {}
    account = cap.get("account") or {}
    accuracy = account.get("reserve_accuracy") or {}
    forecast = account.get("forecast") or {}
    effective = cap.get("effective") or cap
    activity = cap.get("activity") or {}
    shared = cap.get("shared") or {}
    stale = host.get("stale")
    cpu = None if stale else host.get("cpu_busy_percent")
    ram = None if stale else host.get("memory_available_mib")
    disk = None if stale else host.get("disk_mib_s")
    left = account.get("remaining_percent") if account.get("known") and not account.get("refresh_due") else None
    if left is None:
        forecast = {}
    reserve = shared.get("reserve_percent", cap.get("codex_reserve_percent"))
    activity_label = {"idle": "Компьютер свободен", "active": "Пользователь за компьютером"}.get(
        activity.get("state"), "Активность неизвестна")
    if activity.get("mode") in ("idle", "active"):
        activity_label += " · Вручную"
    if activity.get("reduced"):
        activity_label += " · Бюджет снижен"
    if host.get("io_pressure") and not stale:
        activity_label += " · Диск перегружен"
    note = "Замер устарел" if stale else f'Пик CPU за смену {_fmt(host.get("cpu_peak_percent"), "%")}'
    limits = [("Бюджет CPU", _fmt(effective.get("cpu_percent"), "%")),
              ("Резерв памяти", _fmt(effective.get("reserve_mib"), " МиБ")),
              ("Память исполнителей", _fmt(cap.get("memory_mib"), " МиБ"))]
    if shared:
        limits.append(("Общие места", f'{_fmt(shared.get("active"))} / {_fmt(shared.get("slots"))}'))
    label = _REASONS.get(account.get("gate") or cap.get("probe_wait"))
    outlook = _OUTLOOK.get(forecast.get("reason"))
    jobs = _fmt(effective.get("jobs"))
    cards = [
        _card("Загрузка CPU", _fmt(cpu, "%"), note, [
            ("Доступно памяти", _fmt(ram, " МиБ")),
            ("Минимум за смену", _fmt(host.get("memory_min_mib"), " МиБ")),
            ("Диск", _fmt(disk, " МиБ/с")), ("Замеры", _fmt(host.get("samples")))], _bar(cpu)),
        _card("Параллельность", jobs, activity_label, limits),
        _card("Остаток Codex", _fmt(left, "%"), label or outlook or (
            "Нет свежего замера" if left is None else "По текущему расходу"), [
                ("Резерв", _fmt(reserve, "%")),
                ("До резерва", _duration(forecast.get("reserve_seconds"))),
                ("До исчерпания", _duration(forecast.get("exhaustion_seconds"))),
                ("Ошибка срока резерва", (
                    _duration(accuracy.get("min_mae_seconds")) + " – " + _duration(accuracy.get("max_mae_seconds"))
                    if accuracy.get("scored") else "—")),
                ("Замеры", _fmt(forecast.get("samples")))], _bar(left)),
        _card("Ошибка прогноза", _duration(forecasts.get("mae_seconds")), "Среднее абсолютное отклонение", [
            ("Сверено по времени", _fmt(forecasts.get("scored"))),
            ("Сверено по RSS", _fmt(resources.get("scored"))),
            ("Сверено по CPU", _fmt(resources.get("cpu_scored"))),
            ("Память RSS", _fmt(resources.get("mae_mib"), " МиБ")),
            ("Загрузка CPU", _fmt(resources.get("mae_cpu_percent"), " п. п."))]),
    ]
    return '<div class="cards">' + "".join(cards) + "</div>"


def _state(job):
    state, stage = job.get("state"), job.get("edit_stage")
    if state == "cancelled":
        return "cancelled", "Отменено"
    if state in ("interrupted", "failed", "uncertain") or stage == "failed":
        return "issue", {"interrupted": "Прервано", "uncertain": "Исход неизвестен"}.get(state, "Ошибка")
    if state == "completed":
        return "done", "Тесты пройдены" if stage == "passed" else "Завершено"
    if state == "queued" or stage == "waiting":
        if job.get("paused"):
            return "waiting", "На паузе"
        reasons = (job.get("decision") or {}).get("reasons") or []
        if reasons:
            return "waiting", " · ".join(_REASONS.get(reason, "Ожидание") for reason in reasons)
        return "waiting", "Ждёт проверки" if stage == "waiting" else "В очереди"
    if state in ("running", "starting"):
        return "running", "Проверка" if stage == "checking" else "Запуск" if state == "starting" else "В работе"
    return "issue", "Статус неизвестен"


def _task(job, index):
    # Only the plan's task label is visible. Attempt IDs are internal join keys.
    label = job.get("task")
    return escape(label) if isinstance(label, str) and label else f"Задание {index}"


def _queue(jobs, forecasts, workers):
    queued = {item["attempt"]: item for item in forecasts.get("queued", [])}
    counts = Counter(all=len(jobs))
    rows = []
    for index, job in enumerate(jobs, 1):
        key = job.get("attempt")
        kind, state = _state(job)
        counts[kind] += 1
        pending = queued.get(key) or job.get("decision") or {}
        worker = workers.get(key) or {}
        correction = {"failed": "Не удалось изменить квоту", "unavailable": "Коррекция недоступна",
                      "applied": "Квота обновлена"}.get(worker.get("cpu_adjustment"))
        detail = f"<small>{correction}</small>" if correction else ""
        phase = pending.get("kind") or ("edit" if job.get("edit_stage") else "review")
        phase = "Исправление" if phase == "edit" and job.get("phase") == "repair" else _KIND.get(phase, "Операция")
        eta = (pending.get("forecast") or {}).get("estimate_seconds") if kind in ("waiting", "running") else None
        rows.append(f"""<tr class="{kind}">
<th scope="row">{_task(job, index)}<small>{phase}</small></th>
<td><span class="flag">{state}</span></td>
<td>{_duration(eta)}</td>
<td>{_fmt(worker.get('live_cpu_percent'), '%')}<small>Пик {_fmt(worker.get('cpu_peak_percent'), '%')}</small>{detail}</td>
<td>{_fmt(worker.get('rss_peak_mib'), ' МиБ')}<small>Ввод-вывод {_fmt(worker.get('io_mib'), ' МиБ')}</small></td>
<td>{_fmt(worker.get('cpu_seconds'), ' с')}<small>Замеры {_fmt(worker.get('samples'))}</small></td>
</tr>""")
    if not rows:
        return '<section><h2>Очередь</h2><p>В плане пока нет заданий.</p></section>'
    inputs = "".join(f'<input type="radio" name="view" id="{kind}" {"checked" if kind == "all" else ""}>'
                     f'<label for="{kind}">{text} · {counts[kind]}</label>' for kind, text in _FILTERS.items()
                     if counts[kind])
    return f"""<section class="queue"><h2>Очередь</h2>
<div role="group" aria-label="Фильтр по состоянию">{inputs}
<div class="scroll" tabindex="0"><table aria-label="Операции смены"><thead><tr>
<th>Задание</th><th>Состояние</th><th>Прогноз</th><th>Квота CPU</th><th>Пик RSS</th><th>Время CPU</th>
</tr></thead><tbody>{''.join(rows)}</tbody></table></div></div></section>"""


def _history(resources, jobs):
    recent = resources.get("recent") or []
    if not recent:
        return ""
    names = {j.get("attempt"): _task(j, i) for i, j in enumerate(jobs, 1)}
    rows = []
    for row in recent:
        name = names.get(row.get("attempt"), "Другая задача")
        kind = _KIND.get(row.get("kind"), "Операция")
        metrics = []
        for field, expected, unit in (("cpu_peak_percent", "expected_cpu_percent", "%"),
                                      ("rss_peak_mib", "expected_mib", " МиБ")):
            real, estimate = row.get(field), row.get(expected)
            maximum = max((x for x in (real, estimate) if _number(x)), default=0)
            metrics.append(f'<td>{_fmt(real, unit)} / {_fmt(estimate, unit)}'
                           f'{_bar(real, maximum)}{_bar(estimate, maximum)}</td>')
        rows.append(f'<tr><th scope="row">{name}<small>{kind}</small></th>{"".join(metrics)}'
                    f'<td>{_fmt(row.get("samples"))}</td></tr>')
    return f"""<section><h2>Недавние операции</h2>
<p>Записано {_fmt(resources.get('recorded'))} · <b>Пик</b> и <em>прогноз</em> в масштабе каждой пары</p>
<div class="scroll" tabindex="0"><table aria-label="Пики и прогнозы"><thead>
<tr><th>Задание</th><th>CPU</th><th>Память RSS</th><th>Замеры</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div></section>"""


def render(status, forecasts):
    """Render a read-only local report. No URLs, secret fields or script data."""
    jobs = status.get("jobs") or []
    cap = status.get("capacity") or {}
    resources = status.get("resources") or {}
    profile = _PROFILE.get(cap.get("profile"), "Обзор смены")
    state = "Работает" if status.get("active") else "Остановлен"
    if status.get("active") and status.get("draining"):
        state = "Завершает работу"
    elif status.get("active") and cap.get("waiting_until") is not None:
        state = "Ожидание до " + _when(cap["waiting_until"])
    alert = "Требуется восстановление" if status.get("recovery_needed") else (
        "Ошибка диспетчера" if status.get("error") else "")
    integrations = len(status.get("pending_integrations") or [])
    if integrations:
        alert = (alert + " · " if alert else "") + f"Незавершённых интеграций — {integrations}"
    banner = f'<aside>{alert}</aside>' if alert else ""
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AutShift Next · {profile}</title><style>{_STYLE}</style></head>
<body><main><header><div><div class="brand">AUTSHIFT <b>NEXT</b></div><h1>{profile}</h1></div>
<div class="stamp"><span class="flag">{state}</span><small>{_when(cap.get('updated_at'))}</small></div></header>
{banner}{_cards(cap, forecasts, resources)}
{_queue(jobs, forecasts, cap.get("workers") or {})}
{_history(resources, jobs)}
<footer>Локальный снимок · Создайте отчёт заново для обновления. Прочерк означает отсутствие данных.</footer>
</main></body></html>"""


_STYLE = """
*{box-sizing:border-box}
:root{color-scheme:dark;--bg:#0b111c;--panel:#131e30;--muted:#a9bad3;--line:#2b3c54;
      --mint:#68e0bc;--blue:#8ebeff;--amber:#ffce85;--red:#ff9eae;--ink:#f2f6ff}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif;
     font-variant-numeric:tabular-nums}
main{width:min(1280px,94%);margin:clamp(20px,4vw,60px) auto}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:24px}
h1,h2,p,dl{margin:0}h1{font-size:clamp(28px,4vw,44px);letter-spacing:-.03em}
h2{font-size:20px;margin-bottom:12px}article h2{color:var(--muted);font-size:15px;margin-bottom:4px}
.brand{font-weight:750;letter-spacing:.16em;font-size:13px}.stamp{text-align:right}
b,.done{color:var(--mint)}em,.running{color:var(--blue);font-style:normal}.issue{color:var(--red)}
.waiting,aside{color:var(--amber)}.cancelled,small,p,dt,footer{color:var(--muted)}
aside{border-left:3px solid;margin-bottom:20px;padding:8px 14px;background:#271f18}
.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
section,article{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:20px}
article{display:flex;flex-direction:column;--color:var(--blue)}
article:nth-child(3){--color:var(--mint)}strong{font-size:32px;line-height:1.3}
small{display:block;font-weight:400;font-size:13px;margin-top:3px}
p{font-size:14px;margin:10px 0 16px}
.bar{background:#263449;border-radius:4px;height:5px;margin-top:8px}
.bar i{display:block;height:100%;border-radius:4px;background:var(--color,var(--mint))}
.bar+.bar{--color:var(--blue);margin-top:4px}
dl{margin-top:auto;display:grid;grid-template-columns:1fr auto;gap:6px;padding-top:12px;
   border-top:1px solid var(--line);font-size:14px}
dd{margin:0;text-align:right;font-weight:550}
section{margin-top:18px}.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:620px}
.queue table{min-width:820px}th,td{text-align:left;padding:13px 10px;border-bottom:1px solid var(--line)}
tbody tr{color:var(--ink)}tbody tr:hover{background:#1b2a40}
tbody th{max-width:230px;overflow-wrap:anywhere}tbody th,td{color:var(--ink)}
thead{font-size:13px;color:var(--muted)}td .bar{max-width:240px}
.flag{font-size:14px;font-weight:600}.flag:before{content:"";display:inline-block;width:8px;height:8px;
     border-radius:50%;background:currentColor;margin:0 7px 1px 0}
.queue td:nth-child(2){color:inherit;max-width:220px}
input{position:absolute;opacity:0;width:1px;height:1px}
label{display:inline-block;cursor:pointer;font-size:14px;background:#1d2c43;color:var(--muted);
      margin:0 7px 8px 0;padding:7px 12px;border-radius:8px}
input:checked+label{background:var(--mint);color:#082322;font-weight:650}
input:focus-visible+label,.scroll:focus-visible{outline:2px solid white;outline-offset:2px}
footer{font-size:13px;margin-top:20px}
@media(max-width:1100px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:620px){.cards{grid-template-columns:1fr}.stamp{text-align:left}section,article{padding:16px}}
@media print{section,article,tr{break-inside:avoid}.scroll{overflow:visible}.queue table,table{min-width:0}}
""" + "".join(f"#{kind}:checked~.scroll tbody tr:not(.{kind}){{display:none}}"
              for kind in _FILTERS if kind != "all")
