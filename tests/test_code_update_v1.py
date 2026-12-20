#!/usr/bin/env python3
"""客户机「代码更新」按钮后端自测（标准库 unittest）。

红线：每个用例都把仓库根/查询包根指到 tempfile 目录，git 是假桩（或纯本地真仓）；
不联网、不碰生产仓库、不碰生产《客户机更新说明.md》。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

import code_update as CU  # noqa: E402

DOC = "客户机更新说明.md"


class FakeGit:
    """假 git：按子命令回剧本输出，记录全部 argv 供契约断言。

    行为尽量贴真 git：merge 成功后本地 HEAD 前移到 remote，后续 rev-parse HEAD 就是新值。
    """

    def __init__(self, head="aaa1111", remote="bbb2222", behind="0",
                 subject="旧提交说明", dirty="", fetch_fail=False,
                 merge_fail=None, rev_parse_fail=False, sleep=0.0):
        self.head, self.remote = head, remote
        self.behind_raw, self.subject = behind, subject
        self.dirty, self.fetch_fail = dirty, fetch_fail
        self.merge_fail, self.rev_parse_fail, self.sleep = merge_fail, rev_parse_fail, sleep
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]):
        self.calls.append(list(args))
        if self.sleep:
            time.sleep(self.sleep)
        if args[0] == "fetch":
            return (1, "", "fatal: 无法访问 'origin'") if self.fetch_fail else (0, "", "")
        if args[0] == "rev-parse":
            if self.rev_parse_fail and "origin/main" in args:
                return (1, "", "fatal: ambiguous argument 'origin/main'")
            return (0, self.remote if "origin/main" in args else self.head, "")
        if args[0] == "rev-list":
            # 贴真 git：merge 成功后本地已追平远端，behind 归 0。
            return (0, ("0" if self.head == self.remote else self.behind_raw), "")
        if args[0] == "log":
            return (0, self.subject, "")
        if args[0] == "status":
            return (0, self.dirty, "")
        if args[0] == "merge":
            if self.merge_fail:
                return (1, "", self.merge_fail)
            self.head = self.remote  # --ff-only 成功：HEAD 前移
            return (0, "Fast-forward", "")
        return (0, "", "")

    def count(self, verb: str) -> int:
        return sum(1 for c in self.calls if c[0] == verb)


class CodeUpdateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        # 布局仿客户机：repo/ 是 git 仓库（含 .git 与说明文件），pkgroot/ 是查询包根。
        self.repo = tmp / "repo"
        self.pkgroot = tmp / "pkgroot"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / DOC).write_text("旧说明 v1", encoding="utf-8")
        self.pkgroot.mkdir(parents=True)
        self.fake = FakeGit()
        CU.set_root(self.repo, git_runner=self.fake, query_root=self.pkgroot,
                    running_head=self.fake.head)
        self._wait_idle()

    def tearDown(self):
        self._wait_idle()
        self._tmp.cleanup()

    def _wait_idle(self, timeout: float = 10.0):
        """只等「没有一轮在跑」（setUp/tearDown 用）：与 last_result 是否有值无关。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not CU.status()["updating"]:
                return CU.status()
            time.sleep(0.05)
        self.fail("假 git 在超时内没有结束")

    def _wait_result(self, timeout: float = 10.0):
        """等一轮跑到终态（_run 用）：last_result 离开 None/running。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = CU.status()
            if st["last_result"] not in (None, "running"):
                return st
            time.sleep(0.05)
        self.fail("假 git 在超时内没有结束")

    def _run(self):
        code, payload = CU.start_update()
        self.assertEqual(code, "STARTED", payload)
        return self._wait_result()

    def test_not_git_degrades(self):
        """不是 git 安装（老客户包/沙箱副本）：如实降级，绝不假装能更新。"""
        shutil.rmtree(self.repo / ".git")
        st = CU.status()
        self.assertFalse(st["available"])
        self.assertIn("git", st["reason"] or "")
        code, payload = CU.start_update()
        self.assertEqual(code, "NOT_GIT")
        self.assertIn("客户机更新说明", payload["message"])

    def test_publisher_refuses(self):
        (self.pkgroot / "exports" / "update_pkgs").mkdir(parents=True)
        (self.pkgroot / "exports" / "update_pkgs" / "latest.json").write_text(
            "{}", encoding="utf-8")
        st = CU.status()
        self.assertEqual(st["role"], "publisher")
        code, payload = CU.start_update()
        self.assertEqual(code, "PUBLISHER")
        self.assertIn("发布端", payload["message"])

    def test_dirty_refused_and_never_auto_discard(self):
        self.fake.dirty = " M app/api.py\n?? new.txt"
        code, payload = CU.start_update()
        self.assertEqual(code, "DIRTY_WORKTREE")
        self.assertIn("本地改动", payload["message"])
        self.assertIn("联系开发方", payload["message"])
        # 一次 merge 都没跑过：脏树绝不碰 refs。
        self.assertEqual(self.fake.count("merge"), 0)

    def test_data_update_running_guard(self):
        orig = CU._data_update_running
        CU._data_update_running = lambda: True
        try:
            code, payload = CU.start_update()
            self.assertEqual(code, "DATA_UPDATE_RUNNING")
            self.assertIn("数据日更", payload["message"])
        finally:
            CU._data_update_running = orig

    def test_updated(self):
        self.fake.behind_raw = "2"
        self.fake.subject = "feat(ui): 新增某功能"
        st = self._run()
        self.assertEqual(st["last_result"], "updated")
        self.assertIn("bbb2222", st["last_message"])
        self.assertIn("2", st["last_message"])
        # 说明文件已同步到查询包根（仿手工流程 2.2 的 Copy-Item）。
        self.assertEqual((self.pkgroot / DOC).read_text(encoding="utf-8"), "旧说明 v1")
        # 更新后重新盘点：behind 归零、待重启生效。
        st2 = CU.status(force=True)
        self.assertEqual(st2["behind"], 0)
        self.assertTrue(st2["restarting_needed"])

    def test_doc_sync_failure_ignored(self):
        """说明文件同步失败不能影响更新结果本身。"""
        self.fake.behind_raw = "1"
        (self.pkgroot / DOC).mkdir()  # 同名目录挡路：copyfile 必失败
        st = self._run()
        self.assertEqual(st["last_result"], "updated")

    def test_current(self):
        st = self._run()
        self.assertEqual(st["last_result"], "current")
        self.assertIn("已是最新", st["last_message"])
        self.assertEqual(self.fake.count("merge"), 0)

    def test_merge_failure_keeps_old_code(self):
        self.fake.behind_raw = "3"
        self.fake.merge_fail = "fatal: Not possible to fast-forward, aborting."
        st = self._run()
        self.assertEqual(st["last_result"], "failed")
        self.assertIn("fast-forward", st["last_message"])
        # HEAD 没动（假 git 的 head 只在 merge 成功时前移），旧代码原样保留。
        self.assertEqual(self.fake.head, "aaa1111")

    def test_command_contract(self):
        """必须且只能对 origin/main 做 fetch 与 --ff-only 合并（不接受任意参数）。"""
        self.fake.behind_raw = "1"
        self._run()
        verbs = [c[0] for c in self.fake.calls]
        self.assertIn("fetch", verbs)
        self.assertIn("merge", verbs)
        self.assertEqual(self.fake.calls[verbs.index("fetch")],
                         ["fetch", "origin", "main"])
        self.assertEqual(self.fake.calls[verbs.index("merge")],
                         ["merge", "--ff-only", "origin/main"])
        forbidden = {"reset", "clean", "checkout", "push", "remote"}
        self.assertFalse(forbidden & set(verbs))

    def test_second_click_while_running(self):
        self.fake.behind_raw = "1"
        self.fake.sleep = 0.6
        code, _ = CU.start_update()
        self.assertEqual(code, "STARTED")
        code2, payload = CU.start_update()
        self.assertEqual(code2, "ALREADY_RUNNING", payload)
        self._wait_idle()

    def test_status_cache_ttl_and_force(self):
        CU.status()                       # 首查：fetch 一次
        n1 = self.fake.count("fetch")
        CU.status()                       # 缓存内：不再 fetch
        n2 = self.fake.count("fetch")
        CU.status(force=True)             # force：强制重查
        n3 = self.fake.count("fetch")
        self.assertEqual(n2, n1)
        self.assertEqual(n3, n1 + 1)

    def test_fetch_failure_reported_not_crash(self):
        self.fake.fetch_fail = True
        st = CU.status(force=True)
        self.assertFalse(st["fetch_ok"])
        self.assertIsNone(st["behind"])
        self.assertTrue(st["local_head"])  # 本地盘点不依赖网络，照常尽力
        code, _ = CU.start_update()
        self.assertEqual(code, "STARTED")
        st = self._wait_idle()
        self.assertEqual(st["last_result"], "failed")
        self.assertIn("无法访问", st["last_message"])

    def test_fetch_failure_exposes_detect_error(self):
        self.fake.fetch_fail = True
        st = CU.status(force=True)
        self.assertFalse(st["fetch_ok"])
        self.assertIsNone(st["behind"])
        self.assertIn("无法访问", st["detect_error"] or "")

    def test_rev_parse_failure_marks_fetch_not_ok(self):
        self.fake.rev_parse_fail = True
        st = CU.status(force=True)
        self.assertFalse(st["fetch_ok"])
        self.assertIsNone(st["behind"])
        self.assertIn("origin/main", st["detect_error"] or "")

    def test_dirty_check_uses_uno(self):
        CU.status(force=True)
        self.fake.behind_raw = "1"
        self._run()
        status_calls = [c for c in self.fake.calls if c[0] == "status"]
        self.assertTrue(status_calls)
        for c in status_calls:
            self.assertEqual(c, ["status", "--porcelain", "-uno"])

    def test_worker_populates_cache_no_extra_fetch_on_poll(self):
        self.fake.behind_raw = "2"
        st = self._run()
        self.assertEqual(st["last_result"], "updated")
        n_before = self.fake.count("fetch")
        st_poll = CU.status()
        self.assertEqual(self.fake.count("fetch"), n_before)
        self.assertTrue(st_poll["fetch_ok"])
        self.assertEqual(st_poll["behind"], 0)
        self.assertTrue(st_poll["restarting_needed"])

        # 失败路径同样写回缓存：紧接着轮询不重复发起阻塞式 fetch
        self.fake.fetch_fail = True
        code, _ = CU.start_update()
        self.assertEqual(code, "STARTED")
        st_fail = self._wait_result()
        self.assertEqual(st_fail["last_result"], "failed")
        n_fail_before = self.fake.count("fetch")
        st_fail_poll = CU.status()
        self.assertEqual(self.fake.count("fetch"), n_fail_before)
        self.assertFalse(st_fail_poll["fetch_ok"])
        self.assertIn("无法访问", st_fail_poll["detect_error"] or "")

    def test_restarting_needed_uses_frozen_head(self):
        self.fake.behind_raw = "1"
        self._run()
        # setUp 冻结的 RUNNING_HEAD 是旧 HEAD：更新后必判「待重启」。
        self.assertTrue(CU.status(force=True)["restarting_needed"])
        # 模拟人重启了服务：RUNNING_HEAD 换成新 HEAD，徽章归位。
        CU.set_root(self.repo, git_runner=self.fake, query_root=self.pkgroot,
                    running_head="bbb2222")
        self.assertFalse(CU.status(force=True)["restarting_needed"])

    def test_sandbox_layout_repo_not_found(self):
        """沙箱副本（app 被拷到无 .git 的地方）：REPO_DIR 上层没有 .git 时降级。"""
        CU.set_root(self.pkgroot / "app", git_runner=self.fake, query_root=self.pkgroot)
        st = CU.status()
        self.assertFalse(st["available"])
        self.assertIn("客户机更新说明", st["reason"])

    def test_progress_stages_updated_and_current(self):
        """代码更新应返回结构化 progress 阶段与百分比（updated 全成 done；current 时 merge 跳过）。"""
        self.fake.behind_raw = "2"
        st = self._run()
        self.assertEqual(st["last_result"], "updated")
        prog = st.get("progress")
        self.assertIsInstance(prog, dict)
        self.assertEqual(prog["percent"], 100)
        self.assertEqual(prog["stage"], "done")
        self.assertIsInstance(prog["elapsed_s"], float)
        by_key = {s["key"]: s["status"] for s in prog["stages"]}
        self.assertEqual(by_key, {
            "fetch": "done",
            "check": "done",
            "merge": "done",
            "finalize": "done",
        })

        # 无新提交时：merge 标 skipped，整体仍推进到 100%
        self.fake.behind_raw = "0"
        st2 = self._run()
        self.assertEqual(st2["last_result"], "current")
        prog2 = st2.get("progress")
        self.assertEqual(prog2["percent"], 100)
        by_key2 = {s["key"]: s["status"] for s in prog2["stages"]}
        self.assertEqual(by_key2, {
            "fetch": "done",
            "check": "done",
            "merge": "skipped",
            "finalize": "done",
        })

    def test_progress_stage_marks_failed_on_error(self):
        """fetch 或 merge 失败时，对应阶段必须标 failed 且进度停在 100% 之前。"""
        self.fake.fetch_fail = True
        st = self._run()
        self.assertEqual(st["last_result"], "failed")
        prog = st.get("progress")
        self.assertIsNotNone(prog)
        self.assertLess(prog["percent"], 100)
        by_key = {s["key"]: s["status"] for s in prog["stages"]}
        self.assertEqual(by_key["fetch"], "failed")

        # fetch 成功但 merge 失败：merge 阶段标 failed
        self.fake.fetch_fail = False
        self.fake.behind_raw = "1"
        self.fake.merge_fail = "fatal: Not possible to fast-forward, aborting."
        st2 = self._run()
        self.assertEqual(st2["last_result"], "failed")
        prog2 = st2.get("progress")
        self.assertLess(prog2["percent"], 100)
        by_key2 = {s["key"]: s["status"] for s in prog2["stages"]}
        self.assertEqual(by_key2["fetch"], "done")
        self.assertEqual(by_key2["check"], "done")
        self.assertEqual(by_key2["merge"], "failed")

    def test_timeout_releases_fetch_lock_and_raises_git_error(self):
        """真实子进程超时必须清理进程树、快速返回 GitError，且不阻塞后续 _FETCH_LOCK。"""
        CU.set_root(self.repo, git_runner=None, query_root=self.pkgroot,
                    running_head=self.fake.head)
        orig_popen = CU.subprocess.Popen

        def slow_popen(*_a, **_kw):
            return orig_popen(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )

        CU.subprocess.Popen = slow_popen
        try:
            t0 = time.monotonic()
            with self.assertRaises(CU.GitError) as ctx:
                CU._run_git(["fetch", "origin", "main"], timeout=0.25)
            elapsed = time.monotonic() - t0
            self.assertIn("超过", str(ctx.exception))
            self.assertLess(elapsed, 3.0)
            # 确认 _FETCH_LOCK 未被锁死，后续可以正常获取与释放
            acquired = CU._FETCH_LOCK.acquire(timeout=0.5)
            self.assertTrue(acquired)
            if acquired:
                CU._FETCH_LOCK.release()
        finally:
            CU.subprocess.Popen = orig_popen
            CU.set_root(self.repo, git_runner=self.fake, query_root=self.pkgroot,
                        running_head=self.fake.head)


class RealGitRoundtripTest(unittest.TestCase):
    """真本地 git 往返：bare origin + clone + push 新提交，全程不联网。"""

    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("本机没有 git")
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.origin, self.dev = tmp / "origin.git", tmp / "dev"
        self.client = tmp / "bazi_month_relation_tengod_dev_v1"
        self.pkgroot = tmp / "pkgroot"
        self.pkgroot.mkdir()
        cfg = ["-c", "user.name=测试", "-c", "user.email=t@e.x"]
        run = lambda repo, *a: subprocess.run(  # noqa: E731
            ["git", "-C", str(repo)] + cfg + list(a),
            check=True, capture_output=True, text=True)
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)],
                       check=True, capture_output=True)
        subprocess.run(["git", "clone", str(self.origin), str(self.dev)],
                       check=True, capture_output=True)
        (self.dev / DOC).write_text("说明 v1", encoding="utf-8")
        run(self.dev, "add", ".")
        run(self.dev, "commit", "-m", "v1 基线")
        run(self.dev, "push", "origin", "main")
        subprocess.run(["git", "clone", str(self.origin), str(self.client)],
                       check=True, capture_output=True)
        self.head_v1 = subprocess.run(
            ["git", "-C", str(self.client), "rev-parse", "--short", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()
        CU.set_root(self.client, git_runner=None, query_root=self.pkgroot,
                    running_head=self.head_v1)

    def tearDown(self):
        self._tmp.cleanup()

    def _wait_idle(self, timeout: float = 20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = CU.status()
            if not st["updating"] and st["last_result"] not in (None, "running"):
                return st
            time.sleep(0.05)
        self.fail("本地 git 更新在超时内没有结束")

    def test_pull_applies_new_commit(self):
        st = CU.status(force=True)
        self.assertTrue(st["available"])
        self.assertEqual(st["behind"], 0)
        self.assertEqual(st["local_head"], self.head_v1)
        # 开发方出新版本：dev 上提交并 push。
        (self.dev / DOC).write_text("说明 v2", encoding="utf-8")
        (self.dev / "new_feature.py").write_text("print('v2')\n", encoding="utf-8")
        cfg = ["-c", "user.name=测试", "-c", "user.email=t@e.x"]
        run = lambda repo, *a: subprocess.run(  # noqa: E731
            ["git", "-C", str(repo)] + cfg + list(a),
            check=True, capture_output=True, text=True)
        run(self.dev, "add", ".")
        run(self.dev, "commit", "-m", "v2 新功能")
        run(self.dev, "push", "origin", "main")
        head_v2 = subprocess.run(
            ["git", "-C", str(self.dev), "rev-parse", "--short", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()

        st = CU.status(force=True)
        self.assertEqual(st["behind"], 1)
        self.assertIn("v2 新功能", st["remote_subject"] or "")

        code, payload = CU.start_update()
        self.assertEqual(code, "STARTED", payload)
        st = self._wait_idle()
        self.assertEqual(st["last_result"], "updated")
        self.assertIn(head_v2, st["last_message"])
        # 磁盘上真的变了：新文件出现、说明文件更新并同步到查询包根。
        self.assertEqual((self.client / "new_feature.py").read_text(encoding="utf-8"),
                         "print('v2')\n")
        self.assertEqual((self.pkgroot / DOC).read_text(encoding="utf-8"), "说明 v2")
        st = CU.status(force=True)
        self.assertEqual(st["behind"], 0)
        self.assertTrue(st["restarting_needed"])

    def test_untracked_runtime_files_do_not_block_update(self):
        """未跟踪的日更数据文件（如老版本未 ignore 的 data/paper_public/）不得把代码更新锁成 dirty。"""
        runtime_file = self.client / "data" / "paper_public" / "latest.json"
        runtime_file.parent.mkdir(parents=True)
        runtime_file.write_text('{"nav": 1.0}', encoding="utf-8")

        (self.dev / DOC).write_text("说明 v2", encoding="utf-8")
        cfg = ["-c", "user.name=测试", "-c", "user.email=t@e.x"]
        run = lambda repo, *a: subprocess.run(  # noqa: E731
            ["git", "-C", str(repo)] + cfg + list(a),
            check=True, capture_output=True, text=True)
        run(self.dev, "add", ".")
        run(self.dev, "commit", "-m", "v2 更新")
        run(self.dev, "push", "origin", "main")

        st = CU.status(force=True)
        self.assertFalse(st["dirty"])
        self.assertEqual(st["behind"], 1)

        code, payload = CU.start_update()
        self.assertEqual(code, "STARTED", payload)
        st = self._wait_idle()
        self.assertEqual(st["last_result"], "updated")
        self.assertEqual(runtime_file.read_text(encoding="utf-8"), '{"nav": 1.0}')

    def test_modified_tracked_file_still_blocks_update(self):
        """已跟踪文件有本地改动时仍必须拒绝更新并保留改动。"""
        (self.client / DOC).write_text("本地手动修改", encoding="utf-8")
        st = CU.status(force=True)
        self.assertTrue(st["dirty"])
        code, payload = CU.start_update()
        self.assertEqual(code, "DIRTY_WORKTREE", payload)
        self.assertEqual((self.client / DOC).read_text(encoding="utf-8"), "本地手动修改")


class CodeUpdateFrontendContractTest(unittest.TestCase):
    """前端版本号点击与错误展示契约检查（防吞错、防并发返回 undefined、防空框残留）。"""

    def test_app_js_and_index_contract(self):
        static_dir = Path(__file__).resolve().parents[1] / "app" / "static"
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        style_css = (static_dir / "style.css").read_text(encoding="utf-8")

        self.assertIn("fetch_ok === false", app_js)
        self.assertIn("detect_error", app_js)
        self.assertIn("CODEUP.fetchPromise", app_js)
        self.assertNotIn("if (CODEUP.fetching) return Promise.resolve();", app_js)
        self.assertIn("e.payload.message || e.payload.error", app_js)
        self.assertIn("setPanelProgress", app_js)
        self.assertIn("renderCodeStages", app_js)
        self.assertIn("AbortController", app_js)
        fn_start = app_js.index("function showCodePanel(")
        fn_end = app_js.index("function stopCodePolling(", fn_start)
        self.assertIn("classList.add('hidden')", app_js[fn_start:fn_end])
        init_ui_start = app_js.index("function initDbStatusUi(")
        init_ui_end = app_js.index("function debounce(", init_ui_start)
        self.assertIn("syncVersionBadge();", app_js[init_ui_start:init_ui_end])
        # init() 内应在 switchDataset 前就先绑好版本号点击事件
        main_init_start = app_js.index("async function init(")
        main_init_end = app_js.index("function initAuthUi(", main_init_start)
        main_init_body = app_js[main_init_start:main_init_end]
        self.assertLess(main_init_body.index("syncVersionBadge()"),
                        main_init_body.index("await switchDataset("))
        self.assertIn("BOOT_CHECK_UPDATE", app_js)
        self.assertIn('id="upd-progress"', index_html)
        self.assertIn('id="upd-pbar-fill"', index_html)
        self.assertIn("/static/style.css?v=1.5.1", index_html)
        self.assertIn("/static/app.js?v=1.9.14", index_html)
        self.assertIn(".upd-progress", style_css)
        self.assertIn(".upd-pbar-fill", style_css)
        self.assertIn("upd-indeterminate", style_css)
        self.assertRegex(style_css, r"\.upd-panel\s*\{[^}]*z-index:\s*130\s*;")
        nav_js = (static_dir / "nav_shell.js").read_text(encoding="utf-8")
        self.assertIn("check_update=1", nav_js)
        self.assertIn("/api/code_update/status", nav_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
