import asyncio
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import time_ns
import unittest
from uuid import uuid4

from game_automation_framework.adapters import DriverAdapter
from game_automation_framework.game_packages.dnf import create_version
from game_automation_framework.game_packages.dnf.client_versions.fixture import LAYOUT as ORIGINAL_LAYOUT
from game_automation_framework.game_packages.dnf.client_versions.fixture_alt import LAYOUT as ALTERNATE_LAYOUT
from game_automation_framework.contracts import ApiFault
from game_automation_framework.xui.observation import known, runtime_rows


async def inventory_state(driver, target, deadline):
    return await driver.native_query(
        target, "semantic.read", {"name": "inventory_state"},
        deadline=deadline, operation_id=uuid4().hex,
    )


async def act(driver, target, action, deadline):
    description = await driver.describe(target)
    binding = {"target": target, "context_ref": description["context_ref"], "action": action,
               "operation_id": uuid4().hex, "action_id": f"{time_ns() // 1_000_000}:{uuid4()}"}
    receipt = await driver.submit(binding, deadline=deadline)
    while receipt["status"] in {"accepted", "running"}:
        receipt = await driver.wait_status(binding, cursor=receipt.get("cursor"), deadline=deadline)
    if receipt["status"] != "observed":
        raise AssertionError(f"{description['driver']} could not confirm {action}: {receipt}")


