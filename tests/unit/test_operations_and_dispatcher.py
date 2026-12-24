from __future__ import annotations

import threading
import time

import pytest

from sd_mcp_bridge.main_dispatcher import MainThreadDispatcher
from sd_mcp_bridge.operations import OperationStore
from sd_mcp_bridge.protocol import BridgeRPCError, ErrorCode


def test_operation_store_idempotency_conflict_and_caller_isolation() -> None:
    store = OperationStore(instance_id="inst_1", max_records=3)

    rec, is_new = store.register_or_get("caller_a", "op_1", "graph.create_node", {"a": 1})
    assert is_new
    assert rec.status == "queued"

    # Identical retry returns same record, never creates new
    rec2, is_new2 = store.register_or_get("caller_a", "op_1", "graph.create_node", {"a": 1})
    assert not is_new2
    assert rec2 is rec

    # Same operation_id with different params -> OPERATION_ID_CONFLICT
    with pytest.raises(BridgeRPCError) as exc_info:
        store.register_or_get("caller_a", "op_1", "graph.create_node", {"a": 2})
    assert exc_info.value.code == ErrorCode.OPERATION_ID_CONFLICT

    # Another caller cannot read caller_a's operation
    other_status = store.get_status("caller_b", "op_1")
    assert other_status["status"] == "unknown"

    # Running record must not be evicted when store exceeds max_records
    store.mark_running("caller_a", "op_1")
    for idx in range(5):
        oid = f"op_done_{idx}"
        store.register_or_get("caller_a", oid, "graph.create_node", {"i": idx})
        store.mark_succeeded("caller_a", oid, {"ok": idx})
    assert store.get_status("caller_a", "op_1")["status"] == "running"


def test_dispatcher_cancels_queued_before_start_and_marks_running_unknown() -> None:
    started_slow = threading.Event()
    release_slow = threading.Event()
    second_ran = threading.Event()

    def slow_handler(params: dict) -> dict:
        started_slow.set()
        release_slow.wait(timeout=5.0)
        return {"done": True}

    def second_handler(params: dict) -> dict:
        second_ran.set()
        return {"second": True}

    dispatcher = MainThreadDispatcher(
        {"slow": slow_handler, "second": second_handler},
        use_qt=False,
    )
    store = OperationStore(instance_id="inst_1")

    try:
        # 1. Start slow operation that times out AFTER starting -> OUTCOME_UNKNOWN
        store.register_or_get("caller_a", "op_slow", "slow", {})
        slow_err_box: list[BridgeRPCError] = []

        def run_slow() -> None:
            try:
                dispatcher.invoke_sync(
                    "slow",
                    {},
                    timeout_sec=0.15,
                    is_write=True,
                    operation_id="op_slow",
                    on_started=lambda: store.mark_running("caller_a", "op_slow"),
                    on_completed=lambda res: store.mark_succeeded("caller_a", "op_slow", res),
                )
            except BridgeRPCError as e:
                slow_err_box.append(e)

        t1 = threading.Thread(target=run_slow)
        t1.start()
        assert started_slow.wait(timeout=2.0)

        # 2. While slow is occupying main thread, enqueue second with short timeout -> cancelled BEFORE start
        store.register_or_get("caller_a", "op_second", "second", {})
        with pytest.raises(BridgeRPCError) as second_exc:
            dispatcher.invoke_sync(
                "second",
                {},
                timeout_sec=0.05,
                is_write=True,
                operation_id="op_second",
                on_cancelled=lambda msg: store.mark_cancelled("caller_a", "op_second", msg),
            )
        assert second_exc.value.code == ErrorCode.MAIN_THREAD_TIMEOUT
        assert store.get_status("caller_a", "op_second")["status"] == "cancelled"

        t1.join(timeout=2.0)
        assert len(slow_err_box) == 1
        assert slow_err_box[0].code == ErrorCode.OUTCOME_UNKNOWN

        # Release slow handler; second must NEVER execute, and slow must record succeeded!
        release_slow.set()
        time.sleep(0.15)
        assert not second_ran.is_set()
        assert store.get_status("caller_a", "op_slow")["status"] == "succeeded"
    finally:
        release_slow.set()
        dispatcher.shutdown()


def test_dispatcher_rejects_write_during_modal_dialog() -> None:
    dispatcher = MainThreadDispatcher(
        {"write_op": lambda p: {"ok": True}, "read_op": lambda p: {"ok": True}},
        use_qt=False,
        modal_check=lambda: True,
    )
    try:
        # Read allowed, write blocked with BUSY
        assert dispatcher.invoke_sync("read_op", {}, is_write=False) == {"ok": True}
        with pytest.raises(BridgeRPCError) as exc:
            dispatcher.invoke_sync("write_op", {}, is_write=True)
        assert exc.value.code == ErrorCode.BUSY
    finally:
        dispatcher.shutdown()
