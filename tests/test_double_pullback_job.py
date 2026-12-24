"""双回踩日终挂点单测：开关/成功后入队/失败故障卡/不阻塞主流程。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

D = Path(__file__).resolve().parent.parent / "app"
if str(D) not in sys.path:
    sys.path.insert(0, str(D))

import daily_live_job as J  # noqa: E402


class TestDoublePullbackJob(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        (self.root / "tools").mkdir(parents=True)
        (self.root / "tools" / "run_double_pullback.py").write_text("# stub\n", encoding="utf-8")
        self.log = Path(self._tmp.name) / "live_daily.log"
        self._saved_py = J._python_for_today_watch
        J._python_for_today_watch = lambda: sys.executable

    def tearDown(self):
        J._python_for_today_watch = self._saved_py
        self._tmp.cleanup()

    def _fake_run(self, stdout="", rc=0, stderr=""):
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)

    def _write_report(self, date: str, name: str | None = None) -> Path:
        p = self.root / (name or f"double_pullback_{date}.json")
        p.write_text(json.dumps({"asof_date": date, "status": "ok",
                                 "report_revision": "20261223-r2",
                                 "indicator_id": "double_pullback"},
                                ensure_ascii=False), encoding="utf-8")
        return p

    def test_success_enqueues_indicator_event_and_drains(self):
        rp = self._write_report("2026-12-22")
        out = {"ok": True, "status": "ok", "asof_date": "2026-12-22",
               "report_json": str(rp), "built_at": "2026-12-22"}
        with mock.patch.object(J.subprocess, "run", return_value=self._fake_run(json.dumps(out))), \
             mock.patch.object(J, "_feishu_enqueue", return_value={
                 "ok": True, "enqueued": True, "disabled": False,
                 "mode": "enqueue", "event_id": "report:double_pullback:2026-12-22",
                 "error": ""}) as enq, \
             mock.patch.object(J, "_feishu_drain") as dr:
            res = J._run_double_pullback_report(self.root, self.log, "2026-12-22", "PM")
        self.assertTrue(res["gen_ok"])
        self.assertTrue(res["enqueued"])
        self.assertEqual(res["event_id"], "report:double_pullback:2026-12-22")
        self.assertEqual(res["failure_event_id"], "")
        self.assertEqual(res["failure_event_id"], "")
        st = {"date": "2026-12-22", "done": True, "dp_attempts": 1}
        J._apply_dp_result(st, "2026-12-22", res)
        self.assertEqual(st["dp_event_id"], "report:double_pullback:2026-12-22")
        self.assertEqual(st["dp_failure_event_id"], "")
        enq.assert_called_once()
        args = enq.call_args[0][2]
        self.assertIn("--indicator", args)
        self.assertIn("double_pullback", args)
        self.assertIn("--report", args)
        self.assertIn(str(rp), args)
        dr.assert_called_once()
        self.assertIn("底部红柱双回踩 rc=0", self.log.read_text(encoding="utf-8"))

    def test_missing_or_empty_or_wrong_event_id_rejected(self):
        rp = self._write_report("2026-12-23")
        out = {"ok": True, "status": "ok", "asof_date": "2026-12-23",
               "report_json": str(rp), "built_at": "2026-12-23"}
        for label, reply in (
            ("missing", {"ok": True, "enqueued": True, "disabled": False,
                         "mode": "enqueue", "error": ""}),
            ("empty", {"ok": True, "enqueued": True, "disabled": False,
                       "mode": "enqueue", "event_id": "", "error": ""}),
            ("wrong", {"ok": True, "enqueued": True, "disabled": False,
                       "mode": "enqueue", "event_id": "report:double_pullback:2026-12-22",
                       "error": ""}),
        ):
            with self.subTest(label=label):
                with mock.patch.object(J.subprocess, "run",
                                       return_value=self._fake_run(json.dumps(out))), \
                     mock.patch.object(J, "_feishu_enqueue", return_value=reply), \
                     mock.patch.object(J, "_feishu_drain") as dr:
                    res = J._run_double_pullback_report(self.root, self.log, "2026-12-23", "PM")
                self.assertTrue(res["gen_ok"])
                self.assertFalse(res["enqueued"])
                self.assertFalse(res["feishu_ok"])
                self.assertTrue(res["feishu_error"])
                self.assertTrue(res["retryable"])
                self.assertEqual(res["event_id"], "")
                dr.assert_not_called()
                st = {"date": "2026-12-23", "done": True, "dp_attempts": 1,
                      "dp_last_attempt_at": "2026-12-23T19:07:00+08:00"}
                J._apply_dp_result(st, "2026-12-23", res)
                self.assertTrue(st["dp_done"])
                self.assertFalse(st["dp_enqueued"])
                self.assertTrue(st["dp_last_error"])
                self.assertEqual(J.next_dp_action(
                    st, datetime(2026, 12, 23, 19, 40, tzinfo=J.BJT)), "run")

    def test_generator_requires_complete_exact_dates_and_event_id(self):
        rp = self._write_report("2026-12-23")
        base = {"ok": True, "status": "ok", "asof_date": "2026-12-23",
                "report_json": str(rp), "built_at": "2026-12-23"}
        bad_report = self.root / "bad_date.json"
        bad_report.write_text(json.dumps({"asof_date": "2026-12-23-invalid",
                                          "status": "ok"}), encoding="utf-8")
        bad_rev = self.root / "bad_rev.json"
        bad_rev.write_text(json.dumps({"asof_date": "2026-12-23", "status": "ok",
                                       "indicator_id": "double_pullback"}),
                           encoding="utf-8")
        bad_ind = self.root / "bad_ind.json"
        bad_ind.write_text(json.dumps({"asof_date": "2026-12-23", "status": "ok",
                                       "report_revision": "20261223-r2",
                                       "indicator_id": "other"}),
                           encoding="utf-8")
        cases = [
            ("missing_built_at", {k: v for k, v in base.items() if k != "built_at"},
             rp),
            ("missing_asof", {k: v for k, v in base.items() if k != "asof_date"},
             rp),
            ("missing_both", {"ok": True, "report_json": str(rp)}, rp),
            ("missing_status", {k: v for k, v in base.items() if k != "status"}, rp),
            ("bad_date_suffix", dict(base, report_json=str(bad_report)), rp),
            ("missing_revision", dict(base, report_json=str(bad_rev)), rp),
            ("wrong_indicator", dict(base, report_json=str(bad_ind)), rp),
        ]
        for label, out, _rp in cases:
            with self.subTest(label=label):
                with mock.patch.object(J.subprocess, "run",
                                       return_value=self._fake_run(json.dumps(out))), \
                     mock.patch.object(J, "_feishu_enqueue", return_value={
                         "ok": True, "enqueued": True, "disabled": False,
                         "mode": "enqueue",
                         "event_id": "failure:double_pullback:2026-12-23",
                         "error": ""}) as enq, \
                     mock.patch.object(J, "_feishu_drain"):
                    res = J._run_double_pullback_report(self.root, self.log,
                                                        "2026-12-23", "PM")
                self.assertFalse(res["gen_ok"], label)
                self.assertFalse(res["enqueued"])
                args = enq.call_args[0][2]
                self.assertIn("--failure", args)
                self.assertNotIn("--report", args)
        # 回执编号前后含空格不算精确匹配
        with mock.patch.object(J.subprocess, "run",
                               return_value=self._fake_run(json.dumps(base))), \
             mock.patch.object(J, "_feishu_enqueue", return_value={
                 "ok": True, "enqueued": True, "disabled": False,
                 "mode": "enqueue",
                 "event_id": " report:double_pullback:2026-12-23 ",
                 "error": ""}) as enq, \
             mock.patch.object(J, "_feishu_drain") as dr:
            res = J._run_double_pullback_report(self.root, self.log, "2026-12-23", "PM")
        self.assertTrue(res["gen_ok"])
        self.assertFalse(res["enqueued"])
        self.assertFalse(res["feishu_ok"])
        self.assertTrue(res["feishu_error"])
        dr.assert_not_called()

    def test_generator_previous_date_report_rejected(self):
        old_rp = self._write_report("2026-12-22")
        out = {"ok": True, "status": "ok", "asof_date": "2026-12-22",
               "report_json": str(old_rp), "built_at": "2026-12-22"}
        with mock.patch.object(J.subprocess, "run", return_value=self._fake_run(json.dumps(out))), \
             mock.patch.object(J, "_feishu_enqueue", return_value={
                 "ok": True, "enqueued": True, "disabled": False, "mode": "enqueue",
                 "event_id": "failure:double_pullback:2026-12-23", "error": ""}) as enq, \
             mock.patch.object(J, "_feishu_drain"):
            res = J._run_double_pullback_report(self.root, self.log, "2026-12-23", "PM")
        self.assertFalse(res["gen_ok"])
        self.assertFalse(res["enqueued"])
        self.assertIn("不一致", res["error"])
        args = enq.call_args[0][2]
        self.assertIn("--failure", args)
        self.assertNotIn("--report", args)
        self.assertIn("failure:double_pullback:2026-12-23", res["failure_event_id"])

    def test_dp_feishu_switch_disables_only_dp_notifications(self):
        rp = self._write_report("2026-12-23")
        out = {"ok": True, "status": "ok", "asof_date": "2026-12-23",
               "report_json": str(rp), "built_at": "2026-12-23"}
        with mock.patch.dict(os.environ, {"BAZI_DP_FEISHU": "0"}), \
             mock.patch.object(J.subprocess, "run",
                               return_value=self._fake_run(json.dumps(out))), \
             mock.patch.object(J, "_feishu_enqueue") as enq:
            res = J._run_double_pullback_report(self.root, self.log, "2026-12-23", "PM")
        enq.assert_not_called()
        self.assertTrue(res["gen_ok"])
        self.assertTrue(res["feishu_disabled"])
        self.assertFalse(res["enqueued"])
        self.assertFalse(res["retryable"])
        st = {"date": "2026-12-23", "done": True, "dp_attempts": 1}
        J._apply_dp_result(st, "2026-12-23", res)
        self.assertTrue(st["dp_done"])
        self.assertTrue(st["dp_feishu_disabled"])
        self.assertFalse(st["dp_enqueued"])
        self.assertEqual(J.next_dp_action(
            st, datetime(2026, 12, 23, 19, 40, tzinfo=J.BJT)), "wait")

    def test_failure_enqueues_red_card_not_raise(self):
        with mock.patch.object(J.subprocess, "run", return_value=self._fake_run("", rc=2, stderr="数据不完整")), \
             mock.patch.object(J, "_feishu_enqueue") as enq, \
             mock.patch.object(J, "_feishu_drain") as dr:
            J._run_double_pullback_report(self.root, self.log, "2026-12-22", "PM")
        enq.assert_called_once()
        args = enq.call_args[0][2]
        self.assertIn("--failure", args)
        self.assertIn("double_pullback", args)
        self.assertIn("--error", args)
        self.assertIn("数据不完整", args)

    def test_timeout_not_raise(self):
        with mock.patch.object(J.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 900)), \
             mock.patch.object(J, "_feishu_enqueue") as enq, \
             mock.patch.object(J, "_feishu_drain"):
            J._run_double_pullback_report(self.root, self.log, "2026-12-22", "PM")
        enq.assert_called_once()
        self.assertIn("超时", str(enq.call_args[0][2]))

    def test_disabled_or_non_pm_or_missing_script(self):
        with mock.patch.dict(os.environ, {"BAZI_DOUBLE_PULLBACK": "0"}), \
             mock.patch.object(J, "_feishu_enqueue") as enq:
            J._run_double_pullback_report(self.root, self.log, "2026-12-22", "PM")
            self.assertEqual(enq.call_count, 0)
        self.assertIn("disabled", self.log.read_text(encoding="utf-8"))

        with mock.patch.object(J, "_feishu_enqueue") as enq:
            J._run_double_pullback_report(self.root, self.log, "2026-12-22", "AM")
            self.assertEqual(enq.call_count, 0)

        self.log.write_text("", encoding="utf-8")
        (self.root / "tools" / "run_double_pullback.py").unlink()
        with mock.patch.object(J, "_feishu_enqueue") as enq:
            J._run_double_pullback_report(self.root, self.log, "2026-12-22", "PM")
            self.assertEqual(enq.call_count, 0)
        self.assertIn("脚本缺失", self.log.read_text(encoding="utf-8"))




class TestDoublePullbackRetry(unittest.TestCase):
    BJT = timezone(timedelta(hours=8))

    def _now(self, hhmm: str):
        h, m = map(int, hhmm.split(":"))
        return datetime(2026, 12, 23, h, m, tzinfo=self.BJT)

    def _state(self, **kw):
        base = {"date": "2026-12-23", "done": True, "last_target": "2026-12-23",
                "dp_done": False, "dp_target": "2026-12-23", "dp_attempts": 1,
                "dp_last_attempt_at": "2026-12-23T19:07:13+08:00",
                "dp_last_error": ""}
        base.update(kw)
        return base

    def test_next_dp_action_schedule(self):
        st = self._state()
        self.assertEqual(J.next_dp_action(st, self._now("19:20")), "wait")
        self.assertEqual(J.next_dp_action(st, self._now("19:40")), "run")
        # 计算已完成但入队未完成：继续重试；入队完成/主动禁用才停止
        self.assertEqual(J.next_dp_action(self._state(dp_done=True), self._now("19:40")), "run")
        self.assertEqual(J.next_dp_action(self._state(dp_done=True, dp_enqueued=True),
                                          self._now("19:40")), "wait")
        self.assertEqual(J.next_dp_action(self._state(dp_done=True, dp_feishu_disabled=True),
                                          self._now("19:40")), "wait")
        self.assertEqual(J.next_dp_action(self._state(dp_done=False, dp_retryable=False),
                                          self._now("19:40")), "wait")
        self.assertEqual(J.next_dp_action(self._state(done=False), self._now("19:40")), "wait")
        self.assertEqual(J.next_dp_action(self._state(dp_attempts=4), self._now("21:30")), "wait")
        self.assertEqual(J.next_dp_action(self._state(dp_target=""), self._now("19:40")), "wait")
        # 主链 19:55 才完成，20:15 间隔不足 20 分钟 -> wait；20:16 后且过了 20:20 档 -> run
        st2 = self._state(dp_last_attempt_at="2026-12-23T19:55:00+08:00")
        self.assertEqual(J.next_dp_action(st2, self._now("20:10")), "wait")
        self.assertEqual(J.next_dp_action(st2, self._now("20:20")), "run")

    def test_retry_success_repackages_and_marks_done(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "data").mkdir(parents=True)
            state_path = root / "data" / "live_daily_state.json"
            st = self._state()
            with mock.patch.object(J, "_run_double_pullback_report",
                                   return_value={"ok": True, "gen_ok": True,
                                                 "status": "ok", "enqueued": True,
                                                 "event_id": "report:double_pullback:2026-12-23"}) as rep, \
                 mock.patch.object(J, "_run_package") as pkg:
                out = J._run_dp_retry(root, st, state_path)
            rep.assert_called_once()
            pkg.assert_called_once()
            self.assertTrue(out["dp_done"])
            self.assertEqual(out["dp_attempts"], 2)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["dp_done"])

    def test_retry_failure_keeps_pending_and_no_package(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "data").mkdir(parents=True)
            state_path = root / "data" / "live_daily_state.json"
            st = self._state()
            with mock.patch.object(J, "_run_double_pullback_report",
                                   return_value={"ok": False, "status": "incomplete",
                                                 "retryable": True,
                                                 "error": "数据不完整"}), \
                 mock.patch.object(J, "_run_package") as pkg:
                out = J._run_dp_retry(root, st, state_path)
            pkg.assert_not_called()
            self.assertFalse(out["dp_done"])
            self.assertEqual(out["dp_attempts"], 2)
            self.assertIn("数据不完整", out["dp_last_error"])

    def test_retry_enqueue_only_after_compute_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "data").mkdir(parents=True)
            rp = root / "double_pullback_2026-12-23.json"
            rp.write_text(json.dumps({"asof_date": "2026-12-23", "status": "ok", "report_revision": "20261223-r2", "indicator_id": "double_pullback"}), encoding="utf-8")
            state_path = root / "data" / "live_daily_state.json"
            st = self._state(dp_done=True, dp_enqueued=False, dp_report_json=str(rp))
            with mock.patch.object(J, "_run_double_pullback_report") as rep, \
                 mock.patch.object(J, "_run_package") as pkg, \
                 mock.patch.object(J, "_feishu_enqueue", return_value={
                     "ok": True, "enqueued": True, "disabled": False,
                     "event_id": "report:double_pullback:2026-12-23", "error": ""}) as enq, \
                 mock.patch.object(J, "_feishu_drain"):
                out = J._run_dp_retry(root, st, state_path)
            rep.assert_not_called()
            pkg.assert_not_called()
            enq.assert_called_once()
            args = enq.call_args[0][2]
            self.assertIn("--report", args)
            self.assertIn(str(rp), args)
            self.assertTrue(out["dp_done"])
            self.assertTrue(out["dp_enqueued"])
            self.assertEqual(out["dp_last_error"], "")
            self.assertEqual(out["dp_event_id"], "report:double_pullback:2026-12-23")
            self.assertEqual(J.next_dp_action(out, self._now("20:20")), "wait")

    def test_retry_enqueue_only_failure_keeps_pending(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "data").mkdir(parents=True)
            rp = root / "double_pullback_2026-12-23.json"
            rp.write_text(json.dumps({"asof_date": "2026-12-23", "status": "ok", "report_revision": "20261223-r2", "indicator_id": "double_pullback"}), encoding="utf-8")
            state_path = root / "data" / "live_daily_state.json"
            st = self._state(dp_done=True, dp_enqueued=False, dp_report_json=str(rp))
            with mock.patch.object(J, "_now", return_value=self._now("19:40")), \
                 mock.patch.object(J, "_feishu_enqueue", return_value={
                    "ok": False, "enqueued": False, "disabled": False,
                    "event_id": "", "error": "入队失败 rc=1"}):
                out = J._run_dp_retry(root, st, state_path)
            self.assertTrue(out["dp_done"])
            self.assertFalse(out["dp_enqueued"])
            self.assertIn("入队失败", out["dp_last_error"])
            self.assertEqual(J.next_dp_action(out, self._now("20:20")), "run")

    def test_compute_success_enqueue_failure_then_enqueue_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "tools").mkdir(parents=True)
            (root / "tools" / "run_double_pullback.py").write_text("# stub\n", encoding="utf-8")
            (root / "data").mkdir(parents=True)
            rp = root / "double_pullback_2026-12-23.json"
            rp.write_text(json.dumps({"asof_date": "2026-12-23", "status": "ok", "report_revision": "20261223-r2", "indicator_id": "double_pullback"}), encoding="utf-8")
            state_path = root / "data" / "live_daily_state.json"
            st = self._state(dp_done=False, dp_attempts=0)
            out_json = json.dumps({"ok": True, "status": "ok",
                                   "asof_date": "2026-12-23", "built_at": "2026-12-23",
                                   "report_json": str(rp)})
            fake = SimpleNamespace(returncode=0, stdout=out_json, stderr="")
            with mock.patch.object(J, "_now", return_value=self._now("19:40")), \
                 mock.patch.object(J, "_python_for_today_watch", return_value=sys.executable), \
                 mock.patch.object(J.subprocess, "run", return_value=fake), \
                 mock.patch.object(J, "_feishu_enqueue", return_value={
                     "ok": False, "enqueued": False, "disabled": False,
                     "event_id": "", "error": "入队失败 rc=1"}) as enq, \
                 mock.patch.object(J, "_run_package") as pkg:
                out = J._run_dp_retry(root, st, state_path)
            self.assertTrue(out["dp_done"])
            self.assertFalse(out["dp_enqueued"])
            self.assertTrue(out["dp_last_error"])
            pkg.assert_called_once()
            self.assertEqual(J.next_dp_action(out, self._now("20:20")), "run")
            # 重启后（读盘状态）再重试：只补入队，不重算（subprocess 不再调用）
            with mock.patch.object(J, "_python_for_today_watch", return_value=sys.executable), \
                 mock.patch.object(J.subprocess, "run") as run2, \
                 mock.patch.object(J, "_feishu_enqueue", return_value={
                     "ok": True, "enqueued": True, "disabled": False,
                     "event_id": "report:double_pullback:2026-12-23", "error": ""}), \
                 mock.patch.object(J, "_feishu_drain"), \
                 mock.patch.object(J, "_run_package") as pkg2:
                out2 = J._run_dp_retry(root, json.loads(state_path.read_text(encoding="utf-8")),
                                       state_path)
            run2.assert_not_called()
            pkg2.assert_not_called()
            self.assertTrue(out2["dp_enqueued"])
            self.assertEqual(out2["dp_event_id"], "report:double_pullback:2026-12-23")
            self.assertEqual(J.next_dp_action(out2, self._now("20:20")), "wait")

    def test_retry_recomputes_when_stored_report_date_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "data").mkdir(parents=True)
            rp = root / "double_pullback_2026-12-22.json"
            rp.write_text(json.dumps({"asof_date": "2026-12-22", "status": "ok"}),
                          encoding="utf-8")
            state_path = root / "data" / "live_daily_state.json"
            st = self._state(dp_done=True, dp_enqueued=False, dp_report_json=str(rp))
            with mock.patch.object(J, "_run_double_pullback_report",
                                   return_value={"ok": True, "gen_ok": True, "enqueued": False,
                                                 "retryable": True, "status": "ok"}) as rep, \
                 mock.patch.object(J, "_run_package") as pkg:
                out = J._run_dp_retry(root, st, state_path)
            rep.assert_called_once()
            pkg.assert_called_once()
            self.assertFalse(out["dp_enqueued"])

    def test_intraday_switches_and_scheduler_trigger(self):
        with mock.patch.dict(os.environ, {"BAZI_DP_INTRADAY_FEISHU": "0"}):
            self.assertFalse(J._dp_intraday_feishu_enabled())
        with mock.patch.dict(os.environ, {"BAZI_DP_INTRADAY_FEISHU": "1"}):
            self.assertTrue(J._dp_intraday_feishu_enabled())
        now = datetime(2026, 12, 23, 9, 30, tzinfo=J.BJT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir(parents=True)
            log = Path(td) / "live.log"
            base = root.parent / "survivor_report_v1/indicators/double_pullback/intraday"
            (base / "reports").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"BAZI_DP_INTRADAY": "0"}), \
                 mock.patch.object(J, "_run_dp_intraday_cli") as cli:
                J._maybe_run_dp_intraday(root, log, now)
            cli.assert_not_called()
            def fake_pre(args, *a, **k):
                (base / "reports/premarket_2026-12-23.json").write_text("{}", encoding="utf-8")
                return {"ok": True, "report_json": str(base / "reports/premarket_2026-12-23.json")}
            with mock.patch.dict(os.environ, {"BAZI_DP_INTRADAY": "1",
                                              "BAZI_DP_INTRADAY_FEISHU": "0"}), \
                 mock.patch.object(J, "_run_dp_intraday_cli", side_effect=fake_pre) as cli:
                J._maybe_run_dp_intraday(root, log, now)
            cli.assert_called_once()
            self.assertIn("--premarket", cli.call_args.args[2])
            # 10:00 快照：按 live_30m_meta asof_time 推进
            (base / "reports/premarket_2026-12-23.json").write_text("{}", encoding="utf-8")
            meta_dir = root.parent / "slot88_full_market_v1/data"
            meta_dir.mkdir(parents=True)
            (meta_dir / "live_30m_meta.json").write_text(json.dumps(
                {"asof": "2026-12-23", "asof_time": "10:00"}), encoding="utf-8")
            def fake_snap(args, *a, **k):
                (base / "reports/snapshot_2026-12-23_1000.json").write_text("{}", encoding="utf-8")
                return {"ok": True, "report_json": str(base / "reports/snapshot_2026-12-23_1000.json")}
            with mock.patch.dict(os.environ, {"BAZI_DP_INTRADAY": "1",
                                              "BAZI_DP_INTRADAY_FEISHU": "0"}), \
                 mock.patch.object(J, "_run_dp_intraday_cli", side_effect=fake_snap) as cli:
                J._maybe_run_dp_intraday(root, log, datetime(2026, 12, 23, 10, 1,
                                                              tzinfo=J.BJT))
            cli.assert_called_once()
            self.assertIn("--snapshot", cli.call_args.args[2])
            self.assertIn("10:00", cli.call_args.args[2])

    def test_refresh_dp_sent_updates_from_push_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "data").mkdir(parents=True)
            state_path = root / "data" / "live_daily_state.json"
            surv = root.parent / "survivor_report_v1"
            (surv / "data").mkdir(parents=True)
            (surv / "data" / "feishu_push_state.json").write_text(json.dumps({
                "events": {"report:double_pullback:2026-12-23": {
                    "status": "sent", "sent_at": "x"}}}), encoding="utf-8")
            st = self._state(dp_done=True, dp_enqueued=True,
                             dp_event_id="report:double_pullback:2026-12-23",
                             dp_sent=False)
            with mock.patch.object(J, "_survivor_dir", return_value=surv):
                out = J._refresh_dp_sent(root, st, state_path)
            self.assertTrue(out["dp_sent"])
            self.assertEqual(out["dp_send_status"], "sent")

    def test_feishu_active_disable_is_separate_state_and_no_retry(self):
        st = self._state()
        J._apply_dp_result(st, "2026-12-23", {
            "gen_ok": True, "enqueued": False, "feishu_disabled": True,
            "status": "ok", "retryable": False, "error": "", "feishu_error": ""})
        self.assertTrue(st["dp_done"])
        self.assertFalse(st["dp_enqueued"])
        self.assertTrue(st["dp_feishu_disabled"])
        self.assertEqual(st["dp_last_error"], "")
        self.assertEqual(J.next_dp_action(st, self._now("19:40")), "wait")
        with mock.patch.dict(os.environ, {"BAZI_SURVIVOR_FEISHU": "0"}):
            r = J._feishu_enqueue(Path("/tmp"), Path("/tmp/x.log"),
                                  ["--failure", "--trigger", "PM"])
        self.assertTrue(r["ok"] and r["disabled"] and not r["enqueued"])


if __name__ == "__main__":
    unittest.main()
