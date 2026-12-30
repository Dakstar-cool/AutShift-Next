# SPDX-License-Identifier: Apache-2.0
"""Check the offline projection of the ledger without starting workers."""

from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dashboard


class Inspector(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class DashboardTests(unittest.TestCase):
    def test_empty_legacy_ledger_has_no_fabricated_measurements(self):
        page = dashboard.render({"jobs": [], "active": False}, {})
        self.assertIn("Остановлен", page)
        self.assertIn("В плане пока нет заданий", page)
        self.assertIn("Нет свежего замера", page)
        self.assertNotIn("<strong>0", page)
        self.assertNotIn("<input ", page)

    def test_only_public_labels_and_numeric_fields_reach_the_page(self):
        job = dict(task='</th><img src="bad">&', attempt="SECRET-attempt", thread="SECRET-thread",
                   turn="SECRET-turn", state="failed", prompt="SECRET-prompt", answer="SECRET-answer",
                   error="SECRET-error", decision={"usage": {"input": "SECRET-input"}})
        status = dict(jobs=[job], pending_integrations=[dict(branch="SECRET-branch")],
                      capacity=dict(profile="SECRET-profile", token="SECRET-token",
                                    host={"cpu_busy_percent": '"><script>SECRET</script>'},
                                    updated_at="SECRET-time"), error="SECRET-exception")
        page = dashboard.render(status, {"groups": [{"model": "SECRET-model"}]})
        self.assertIn("&lt;/th&gt;&lt;img src=&quot;bad&quot;&gt;&amp;", page)
        self.assertIn("Незавершённых интеграций — 1", page)
        self.assertNotIn("SECRET", page)
        self.assertIn("default-src 'none'", page)
        for tag, attrs in Inspector(page).tags:
            self.assertNotIn(tag, {"script", "iframe", "img", "link", "object", "form"})
            self.assertFalse({"src", "href", "action"} & attrs.keys())

    def test_filters_include_failed_checks_and_waiting_repairs(self):
        jobs = [
            dict(attempt="a", state="completed", edit_stage="failed"),
            dict(attempt="b", state="running", edit_stage="waiting", decision={"reasons": ["insufficient_cpu"]}),
            dict(attempt="c", state="queued", paused=True, phase="repair", edit_stage="queued"),
            dict(attempt="d", state="completed", edit_stage="passed"),
            dict(attempt="e", state="running"), dict(attempt="f", state="cancelled"),
        ]
        page = dashboard.render({"jobs": jobs, "recovery_needed": True},
                                {"queued": [dict(attempt="c", kind="edit", forecast={"estimate_seconds": 125})]})
        for text in ("Требуется восстановление", "Не хватает CPU", "На паузе", "Исправление", "2 мин",
                     "Все · 6", "В работе · 1", "Ожидают · 2", "Требуют внимания · 1", "Тесты пройдены"):
            self.assertIn(text, page)
        tags = Inspector(page).tags
        radios = [a for tag, a in tags if tag == "input"]
        self.assertEqual([a["id"] for a in radios if "checked" in a], ["all"])
        self.assertEqual({a["id"] for a in radios}, {a["for"] for tag, a in tags if tag == "label"})
        for kind in ("waiting", "issue", "running", "done", "cancelled"):
            self.assertIn(f"#{kind}:checked~.scroll tbody tr:not(.{kind})", page)

    def test_host_account_workers_and_recorded_prediction_errors(self):
        cap = dict(profile="hybrid", updated_at="2026-01-02T03:04:05+03:00",
                   host=dict(cpu_busy_percent=40, disk_mib_s=15.3, memory_available_mib=678, io_pressure=True),
                   activity=dict(mode="auto", state="active", reduced=True),
                   effective=dict(cpu_percent=27, jobs=1, reserve_mib=4096),
                   account=dict(known=True, remaining_percent=76, forecast=dict(
                       samples=4, reserve_seconds=5400, exhaustion_seconds=10800)),
                   shared=dict(active=2, slots=3, reserve_percent=51),
                   workers=dict(a=dict(samples=8, live_cpu_percent=17, rss_peak_mib=388,
                                       cpu_adjustment="applied", io_mib=6.5)))
        status = dict(active=True, capacity=cap, jobs=[dict(state="running", task="AutPlay", attempt="a")],
                      resources=dict(recorded=7, scored=5, cpu_scored=4, mae_mib=23, mae_cpu_percent=4.5,
                                     recent=[dict(kind="test", attempt="a", expected_mib=400, rss_peak_mib=360)]))
        old = deepcopy(status)
        page = dashboard.render(status, {"mae_seconds": 11.5, "scored": 3})
        self.assertEqual(old, status)
        for text in ("Гибридный день", "02.01.2026 · 00:04:05 UTC", "Бюджет снижен", "Диск перегружен",
                     "27%", "15,3 МиБ/с", "40%", "678 МиБ", "76%", "1 ч 30 мин", "3 ч", "2 / 3", "51%",
                     "17%", "388 МиБ", "Квота обновлена", "6,5 МиБ", "11,5 с", "23 МиБ", "4,5 п. п.",
                     "360 МиБ / 400 МиБ", "width:90.00%", "AutPlay"):
            self.assertIn(text, page)

    def test_expired_data_is_not_presented_as_live(self):
        cap = dict(host=dict(stale=True, cpu_busy_percent=32, disk_mib_s=43, memory_available_mib=563),
                   account=dict(known=True, refresh_due=True, remaining_percent=89, gate="codex_stale",
                                forecast=dict(reserve_seconds=36)))
        page = dashboard.render({"capacity": cap}, {})
        self.assertIn("Замер устарел", page)
        self.assertIn("Нужен новый замер", page)
        for value in ("32%", "89%", "43 МиБ/с", "563 МиБ", "36 с"):
            self.assertNotIn(value, page)
