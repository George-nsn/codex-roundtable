import threading

from codex_app_server import _normalize_approval_decision
from engine import RoundtableEngine, normalize_file_permissions, persona_work_sandbox


def test_normalize_file_permissions_deduplicates_and_filters():
    assert normalize_file_permissions(
        ["read", "workspace_write", "workspace_write", "unknown", None]
    ) == ["read", "workspace_write"]


def test_persona_work_sandbox_uses_highest_selected_permission():
    settings = {"work_sandbox": "workspace-write"}
    assert persona_work_sandbox({"file_permissions": ["read"]}, settings) == "read-only"
    assert persona_work_sandbox(
        {"file_permissions": ["read", "workspace_write"]}, settings
    ) == "workspace-write"
    assert persona_work_sandbox(
        {"file_permissions": ["read", "workspace_write", "full_write"]}, settings
    ) == "danger-full-access"


def test_persona_work_sandbox_inherits_global_setting_when_empty():
    assert persona_work_sandbox(
        {"file_permissions": []}, {"work_sandbox": "danger-full-access"}
    ) == "danger-full-access"
    assert persona_work_sandbox(
        {"file_permissions": []}, {"work_sandbox": "invalid"}
    ) == "workspace-write"


def test_approval_decision_normalizes_app_server_variants():
    available = [
        "accept",
        {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["Set-Content"]}},
        "cancel",
    ]
    assert _normalize_approval_decision("decline", available) == "cancel"
    assert _normalize_approval_decision("acceptForSession", available) == "accept"


def test_approval_round_trip_through_engine_state():
    class BusStub:
        def __init__(self):
            self.events = []

        def publish(self, event):
            self.events.append(event)

    bus = BusStub()
    engine = object.__new__(RoundtableEngine)
    engine.bus = bus
    engine._lock = threading.RLock()
    engine._approvals = {}
    engine.store = type(
        "StoreStub",
        (),
        {"settings": lambda self: {"turn_timeout": 5}},
    )()
    outcome = {}
    stop_event = threading.Event()

    worker = threading.Thread(
        target=lambda: outcome.setdefault(
            "decision",
            engine._wait_for_approval(
                "c-test",
                "m-test",
                {
                    "kind": "command",
                    "reason": "test",
                    "command": "echo ok",
                    "cwd": ".",
                    "available_decisions": ["accept", "cancel"],
                },
                stop_event,
            ),
        )
    )
    worker.start()
    for _ in range(40):
        if bus.events:
            break
        threading.Event().wait(0.05)
    event = bus.events[0]
    request = event["event"]["request"]
    engine.resolve_approval("c-test", request["id"], "accept")
    worker.join(timeout=2)

    assert event["event"]["type"] == "approval_request"
    assert request["command"] == "echo ok"
    assert outcome["decision"] == "accept"
