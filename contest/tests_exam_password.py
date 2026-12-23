"""考试密码自动重置（contest.exam_password）测试。"""

from datetime import timedelta

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.utils.timezone import now

from account.exam_lock import ACTIVE_EXAM_CACHE_KEY
from account.models import User
from utils.api.tests import APITestCase
from utils.constants import ContestRuleType

from .exam_password import (active_batch, apply_reset, build_password,
                            get_status, restore, restore_if_window_closed, tick)
from .models import (Contest, ContestExamPasswordPolicy, ExamPasswordBatch,
                     ExamPasswordBackup)


class ExamPasswordBaseTest(APITestCase):
    def setUp(self):
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        self.admin = self.create_admin("exam_pw_admin", "admin_pw_123", login=False)
        self.s1 = self.create_user("22920262203387", "old_pass_s1", login=False)
        self.s2 = self.create_user("22920262203388", "old_pass_s2", login=False)
        self.contest = Contest.objects.create(
            title="考试密码测试", description="", created_by=self.admin,
            start_time=now() - timedelta(minutes=35),
            end_time=now() + timedelta(minutes=25),
            rule_type=ContestRuleType.OI, password="", allowed_ip_ranges=[],
            visible=True, real_time_rank=False, is_exam=True,
            exam_users=[self.s1.username, self.s2.username],
        )
        self.policy = ContestExamPasswordPolicy.objects.create(
            contest=self.contest, enabled=True, delay_minutes=30,
            rule="sid4", template="", suffix="xmuExam")

    def tearDown(self):
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

    def _pw(self, user):
        return User.objects.get(pk=user.pk).password

    def _login_admin(self, username="exam_pw_admin", password="admin_pw_123"):
        self.client.logout()
        self.assertTrue(self.client.login(username=username, password=password))


class BuildPasswordTest(APITestCase):
    def test_rules(self):
        self.assertEqual(build_password("22920262203387", "sid4", "xmuExam"), "3387xmuExam")
        self.assertEqual(build_password("22920262203387", "sid6", "xmuExam"), "203387xmuExam")
        self.assertEqual(build_password("22920262203387", "sid", "xmuExam"),
                         "22920262203387xmuExam")
        self.assertEqual(build_password("22920262203387", "custom", "X", "{sid4}-{sid6}"),
                         "3387-203387X")
        # 用户名短于取位长度时取全部
        self.assertEqual(build_password("123", "sid4", "xmuExam"), "123xmuExam")


