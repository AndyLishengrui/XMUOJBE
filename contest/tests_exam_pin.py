"""比赛列表「考试特化展示」测试（2026-12-16）。

规则：
- 名单内学生 + 所有管理员：未结束（未开始/进行中）的 is_exam 比赛固定排第一行，
  不受 my=1 / owner= / keyword / status / rule_type 过滤影响，序列化带 exam_for_me=True；
- 已结束的名单考试：不置顶、exam_for_me=False，回到普通行；
- 名单外学生 / 匿名：is_exam 比赛从实验列表隐藏；
- 题库页（category=question_bank）行为不变。
"""

from datetime import timedelta
from unittest import mock

from django.utils.timezone import now

from contest.models import Contest, TeachingClass
from utils.api.tests import APITestCase
from utils.constants import ContestRuleType


class ContestExamPinTest(APITestCase):
    def setUp(self):
        self.admin = self.create_admin("pin_admin", "pin_admin_123", login=False)
        self.admin2 = self.create_admin("pin_admin2", "pin_admin2_123", login=False)
        self.teacher = self.create_admin("pin_teacher", "pin_teacher_123", login=False)
        self.s_in = self.create_user("pin_s_in", "pin_s_in_123", login=False)
        self.s_out = self.create_user("pin_s_out", "pin_s_out_123", login=False)
        self.s_other = self.create_user("pin_s_other", "pin_s_other_123", login=False)

        self.cls = TeachingClass.objects.create(
            name="PinPython班", teacher=self.teacher, term="2026-2027-1")
        self.cls.students.set([self.s_in])

        def make(owner, title, **kw):
            defaults = dict(
                description="", created_by=owner,
                start_time=now() - timedelta(hours=1),
                end_time=now() + timedelta(hours=1),
                rule_type=ContestRuleType.OI, password=None,
                allowed_ip_ranges=[], visible=True, real_time_rank=True,
                is_exam=False, exam_users=[], is_question_bank=False,
            )
            defaults.update(kw)
            return Contest.objects.create(title=title, **defaults)

        self.c_exam_now = make(
            self.admin, "期末考试(进行中)", is_exam=True, password="Exam2026",
            exam_users=[self.s_in.username])
        self.c_exam_future = make(
            self.admin, "期末考试(未开始)", is_exam=True, password="Exam2026",
            start_time=now() + timedelta(hours=1),
            end_time=now() + timedelta(hours=2),
            exam_users=[self.s_in.username])
        self.c_exam_ended = make(
            self.admin, "期末考试(已结束)", is_exam=True,
            start_time=now() - timedelta(hours=2),
            end_time=now() - timedelta(hours=1),
            exam_users=[self.s_in.username])
        self.c_exam_other = make(
            self.admin, "别人的考试", is_exam=True,
            exam_users=[self.s_other.username])

        self.c_normal = make(self.teacher, "本班实验")
        self.c_normal.teaching_classes.set([self.cls])
        self.c_normal2 = make(self.admin2, "别的老师实验")
        self.c_qb = make(self.teacher, "题库练习", is_question_bank=True)
        self.c_qb_exam = make(self.teacher, "题库+考试标记", is_question_bank=True,
                              is_exam=True, exam_users=[self.s_in.username])

    def _user(self, username):
        from account.models import User
        return User.objects.get(username=username)

    def _list(self, username, **params):
        self.client.logout()
        if username:
            self.client.force_login(self._user(username))
        params.setdefault("category", "experiment")
        params.setdefault("offset", 0)
        params.setdefault("limit", 50)
        # 考试锁中间件会挡住锁定学生的 /api/contests（真实考试中路由也会直接把人
        # 带进考场页）。这里只测列表接口本身的筛选/置顶逻辑，故临时屏蔽考试锁。
        with mock.patch("account.exam_lock.get_active_exams", return_value=[]):
            resp = self.client.get(self.reverse("contest_list_api"), params)
        self.assertSuccess(resp)
        return resp.data["data"]

    @staticmethod
    def _ids(data):
        return [r["id"] for r in data["results"]]

    def test_roster_student_pinned_even_with_my_and_owner_filters(self):
        # 学生默认：my=1（教学班过滤）+ owner 指向任课老师 —— 考试仍固定第一行
        data = self._list(self.s_in.username, my=1, owner=self.teacher.username)
        self.assertEqual(self._ids(data)[:2],
                         [self.c_exam_now.id, self.c_exam_future.id])
        self.assertTrue(data["results"][0]["exam_for_me"])
        self.assertTrue(data["results"][1]["exam_for_me"])
        # 本班普通实验仍在（排在置顶之后）
        self.assertIn(self.c_normal.id, self._ids(data))
        # 别人的实验 / 考试（不在名单）不出现
        self.assertNotIn(self.c_normal2.id, self._ids(data))
        self.assertNotIn(self.c_exam_other.id, self._ids(data))

    def test_roster_student_pinned_even_with_keyword_mismatch(self):
        data = self._list(self.s_in.username, keyword="绝对搜不到的关键词")
        ids = self._ids(data)
        self.assertEqual(ids[:2], [self.c_exam_now.id, self.c_exam_future.id])
        # 普通行被关键词过滤掉了
        self.assertNotIn(self.c_normal.id, ids)

    def test_roster_student_exam_hidden_from_non_roster(self):
        data = self._list(self.s_out.username)
        ids = self._ids(data)
        for c in (self.c_exam_now, self.c_exam_future, self.c_exam_ended,
                  self.c_exam_other):
            self.assertNotIn(c.id, ids)
        self.assertFalse(any(r["exam_for_me"] for r in data["results"]))

    def test_exam_hidden_from_anonymous(self):
        resp = self.client.get(self.reverse("contest_list_api"),
                               {"category": "experiment", "offset": 0, "limit": 50})
        self.assertSuccess(resp)
        ids = [r["id"] for r in resp.data["data"]["results"]]
        for c in (self.c_exam_now, self.c_exam_future, self.c_exam_ended,
                  self.c_exam_other):
            self.assertNotIn(c.id, ids)

    def test_admin_sees_all_exams_pinned_even_with_owner_filter(self):
        data = self._list(self.admin2.username, owner=self.admin2.username)
        ids = self._ids(data)
        # 进行中优先（两场按结束时间升序），其次未开始；不看名单（别人的考试也置顶）
        self.assertEqual(ids[:3], [self.c_exam_now.id, self.c_exam_other.id,
                                   self.c_exam_future.id])
        for row in data["results"][:3]:
            self.assertTrue(row["exam_for_me"])
        self.assertIn(self.c_normal2.id, ids)
        self.assertNotIn(self.c_normal.id, ids)

    def test_ended_exam_not_pinned_and_no_badge(self):
        data = self._list(self.s_in.username)
        ids = self._ids(data)
        self.assertEqual(ids[:2], [self.c_exam_now.id, self.c_exam_future.id])
        self.assertIn(self.c_exam_ended.id, ids)
        row = [r for r in data["results"] if r["id"] == self.c_exam_ended.id][0]
        self.assertFalse(row["exam_for_me"])

    def test_pagination_with_pinned(self):
        d1 = self._list(self.s_in.username, my=1, limit=1, offset=0)
        self.assertEqual(self._ids(d1), [self.c_exam_now.id])
        d2 = self._list(self.s_in.username, my=1, limit=1, offset=1)
        self.assertEqual(self._ids(d2), [self.c_exam_future.id])
        self.assertEqual(d1["total"], d2["total"])
        self.assertGreaterEqual(d1["total"], 3)

    def test_question_bank_view_unchanged(self):
        data = self._list(self.s_in.username, my=1, category="question_bank")
        ids = self._ids(data)
        self.assertIn(self.c_qb.id, ids)
        self.assertIn(self.c_qb_exam.id, ids)
        # 题库页不打考试徽标、不置顶
        for row in data["results"]:
            self.assertFalse(row["exam_for_me"])
        self.assertNotIn(self.c_exam_now.id, ids)
