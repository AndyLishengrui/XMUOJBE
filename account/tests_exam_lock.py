from datetime import timedelta

from django.core.cache import cache
from django.utils.timezone import now

from account.exam_lock import ACTIVE_EXAM_CACHE_KEY
from utils.api.tests import APITestCase
from utils.constants import ContestRuleType
from contest.models import Contest


class ExamLockMiddlewareTest(APITestCase):
    def setUp(self):
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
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
        )
        # setUp 里的 client.login 可能已在考试创建前把空考试列表缓存了
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

    def tearDown(self):
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

    def _as_student(self):
        self.client.logout()
        self.client.login(username="student_lock", password="student_lock_123")
        # 只清考试缓存键；不要 cache.clear()（会把 session 缓存一起清掉导致登出）
        cache.delete(ACTIVE_EXAM_CACHE_KEY)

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

    def test_anonymous_blocked_from_data_but_can_read_website(self):
        self.client.logout()
        resp = self.client.get(self.reverse("contest_api"), {"id": self.exam.id})
        self.assertEqual(resp.data["error"], "exam-locked")

        resp = self.client.get(self.reverse("website_info_api"))
        self.assertSuccess(resp)
        self.assertFalse(resp.data["data"]["exam_mode"]["locked"])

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