class TickResetRestoreTest(ExamPasswordBaseTest):
    def test_tick_resets_after_delay_and_restores_after_end(self):
        originals = {u.username: u.password for u in
                     User.objects.filter(username__in=[self.s1.username, self.s2.username])}

        # 重置前先用旧密码登录，模拟正在答题的学生
        self.client.logout()
        self.assertTrue(self.client.login(username=self.s1.username,
                                          password="old_pass_s1"))

        actions = tick()
        self.assertTrue(any(a["action"] == "reset" and a["reset"] == 2 for a in actions))
        s1 = User.objects.get(pk=self.s1.pk)
        self.assertTrue(s1.check_password("3387xmuExam"))
        self.assertFalse(s1.check_password("old_pass_s1"))
        self.assertTrue(User.objects.get(pk=self.s2.pk).check_password("3388xmuExam"))

        batch = active_batch(self.contest)
        self.assertIsNotNone(batch)
        self.assertEqual(batch.items.count(), 2)
        item = batch.items.get(user=self.s1)
        self.assertEqual(item.original_hash, originals[self.s1.username])

        # 改密码不会踢掉已登录的会话（本系统禁用了 get_session_auth_hash）
        resp = self.client.get(self.reverse("user_profile_api"))
        self.assertSuccess(resp)

        # 新登录：旧密码失效、考试密码可登录
        self.client.logout()
        self.assertFalse(self.client.login(username=self.s1.username,
                                           password="old_pass_s1"))
        self.assertTrue(self.client.login(username=self.s1.username,
                                          password="3387xmuExam"))

        # 考试结束 → 还原为原哈希（逐字节一致）
        self.contest.end_time = now() - timedelta(minutes=1)
        self.contest.save(update_fields=["end_time"])
        actions = tick()
        self.assertTrue(any(a["action"] == "restore" and a["restored"] == 2
                            for a in actions))
        for username, original in originals.items():
            self.assertEqual(self._pw(User.objects.get(username=username)), original)
        self.assertIsNone(active_batch(self.contest))
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))

    def test_tick_does_not_trigger_before_delay(self):
        self.contest.start_time = now() - timedelta(minutes=10)
        self.contest.save(update_fields=["start_time"])
        self.assertEqual(tick(), [])
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))

    def test_tick_does_not_trigger_outside_window(self):
        self.contest.start_time = now() + timedelta(minutes=10)
        self.contest.end_time = now() + timedelta(hours=1)
        self.contest.save(update_fields=["start_time", "end_time"])
        self.assertEqual(tick(), [])
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))

        # 窗口内但 is_exam 被关掉
        self.contest.start_time = now() - timedelta(minutes=35)
        self.contest.save(update_fields=["start_time"])
        self.contest.is_exam = False
        self.contest.save(update_fields=["is_exam"])
        self.assertEqual(tick(), [])
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))

    def test_disabled_policy_does_not_trigger(self):
        self.policy.enabled = False
        self.policy.save(update_fields=["enabled"])
        self.assertEqual(tick(), [])
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))

    def test_idempotent_and_roster_topup(self):
        tick()
        batch = active_batch(self.contest)
        orig_s1 = batch.items.get(user=self.s1).original_hash

        # 重复 tick：不产生新批次，不覆盖原备份
        self.assertEqual(tick(), [])
        self.assertEqual(ExamPasswordBatch.objects.filter(contest=self.contest).count(), 1)
        self.assertEqual(ExamPasswordBackup.objects.filter(batch=batch).count(), 2)
        self.assertEqual(batch.items.get(user=self.s1).original_hash, orig_s1)

        # 名单中途新增学生 → 自动补齐
        s3 = self.create_user("22920262203389", "old_pass_s3", login=False)
        self.contest.exam_users = [self.s1.username, self.s2.username, s3.username]
        self.contest.save(update_fields=["exam_users"])
        actions = tick()
        self.assertTrue(any(a["action"] == "reset" and a["reset"] == 1 for a in actions))
        self.assertEqual(ExamPasswordBackup.objects.filter(batch=batch).count(), 3)
        self.assertTrue(User.objects.get(pk=s3.pk).check_password("3389xmuExam"))
        self.assertEqual(batch.items.get(user=self.s1).original_hash, orig_s1)

    def test_skips_admin_and_disabled_and_other_exam(self):
        disabled = self.create_user("22920262203390", "old_pass_s4", login=False)
        disabled.is_disabled = True
        disabled.save(update_fields=["is_disabled"])
        s5 = self.create_user("22920262203391", "old_pass_s5", login=False)

        # 另一场进行中的考试先把 s5 重置了
        other = Contest.objects.create(
            title="另一场", description="", created_by=self.admin,
            start_time=now() - timedelta(minutes=35),
            end_time=now() + timedelta(minutes=25),
            rule_type=ContestRuleType.OI, password="", allowed_ip_ranges=[],
            visible=True, real_time_rank=False, is_exam=True,
            exam_users=[s5.username])
        ContestExamPasswordPolicy.objects.create(
            contest=other, enabled=True, delay_minutes=30,
            rule="sid4", template="", suffix="xmuExam")
        tick()

        self.contest.exam_users = [self.s1.username, self.admin.username,
                                   disabled.username, s5.username]
        self.contest.save(update_fields=["exam_users"])
        apply_reset(self.contest, trigger="manual")
        batch = active_batch(self.contest)
        skipped = {(i["username"], i["reason"]) for i in batch.skipped_users}
        self.assertIn((self.admin.username, "admin"), skipped)
        self.assertIn((disabled.username, "disabled"), skipped)
        self.assertIn((s5.username, "other_exam"), skipped)
        # 管理员 / 停用 / 其他考试学生都没被改密码
        self.assertTrue(User.objects.get(pk=self.admin.pk).check_password("admin_pw_123"))
        self.assertTrue(User.objects.get(pk=disabled.pk).check_password("old_pass_s4"))
        self.assertTrue(User.objects.get(pk=s5.pk).check_password("3391xmuExam"))
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("3387xmuExam"))

    def test_restore_skips_password_changed_after_reset(self):
        tick()
        self.contest.end_time = now() - timedelta(minutes=1)
        self.contest.save(update_fields=["end_time"])
        # 模拟：考试结束后、自动还原前，学生自己改了密码
        User.objects.filter(pk=self.s1.pk).update(password=make_password("changed_by_s1"))
        original_s2 = self._pw(self.s2)  # 此时已是考试密码
        actions = tick()
        restore_action = [a for a in actions if a["action"] == "restore"][0]
        self.assertEqual(restore_action["restored"], 1)
        self.assertEqual(restore_action["skipped"], [self.s1.username])
        # 学生的新密码被保留
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("changed_by_s1"))
        self.assertFalse(User.objects.get(pk=self.s1.pk).check_password("3387xmuExam"))
        # s2 正常还原
        self.assertTrue(User.objects.get(pk=self.s2.pk).check_password("old_pass_s2"))
        batch = ExamPasswordBatch.objects.filter(contest=self.contest).order_by("-id").first()
        self.assertEqual(batch.restore_skipped_users, [self.s1.username])
        self.assertNotEqual(original_s2, self._pw(self.s2))

    def test_restore_when_exam_disabled_or_invisible(self):
        tick()
        self.contest.is_exam = False
        self.contest.save(update_fields=["is_exam"])
        restore_if_window_closed(self.contest, reason="contest_edit")
        self.assertIsNone(active_batch(self.contest))
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))

        # 不可见 → 窗口关闭 → 还原
        self.contest.is_exam = True
        self.contest.save(update_fields=["is_exam"])
        tick()
        self.assertIsNotNone(active_batch(self.contest))
        self.contest.visible = False
        self.contest.save(update_fields=["visible"])
        restore_if_window_closed(self.contest, reason="contest_edit")
        self.assertIsNone(active_batch(self.contest))
        self.assertTrue(User.objects.get(pk=self.s2.pk).check_password("old_pass_s2"))

    def test_status_states(self):
        # 已启用、未到点
        self.contest.start_time = now() + timedelta(minutes=10)
        self.contest.end_time = now() + timedelta(hours=1)
        self.contest.save(update_fields=["start_time", "end_time"])
        st = get_status(self.contest)
        self.assertEqual(st["state"], "scheduled")
        self.assertIsNotNone(st["policy"]["trigger_at"])
        self.assertEqual(st["sample"]["password"], "3387xmuExam")

        # 到点重置后 active
        self.contest.start_time = now() - timedelta(minutes=35)
        self.contest.end_time = now() + timedelta(minutes=25)
        self.contest.save(update_fields=["start_time", "end_time"])
        apply_reset(self.contest, trigger="manual")
        st = get_status(self.contest)
        self.assertEqual(st["state"], "active")
        self.assertEqual(st["batch"]["reset_count"], 2)
        self.assertTrue(st["can_restore"])
        self.assertFalse(st["can_save"])

        # 结束后 restored
        self.contest.end_time = now() - timedelta(minutes=1)
        self.contest.save(update_fields=["end_time"])
        restore(self.contest, reason="exam_end")
        st = get_status(self.contest)
        self.assertEqual(st["state"], "restored")
        self.assertIsNone(active_batch(self.contest))


