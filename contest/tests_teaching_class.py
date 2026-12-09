"""教学班 / 「我的实验」过滤（2026-12-09）。"""

from datetime import timedelta

from django.utils.timezone import now

from contest.models import Contest, TeachingClass
from utils.api.tests import APITestCase
from utils.constants import ContestRuleType


class TeachingClassFilterTest(APITestCase):
    def setUp(self):
        self.teacher = self.create_admin("tc_teacher", "tc_teacher_123", login=False)
        self.teacher2 = self.create_admin("tc_teacher2", "tc_teacher2_123", login=False)
        self.student1 = self.create_user("tc_s1", "tc_s1_123", login=False)
        self.student2 = self.create_user("tc_s2", "tc_s2_123", login=False)
        self.student3 = self.create_user("tc_s3", "tc_s3_123", login=False)

        self.class1 = TeachingClass.objects.create(
            name="Python班", teacher=self.teacher, term="2026-2027-1")
        self.class1.students.set([self.student1, self.student2])
        self.class2 = TeachingClass.objects.create(
            name="C程序设计班", teacher=self.teacher2, term="2026-2027-1")
        self.class2.students.set([self.student3])

        def make(owner, title, classes=(), question_bank=False):
            contest = Contest.objects.create(
                title=title, description="", created_by=owner,
                start_time=now() - timedelta(hours=1),
                end_time=now() + timedelta(hours=1),
                rule_type=ContestRuleType.OI, password=None,
                allowed_ip_ranges=[], visible=True, real_time_rank=True,
                is_exam=False, is_question_bank=question_bank)
            if classes:
                contest.teaching_classes.set(classes)
            return contest

        self.c_assigned = make(self.teacher, "实验-已指定教学班", [self.class1])
        self.c_unassigned = make(self.teacher, "实验-未指定教学班")
        self.c_other_assigned = make(self.teacher2, "别的老师-已指定", [self.class2])
        self.c_other_unassigned = make(self.teacher2, "别的老师-未指定")
        self.c_question_bank = make(self.teacher, "题库", question_bank=True)

    def _list(self, username, **params):
        self.client.logout()
        if username:
            self.client.force_login(self._user(username))
        params.setdefault("category", "experiment")
        params.setdefault("offset", 0)
        params.setdefault("limit", 50)
        resp = self.client.get(self.reverse("contest_list_api"), params)
        self.assertSuccess(resp)
        return resp.data["data"]

    @staticmethod
    def _ids(data):
        return sorted(r["id"] for r in data["results"])

    def _user(self, username):
        from account.models import User
        return User.objects.get(username=username)

    def test_student_sees_class_and_teacher_unassigned_only(self):
        data = self._list("tc_s1", my=1)
        self.assertEqual(self._ids(data), sorted([self.c_assigned.id, self.c_unassigned.id]))

    def test_student_without_class_gets_empty_my_list(self):
        data = self._list("tc_s3", my=1)
        # s3 在 teacher2 的班里 → 只能看到 teacher2 的；teacher1 的看不到
        self.assertEqual(self._ids(data), sorted([self.c_other_assigned.id,
                                                  self.c_other_unassigned.id]))

    def test_student_without_any_class(self):
        loner = self.create_user("tc_loner", "tc_loner_123", login=False)
        data = self._list(loner.username, my=1)
        self.assertEqual(self._ids(data), [])

    def test_teacher_my_sees_own_contests(self):
        data = self._list("tc_teacher", my=1)
        self.assertEqual(self._ids(data), sorted([self.c_assigned.id, self.c_unassigned.id]))

    def test_anonymous_my_is_ignored(self):
        data = self._list(None, my=1)
        self.assertIn(self.c_other_unassigned.id, self._ids(data))
        self.assertIn(self.c_assigned.id, self._ids(data))

    def test_question_bank_not_filtered(self):
        data = self._list("tc_s1", my=1, category="question_bank")
        self.assertEqual(self._ids(data), [self.c_question_bank.id])

    def test_shared_contest_not_duplicated(self):
        # 同一个比赛挂到 s1 所在的两个班 → my=1 只能出现一次
        second_class = TeachingClass.objects.create(
            name="Python班2", teacher=self.teacher, term="2026-2027-1")
        second_class.students.set([self.student1])
        self.c_assigned.teaching_classes.add(second_class)
        data = self._list("tc_s1", my=1)
        ids = [r["id"] for r in data["results"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sorted(ids), sorted([self.c_assigned.id, self.c_unassigned.id]))

    def test_my_info_lists_classes(self):
        self.client.force_login(self.student1)
        resp = self.client.get(self.reverse("contest_my_info_api"))
        self.assertSuccess(resp)
        classes = resp.data["data"]["classes"]
        self.assertEqual([c["name"] for c in classes], ["Python班"])
        self.assertEqual(classes[0]["teacher"]["username"], "tc_teacher")
        self.assertFalse(resp.data["data"]["is_teacher"])