async def verify_inventory_isolation(driver, first, second):
    """Exercise two already attached targets with a verified initial panel state."""
    if first["client_instance_id"] == second["client_instance_id"]:
        raise AssertionError("Expected two negotiated client instances")
    targets = first, second
    loop = asyncio.get_running_loop()

    async def read_all(deadline):
        return await asyncio.gather(*(inventory_state(driver, target, deadline) for target in targets))

    async def change(target, value, deadline):
        await act(driver, target, {"kind": "set_panel_open", "panel": "inventory", "open": value}, deadline)

    async def expect(values, deadline):
        while True:
            sampled = await read_all(deadline)
            if tuple(state["open"] for state in sampled) == values:
                return sampled
            if loop.time() >= deadline:
                raise AssertionError(f"Inventory readback for {targets} did not reach {values}: {sampled}")
            await asyncio.sleep(0.03)

    initial = await read_all(loop.time() + 5)
    original = tuple(state["open"] for state in initial)
    if any(type(value) is not bool for value in original):
        raise AssertionError(f"Both panels must be readable before dispatch: {initial}")
    reports = {"initial": initial}
    touched = set()
    try:
        deadline = loop.time() + 5
        touched.add(0)
        await change(first, not original[0], deadline)
        reports["first_only"] = await expect((not original[0], original[1]), deadline)
        deadline = loop.time() + 5
        touched.add(1)
        results = await asyncio.gather(change(first, original[0], deadline),
                                       change(second, not original[1], deadline), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        reports["concurrent"] = await expect((original[0], not original[1]), deadline)
    finally:
        deadline = loop.time() + 5
        current = await read_all(deadline)
        for index in sorted(touched):
            if current[index]["open"] is not original[index]:
                await change(targets[index], original[index], deadline)
        reports["restored"] = await expect(original, deadline)
    return reports


MOCK = os.environ.get("GAME_AUTOMATION_DRIVER_MOCK")


@unittest.skipUnless(MOCK and Path(MOCK).is_file() and os.name == "nt", "requires driver-mock.exe")
class MultiInstancePipeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configs = []
        self.processes = []
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = Path(temporary.name)
        for layout, keys in (
            (ORIGINAL_LAYOUT, ("inventory_main_tab01", "inventory_main_tab02", "inventory_main_tab03")),
            (ALTERNATE_LAYOUT, ("companions", "bag", "wardrobe")),
        ):
            path = source / layout
            path.parent.mkdir(parents=True)
            tabs = "".join(f'<CNTab ButtonName="STR:&lt;20::{key}&gt;"/>' for key in keys)
            path.write_text(f'<ROOT><CONTROL><CNTabGroup ID="STR:0">{tabs}</CNTabGroup></CONTROL></ROOT>',
                            encoding="utf-8")
        for index, alternate in enumerate((False, True, True)):
            pipe = r"\\.\pipe\ga-multi-" + uuid4().hex
            process = subprocess.Popen(
                [MOCK, *(("--alternate",) if alternate else ()), pipe],
                creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.addCleanup(self.stop, process)
            self.processes.append(process)
            self.configs.append({
                "environment_id": f"fixture-{index}", "pipe": pipe,
                "expected_driver": "mock-alt" if alternate else "mock",
                "expected_build": "fixture-alt-v1" if alternate else "fixture-v1",
                "xui_source": str(source),
            })
        self.driver = DriverAdapter(self.configs, None, version_factory=create_version)
        self.addAsyncCleanup(self.driver.close)
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(10):
            while len(discovered := await self.driver.list_targets()) != len(self.configs):
                await asyncio.sleep(0.03)
        self.targets = [entry["target"] for entry in sorted(discovered, key=lambda row: row["target"]["environment_id"])]
        await asyncio.gather(*(act(self.driver, target, {"kind": "select_character", "name": "QA"},
                                   loop.time() + 5) for target in self.targets))

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            process.wait(3)

    async def test_mixed_versions_route_to_distinct_inventory_layouts(self):
        main, alternate, _ = self.targets
        loop = asyncio.get_running_loop()
        report = await verify_inventory_isolation(self.driver, main, alternate)
        self.assertEqual([read["open"] for read in report["first_only"]], [True, False])
        self.assertEqual([read["open"] for read in report["concurrent"]], [False, True])

        deadline = loop.time() + 5
        await asyncio.gather(*(act(self.driver, target, {"kind": "set_panel_open", "panel": "inventory",
                                                       "open": True}, deadline)
                               for target in (main, alternate)))
        results = await asyncio.gather(*(self.driver.xui_observe(
            target, selector={"kind": "xui", "id": layout}, deadline=deadline,
        ) for target, layout in zip((main, alternate), (ORIGINAL_LAYOUT, ALTERNATE_LAYOUT), strict=True)))
        self.assertEqual([result["coverage"]["scope"] for result in results],
                         [ORIGINAL_LAYOUT, ALTERNATE_LAYOUT])
        self.assertTrue(all(result["coverage"]["complete"] for result in results))
        self.assertEqual([result["_projection_data"]["pet_tab"] for result in results],
                         ["宠物", "Companions"])
        for result, labels in zip(results, (("物品", "装扮", "宠物"), ("Companions", "Bag", "Wardrobe")),
                                  strict=True):
            rows = runtime_rows(result["document"]["root"])
            self.assertEqual(tuple(known(row, "text") for _ref, _parent, row in rows
                                   if known(row, "role") == "tab"), labels)
        with self.assertRaises(ApiFault) as wrong_layout:
            await self.driver.xui_observe(alternate, selector={"kind": "xui", "id": ORIGINAL_LAYOUT},
                                          deadline=deadline)
        self.assertEqual(wrong_layout.exception.code, "UNSUPPORTED_CAPABILITY")

    async def test_same_version_isolates_overlapping_local_handles_and_snapshots(self):
        _, alternate, peer = self.targets
        loop = asyncio.get_running_loop()
        report = await verify_inventory_isolation(self.driver, alternate, peer)
        self.assertEqual([read["open"] for read in report["concurrent"]], [False, True])

        open_inventory = {"kind": "set_panel_open", "panel": "inventory", "open": True}
        close_inventory = {**open_inventory, "open": False}
        # New fixtures qualify a local generation by instance. Compare both parts.
        deadline = loop.time() + 5
        await asyncio.gather(*(act(self.driver, target, open_inventory, deadline) for target in (alternate, peer)))
        left, right = await asyncio.gather(*(inventory_state(self.driver, target, deadline)
                                              for target in (alternate, peer)))
        self.assertTrue(left["open"] and right["open"])
        self.assertEqual(left["scope"], right["scope"])
        self.assertNotEqual(left["windowRef"], right["windowRef"])
        self.assertEqual(left["windowRef"].rsplit("/", 1)[1], right["windowRef"].rsplit("/", 1)[1])
        selector = {"kind": "xui", "id": ALTERNATE_LAYOUT}
        snapshot = await self.driver.xui_observe(alternate, selector=selector, deadline=deadline)
        with self.assertRaises(ApiFault) as cross_instance:
            await self.driver.xui_observe(peer, selector=selector, snapshot_ref=snapshot["snapshot_ref"],
                                          deadline=deadline)
        self.assertEqual(cross_instance.exception.code, "SNAPSHOT_EXPIRED")
        await act(self.driver, alternate, close_inventory, deadline)
        self.assertEqual(await inventory_state(self.driver, peer, deadline), right)
        self.assertEqual(await inventory_state(self.driver, alternate, deadline),
                         {"open": False, "windowRef": None, "scope": {"character": "QA", "scene": "town"}})

    async def test_disconnected_target_does_not_break_peer(self):
        _, alternate, peer = self.targets
        self.stop(self.processes[1])
        deadline = asyncio.get_running_loop().time() + 5
        with self.assertRaises(ApiFault):
            await inventory_state(self.driver, alternate, deadline)
        self.assertEqual(await inventory_state(self.driver, peer, deadline),
                         {"open": False, "windowRef": None, "scope": {"character": "QA", "scene": "town"}})

    async def test_control_contention_and_cancel_are_instance_scoped(self):
        from game_automation_framework.diagnostics import Diagnostics
        from game_automation_framework.registry import build_registry
        from game_automation_framework.runtime import Runtime

        first, second, _ = self.targets
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        runtime = Runtime(database=root / "runs.sqlite3", client=self.driver,
                          evidence=Diagnostics(root / "evidence"), models={}, registry=build_registry())
        await runtime.initialize()
        self.addAsyncCleanup(runtime.close)
        deadline = asyncio.get_running_loop().time() + 5
        # Fixture setup supplies town identity for the real movement behavior.
        await act(self.driver, first, {"kind": "mock.navigation", "scene": "town"}, deadline)

        def request(target, name, parameters):
            return {"target": target, "behavior": {"name": name, "version": "1.0"},
                    "parameters": parameters, "submission_id": uuid4().hex, "timeout_ms": 6000}

        move = {"direction": "right", "duration_ms": 1800, "character": "QA", "town_id": 39,
                "town_area_id": 0, "start": {"min_x": -1, "max_x": 1, "min_y": -1, "max_y": 1},
                "goal": {"min_x": 175, "max_x": 185, "min_y": -1, "max_y": 1}}
        first_run = await runtime.start_behavior(request(first, "town.short_move", move))
        first_id = first_run["run_id"]
        async with asyncio.timeout(3):
            while True:
                view = (await runtime.get_run({"run_id": first_id}))["run"]
                operation = view["active_operation_id"]
                if operation:
                    trace = await runtime.evidence.get_operation_trace({"operation_id": operation})
                    if any(entry["phase"] == "accepted" for entry in trace["operations"]):
                        break
                self.assertEqual(runtime.control_state(first), "busy", view)
                await asyncio.sleep(0.01)
        with self.assertRaises(ApiFault) as busy:
            await runtime.start_behavior(request(first, "town.short_move", move))
        self.assertEqual(busy.exception.code, "CONTROL_BUSY")
        second_run, _ = await asyncio.gather(
            runtime.start_behavior(request(second, "ui.set_panel_open", {"panel": "inventory", "open": True})),
            runtime.cancel_run({"run_id": first_id, "reason": "isolation test"}),
        )
        async with asyncio.timeout(5):
            for handle in (first_run, second_run):
                while True:
                    view = (await runtime.get_run({"run_id": handle["run_id"], "wait_timeout_ms": 100}))["run"]
                    if view["state"] == "finished":
                        break
        self.assertEqual(view["action_result"]["status"], "succeeded", view)
        cleanup = await runtime.cancel_run({"run_id": first_id, "reason": "read cancellation"})
        self.assertEqual(cleanup["cancellation"]["owned_inputs_state"], "released", cleanup)
        deadline = asyncio.get_running_loop().time() + 5
        self.assertFalse((await inventory_state(self.driver, first, deadline))["open"])
        self.assertTrue((await inventory_state(self.driver, second, deadline))["open"])
