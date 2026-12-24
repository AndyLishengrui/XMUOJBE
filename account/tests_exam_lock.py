from datetime import timedelta

from django.core.cache import cache
from django.utils.timezone import now

from account.exam_lock import ACTIVE_EXAM_CACHE_KEY, CONTENT_BLACKOUT_CACHE_KEY
from utils.api.tests import APITestCase
from utils.constants import ContestRuleType
from contest.models import Contest


class ExamLockMiddlewareTest(APITestCase):
    def setUp(self):
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)
        self.regular = self.create_user("student_lock", "student_lock_123")
        self.client.logout()
        self.admin = self.create_admin("admin_lock", "admin_lock_123", login=False)
        self.exam = Contest.objects.create(
            title="考试锁测试",
            description="",
            created_by=self.admin,
            start_time=now() - timedelta(minutes=5),
            end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.ACM,
            password="exam123",
            allowed_ip_ranges=[],
            visible=True,
            real_time_rank=False,
            is_exam=True,
            exam_users=[self.regular.username],
        )
        # setUp 里的 client.login 可能已在考试创建前把空考试列表缓存了
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)

    def tearDown(self):
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)

    def _as_student(self):
        self.client.logout()
        self.client.login(username="student_lock", password="student_lock_123")
        # 只清考试缓存键；不要 cache.clear()（会把 session 缓存一起清掉导致登出）
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)

    def test_student_blocked_from_global_submission_list(self):
        self._as_student()
        resp = self.client.get(self.reverse("submission_list_api"), {"limit": 20, "myself": "1"})
        self.assertEqual(resp.data["error"], "exam-locked")

    def test_student_blocked_from_global_problem_bank(self):
        self._as_student()
        resp = self.client.get(self.reverse("problem_api"))
        self.assertEqual(resp.data["error"], "exam-locked")

    def test_student_blocked_from_contest_list(self):
        self._as_student()
        resp = self.client.get(self.reverse("contest_list_api"))
        self.assertEqual(resp.data["error"], "exam-locked")

    def test_student_allowed_into_active_exam(self):
        self._as_student()
        resp = self.client.get(self.reverse("contest_api"), {"id": self.exam.id})
        self.assertSuccess(resp)

    def test_student_blocked_from_other_contest(self):
        self._as_student()
        other = Contest.objects.create(
            title="另一场考试", description="", created_by=self.admin,
            start_time=now() - timedelta(minutes=5), end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.ACM, password="", allowed_ip_ranges=[],
            visible=True, real_time_rank=False, is_exam=False,
        )
        from account.exam_lock import get_active_exam_ids, get_active_exams
        qs = Contest.objects.filter(is_exam=True, visible=True,
                                    start_time__lte=now(), end_time__gte=now())
        self.assertEqual(qs.count(), 1, msg="qs=%r exam=%r" % (list(qs.values()), self.exam.id))
        self.assertEqual(len(get_active_exams()), 1, msg="active=%r" % get_active_exams())
        resp = self.client.get(self.reverse("contest_api"), {"id": other.id})
        self.assertEqual(resp.data["error"], "exam-locked",
                         msg="GET=%r other=%r active=%r exam=%r data=%r" % (
                             resp.wsgi_request.GET, other.id, get_active_exam_ids(), self.exam.id, resp.data))

    def test_student_allowed_exam_problems_and_password(self):
        self._as_student()
        # 先通过本场考试密码，才能看题
        resp = self.client.post(self.reverse("contest_password_api"),
                                data={"contest_id": self.exam.id, "password": "exam123"}, format="json")
        self.assertSuccess(resp)

        resp = self.client.get(self.reverse("contest_problem_api"), {"contest_id": self.exam.id})
        self.assertSuccess(resp)

    def test_student_blocked_from_other_contest_problems(self):
        self._as_student()
        resp = self.client.get(self.reverse("contest_problem_api"), {"contest_id": 999999})
        self.assertEqual(resp.data["error"], "exam-locked")

    def test_roster_only_locks_listed_students(self):
        other = self.create_user("other_course", "other_course_123", login=False)
        self.exam.exam_users = ["student_lock"]
        self.exam.save(update_fields=["exam_users"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

        self._as_student()
        resp = self.client.get(self.reverse("submission_list_api"), {"limit": 20})
        self.assertEqual(resp.data["error"], "exam-locked")

        # 名单外的其他课程学生：不进考试模式，正常使用
        self.client.logout()
        self.client.login(username="other_course", password="other_course_123")
        resp = self.client.get(self.reverse("submission_list_api"), {"limit": 20})
        self.assertSuccess(resp)
        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        self.assertFalse(resp.data["data"]["exam_mode"]["locked"])

    def test_roster_mode_anonymous_not_blocked_without_exam_ip(self):
        self.exam.exam_users = ["student_lock"]
        self.exam.save(update_fields=["exam_users"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        self.client.logout()
        resp = self.client.get(self.reverse("problem_api"), {"limit": 20})
        self.assertSuccess(resp)

    def test_website_config_exposes_exam_mode(self):
        self._as_student()
        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        mode = resp.data["data"]["exam_mode"]
        self.assertTrue(mode["active"])
        self.assertTrue(mode["locked"])
        self.assertEqual(mode["contest_id"], self.exam.id)

    def test_global_mode_anonymous_blocked_from_data_but_can_read_website(self):
        # 全站锁定模式：匿名数据 API 全封；站点配置仍可读
        self.exam.exam_users = []
        self.exam.exam_global = True
        self.exam.save(update_fields=["exam_users", "exam_global"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        self.client.logout()
        resp = self.client.get(self.reverse("contest_api"), {"id": self.exam.id})
        self.assertEqual(resp.data["error"], "exam-locked")

        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        self.assertFalse(resp.data["data"]["exam_mode"]["locked"])

    def test_empty_roster_without_global_does_not_lock(self):
        # 空名单 + 未开全站：不锁任何人（学生/匿名都正常）
        self.exam.exam_users = []
        self.exam.exam_global = False
        self.exam.save(update_fields=["exam_users", "exam_global"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

        self._as_student()
        resp = self.client.get(self.reverse("submission_list_api"), {"limit": 20})
        self.assertSuccess(resp)
        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        self.assertFalse(resp.data["data"]["exam_mode"]["locked"])

        self.client.logout()
        resp = self.client.get(self.reverse("problem_api"), {"limit": 20})
        self.assertSuccess(resp)

    def test_non_roster_student_cannot_access_exam(self):
        other = self.create_user("other_course2", "other_course2_123", login=False)
        self.assertIsNotNone(other)
        self.client.logout()
        self.client.login(username="other_course2", password="other_course2_123")
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

        resp = self.client.get(self.reverse("contest_api"), {"id": self.exam.id})
        self.assertEqual(resp.data["data"], "你不在本场考试名单中")

        resp = self.client.get(self.reverse("contest_problem_api"), {"contest_id": self.exam.id})
        self.assertEqual(resp.data["data"], "你不在本场考试名单中")

        resp = self.client.post(self.reverse("contest_password_api"),
                                data={"contest_id": self.exam.id, "password": "exam123"},
                                format="json")
        self.assertEqual(resp.data["data"], "你不在本场考试名单中")

    def test_global_mode_locks_all_non_admins(self):
        self.exam.exam_users = []
        self.exam.exam_global = True
        self.exam.save(update_fields=["exam_users", "exam_global"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

        self._as_student()
        resp = self.client.get(self.reverse("submission_list_api"), {"limit": 20})
        self.assertEqual(resp.data["error"], "exam-locked")
        # 仍然是本场考试（全站模式放行所有登录用户）
        resp = self.client.get(self.reverse("contest_api"), {"id": self.exam.id})
        self.assertSuccess(resp)

    def test_cross_exam_isolation(self):
        other_user = self.create_user("exam2_student", "exam2_student_123", login=False)
        exam2 = Contest.objects.create(
            title="第二场考试", description="", created_by=self.admin,
            start_time=now() - timedelta(minutes=5), end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.ACM, password="exam456", allowed_ip_ranges=[],
            visible=True, real_time_rank=False, is_exam=True,
            exam_users=[other_user.username],
        )
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

        # student_lock 是 exam1 的人：不能看 exam2
        self._as_student()
        resp = self.client.get(self.reverse("contest_api"), {"id": exam2.id})
        self.assertEqual(resp.data["error"], "exam-locked")
        resp = self.client.get(self.reverse("contest_problem_api"), {"contest_id": exam2.id})
        self.assertEqual(resp.data["error"], "exam-locked")

        # 自己的 exam1 仍可访问
        resp = self.client.get(self.reverse("contest_api"), {"id": self.exam.id})
        self.assertSuccess(resp)

    def test_exam_admin_validation(self):
        from contest.views.admin import ContestAPI

        class Req:
            pass

        req = Req()
        req.user = self.admin
        base = {"is_exam": True, "visible": True, "exam_users": [], "exam_global": False}

        self.assertIn("考试名单不能为空",
                      ContestAPI._check_exam_users(dict(base), req))
        # 不可见（草稿）允许空名单
        self.assertIsNone(
            ContestAPI._check_exam_users(dict(base, visible=False), req))
        # 非超管不能开全站
        self.assertIn("只有超级管理员",
                      ContestAPI._check_exam_users(dict(base, exam_global=True), req))

        # 超管可以开全站
        root = self.create_super_admin("root_exam", "root_exam_123", login=False)
        req.user = root
        self.assertIsNone(
            ContestAPI._check_exam_users(dict(base, exam_global=True), req))
        # 全站锁定只能用于考试
        self.assertIn("只能用于考试场",
                      ContestAPI._check_exam_users(
                          dict(base, is_exam=False, exam_global=True), req))

    def test_old_submission_detail_blocked(self):
        from copy import deepcopy
        from problem.models import Problem
        from submission.models import Submission
        from submission.tests import DEFAULT_PROBLEM_DATA

        self._as_student()
        data = deepcopy(DEFAULT_PROBLEM_DATA)
        data.pop("tags", None)
        data["_id"] = "EXAM-LOCK-OLD-SUB"
        data["created_by"] = self.admin
        problem = Problem.objects.create(**data)
        sub = Submission.objects.create(
            problem=problem, user_id=self.regular.id, username=self.regular.username,
            language="C", code="print(1)",
        )
        resp = self.client.get(self.reverse("submission_api"), {"id": sub.id})
        self.assertEqual(resp.data["error"], "error")
        self.assertIn("考试进行中", resp.data["data"])

    def test_admin_not_locked(self):
        self.client.logout()
        self.client.login(username="admin_lock", password="admin_lock_123")
        resp = self.client.get(self.reverse("submission_list_api"), {"limit": 20})
        self.assertSuccess(resp)

    def test_lock_expires_with_exam_end(self):
        self._as_student()
        self.exam.end_time = now() - timedelta(minutes=1)
        self.exam.save(update_fields=["end_time"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        resp = self.client.get(self.reverse("problem_api"), {"limit": 20})
        self.assertSuccess(resp)

    # ------------------------------------------------------------------
    # 考试静默窗口（2026-12-24）：开考前 1 小时 ~ 考试结束后 30 分钟，全站提示/题解关闭
    # ------------------------------------------------------------------
    def _set_exam_window(self, start_delta, end_delta, visible=True):
        self.exam.start_time = now() + start_delta
        self.exam.end_time = now() + end_delta
        self.exam.visible = visible
        self.exam.save(update_fields=["start_time", "end_time", "visible"])
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)

    def test_content_blackout_window(self):
        from account.exam_lock import is_content_blackout

        # setUp 的考试正在进行 → 静默中
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)
        self.assertTrue(is_content_blackout())

        # 考前 1 小时内（还有 30 分钟）→ 已静默
        self._set_exam_window(timedelta(minutes=30), timedelta(hours=2))
        self.assertTrue(is_content_blackout())

        # 考前 1 小时外（还有 2 小时）→ 未静默
        self._set_exam_window(timedelta(hours=2), timedelta(hours=3))
        self.assertFalse(is_content_blackout())

        # 刚结束 10 分钟 → 仍在 30 分钟宽限内，继续静默
        self._set_exam_window(timedelta(hours=-2), timedelta(minutes=-10))
        self.assertTrue(is_content_blackout())

        # 结束 40 分钟（超过 30 分钟宽限）→ 未静默
        self._set_exam_window(timedelta(hours=-3), timedelta(minutes=-40))
        self.assertFalse(is_content_blackout())

        # 已结束很久 → 未静默
        self._set_exam_window(timedelta(hours=-3), timedelta(hours=-1))
        self.assertFalse(is_content_blackout())

        # 隐藏的考试草稿不触发静默
        self._set_exam_window(timedelta(minutes=30), timedelta(hours=2), visible=False)
        self.assertFalse(is_content_blackout())

    def test_website_exposes_content_blackout(self):
        from account.exam_lock import is_content_blackout

        # 考前 30 分钟：考试未开始（active=False），但静默已生效
        self._set_exam_window(timedelta(minutes=30), timedelta(hours=2))
        self.assertTrue(is_content_blackout())
        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        mode = resp.data["data"]["exam_mode"]
        self.assertFalse(mode["active"])
        self.assertTrue(mode["content_blackout"])

        # 进行中：同时 active + blackout
        self._set_exam_window(timedelta(minutes=-5), timedelta(hours=1))
        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        mode = resp.data["data"]["exam_mode"]
        self.assertTrue(mode["active"])
        self.assertTrue(mode["content_blackout"])

        # 考前 2 小时：未静默
        self._set_exam_window(timedelta(hours=2), timedelta(hours=3))
        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        self.assertFalse(resp.data["data"]["exam_mode"]["content_blackout"])

    def test_hint_blanked_during_content_blackout(self):
        from copy import deepcopy
        from problem.models import Problem
        from problem.links import LinksPolicy
        from submission.tests import DEFAULT_PROBLEM_DATA

        data = deepcopy(DEFAULT_PROBLEM_DATA)
        data.pop("tags", None)
        data["_id"] = "EXAM-BLACKOUT-HINT"
        data["hint"] = '<p>提示：注意输出格式。<a href="/tc/s/abc">参考题解</a></p>'
        data["created_by"] = self.admin
        problem = Problem.objects.create(**data)

        # 考试进行中 → 静默：任何用户（含管理员前端视图）都拿不到 hint
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)
        self.assertEqual(
            LinksPolicy.for_user(self.admin, problem=problem).hint(problem), "")
        self.assertEqual(
            LinksPolicy.for_user(None, problem=problem).hint(problem), "")

        # 考前 1 小时外 → 恢复原文（管理员 bypass → 完整 hint 含链接）
        self._set_exam_window(timedelta(hours=2), timedelta(hours=3))
        hint = LinksPolicy.for_user(self.admin, problem=problem).hint(problem)
        self.assertIn("注意输出格式", hint)
        self.assertIn("参考题解", hint)

        # 考前 30 分钟 → 再次静默
        self._set_exam_window(timedelta(minutes=30), timedelta(hours=2))
        self.assertEqual(
            LinksPolicy.for_user(self.admin, problem=problem).hint(problem), "")