class ExamPasswordAdminAPITest(ExamPasswordBaseTest):
    def test_save_validation_and_persist(self):
        self._login_admin()
        url = self.reverse("exam_password_save_api")
        # 成功保存
        resp = self.client.post(url, data={
            "contest_id": self.contest.id, "enabled": True, "delay_minutes": 45,
            "rule": "sid6", "template": "", "suffix": "Exam2026"}, format="json")
        self.assertSuccess(resp)
        self.policy.refresh_from_db()
        self.assertEqual((self.policy.delay_minutes, self.policy.rule, self.policy.suffix),
                         (45, "sid6", "Exam2026"))
        self.assertEqual(resp.data["data"]["sample"]["password"], "203387Exam2026")

        # 延迟 >= 考试时长（当前 60 分钟）
        resp = self.client.post(url, data={
            "contest_id": self.contest.id, "enabled": True, "delay_minutes": 90,
            "rule": "sid4", "suffix": "xmuExam"}, format="json")
        self.assertFailed(resp)

        # 后缀为空 / 含空格
        for bad_suffix in ("", "bad suffix"):
            resp = self.client.post(url, data={
                "contest_id": self.contest.id, "enabled": True, "delay_minutes": 30,
                "rule": "sid4", "suffix": bad_suffix}, format="json")
            self.assertFailed(resp)

        # 自定义模板缺少占位符
        resp = self.client.post(url, data={
            "contest_id": self.contest.id, "enabled": True, "delay_minutes": 30,
            "rule": "custom", "template": "abc", "suffix": "xmuExam"}, format="json")
        self.assertFailed(resp)

        # 自定义模板成功
        resp = self.client.post(url, data={
            "contest_id": self.contest.id, "enabled": True, "delay_minutes": 30,
            "rule": "custom", "template": "py-{sid4}", "suffix": "xmuExam"}, format="json")
        self.assertSuccess(resp)
        self.assertEqual(resp.data["data"]["sample"]["password"], "py-3387xmuExam")

    def test_save_requires_exam_and_roster(self):
        self._login_admin()
        url = self.reverse("exam_password_save_api")
        self.contest.exam_users = []
        self.contest.save(update_fields=["exam_users"])
        resp = self.client.post(url, data={
            "contest_id": self.contest.id, "enabled": True, "delay_minutes": 30,
            "rule": "sid4", "suffix": "xmuExam"}, format="json")
        self.assertFailed(resp)

        self.contest.is_exam = False
        self.contest.save(update_fields=["is_exam"])
        resp = self.client.post(url, data={
            "contest_id": self.contest.id, "enabled": False, "delay_minutes": 30,
            "rule": "sid4", "suffix": "xmuExam"}, format="json")
        self.assertFailed(resp)

    def test_save_rejected_while_batch_active(self):
        apply_reset(self.contest, trigger="manual")
        self._login_admin()
        resp = self.client.post(self.reverse("exam_password_save_api"), data={
            "contest_id": self.contest.id, "enabled": True, "delay_minutes": 30,
            "rule": "sid6", "suffix": "xmuExam"}, format="json")
        self.assertFailed(resp)

    def test_permission_only_creator_or_super_admin(self):
        other = self.create_admin("exam_pw_other", "other_pw_123", login=False)
        self.assertIsNotNone(other)
        self._login_admin("exam_pw_other", "other_pw_123")
        resp = self.client.get(self.reverse("exam_password_api"),
                               {"contest_id": self.contest.id})
        self.assertFailed(resp)
        resp = self.client.post(self.reverse("exam_password_reset_now_api"), data={
            "contest_id": self.contest.id}, format="json")
        self.assertFailed(resp)
        resp = self.client.get(self.reverse("exam_password_export_api"),
                               {"contest_id": self.contest.id})
        self.assertFailed(resp)

        super_admin = self.create_super_admin("exam_pw_root", "root_pw_123", login=False)
        self.assertIsNotNone(super_admin)
        self._login_admin("exam_pw_root", "root_pw_123")
        resp = self.client.get(self.reverse("exam_password_api"),
                               {"contest_id": self.contest.id})
        self.assertSuccess(resp)

    def test_reset_now_and_restore_now_api(self):
        self._login_admin()
        resp = self.client.post(self.reverse("exam_password_reset_now_api"), data={
            "contest_id": self.contest.id}, format="json")
        self.assertSuccess(resp)
        self.assertEqual(resp.data["data"]["result"]["reset_count"], 2)
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("3387xmuExam"))
        self.assertEqual(resp.data["data"]["status"]["state"], "active")

        resp = self.client.post(self.reverse("exam_password_restore_now_api"), data={
            "contest_id": self.contest.id}, format="json")
        self.assertSuccess(resp)
        self.assertEqual(resp.data["data"]["result"]["restored"], 2)
        self.assertTrue(User.objects.get(pk=self.s1.pk).check_password("old_pass_s1"))
        # 手动还原会同时关闭自动重置（避免 cron 下一分钟又重置），状态显示已还原
        self.policy.refresh_from_db()
        self.assertFalse(self.policy.enabled)
        self.assertEqual(resp.data["data"]["status"]["state"], "restored")

        # 不在考试窗口内不能手动重置
        self.contest.start_time = now() + timedelta(minutes=10)
        self.contest.end_time = now() + timedelta(hours=1)
        self.contest.save(update_fields=["start_time", "end_time"])
        resp = self.client.post(self.reverse("exam_password_reset_now_api"), data={
            "contest_id": self.contest.id}, format="json")
        self.assertFailed(resp)

    def test_export_xlsx(self):
        self._login_admin()
        resp = self.client.get(self.reverse("exam_password_export_api"),
                               {"contest_id": self.contest.id})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheet", resp["Content-Type"])
        self.assertEqual(resp.content[:2], b"PK")
        self.assertIn("exam-passwords-%s.xlsx" % self.contest.id,
                      resp["Content-Disposition"])

    def test_status_api(self):
        self._login_admin()
        resp = self.client.get(self.reverse("exam_password_api"),
                               {"contest_id": self.contest.id})
        self.assertSuccess(resp)
        data = resp.data["data"]
        self.assertEqual(data["roster_count"], 2)
        self.assertEqual(data["policy"]["rule"], "sid4")
        self.assertEqual(data["policy"]["suffix"], "xmuExam")
        self.assertEqual(data["sample"]["password"], "3387xmuExam")
