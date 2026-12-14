"""DB-free helper tests for the /admin/tasks response-code controller."""

from types import SimpleNamespace

from swagger_server.response_code import admin_tasks_controller as admin_tasks


class _Query:
    def __init__(self, rows):
        self.rows = list(rows)
        self.offset_value = None
        self.limit_value = None

    def count(self):
        return len(self.rows)

    def offset(self, value):
        self.offset_value = value
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def all(self):
        return self.rows[self.offset_value:self.offset_value + self.limit_value]


def test_offset_page_uses_true_offset_not_page_number():
    query = _Query(["a", "b", "c", "d"])

    items, total = admin_tasks._offset_page(query, offset=1, limit=2)

    assert total == 4
    assert items == ["b", "c"]


def test_page_links_for_non_aligned_offset():
    links = admin_tasks._page_links("/admin/tasks?", offset=1, limit=2, total=4)

    assert links.first == "/admin/tasks?offset=0&limit=2"
    assert links.last == "/admin/tasks?offset=2&limit=2"
    assert links.next == "/admin/tasks?offset=3&limit=2"
    assert links.prev == "/admin/tasks?offset=0&limit=2"


def test_run_now_lease_defaults_above_queue_default(monkeypatch):
    monkeypatch.delenv("RUN_NOW_DEFAULT_LEASE_SECONDS", raising=False)
    task = SimpleNamespace(max_runtime=None)

    assert admin_tasks._run_now_lease_seconds(task) == 3600


def test_run_now_lease_uses_task_max_runtime_when_set(monkeypatch):
    monkeypatch.setenv("RUN_NOW_DEFAULT_LEASE_SECONDS", "3600")
    task = SimpleNamespace(max_runtime=7200)

    assert admin_tasks._run_now_lease_seconds(task) == 7200


def test_positive_interval_seconds_validation():
    assert admin_tasks._positive_interval_seconds("3600") == 3600
    assert admin_tasks._positive_interval_seconds(" 300 ") == 300
    assert admin_tasks._positive_interval_seconds("0") is None
    assert admin_tasks._positive_interval_seconds("-1") is None
    assert admin_tasks._positive_interval_seconds("every hour") is None
