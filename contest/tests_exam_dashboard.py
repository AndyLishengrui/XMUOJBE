"""考试看板（ExamDashboardAPI）升级回归测试（2026-12-09）。

覆盖：提交 IP 聚合（首次/最近/IP 数/IP 变化）、进入 IP 回落（迁移 0018）、
同 IP 提示、名单外提交、状态筛选、IP 搜索、排序、xlsx 导出、权限隔离。
"""

from copy import deepcopy
from datetime import timedelta

from django.utils.timezone import now

from contest.models import (Contest, ContestParticipation, OIContestRank,
                            TeachingClass)
from problem.models import Problem
from submission.models import Submission
from submission.tests import DEFAULT_PROBLEM_DATA
from utils.api.tests import APITestCase
from utils.constants import ContestRuleType


class ExamDashboardTest(APITestCase):
    def setUp(self):
        self.admin = self.create_admin("exam_dash_admin", "exam_dash_admin_123", login=False)
        self.u1 = self.create_user("exam_dash_u1", "exam_dash_u1_123", login=False)
        self.u2 = self.create_user("exam_dash_u2", "exam_dash_u2_123", login=False)
        self.u3 = self.create_user("exam_dash_u3", "exam_dash_u3_123", login=False)
        self.outsider = self.create_user("exam_dash_x", "exam_dash_x_123", login=False)

        self.contest = Contest.objects.create(
            title="考试看板测试", description="", created_by=self.admin,
            start_time=now() - timedelta(hours=1),
            end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.OI, password=None,
            allowed_ip_ranges=[], visible=True, real_time_rank=True,
            is_exam=True,
            exam_users=[self.u1.username, self.u2.username, self.u3.username],
        )
        data = deepcopy(DEFAULT_PROBLEM_DATA)
        data.pop("tags", None)
        data.update({"_id": "EXAMDASH-1", "contest": self.contest,
                     "created_by": self.admin, "rule_type": ContestRuleType.OI})
        self.problem = Problem.objects.create(**data)

        start = self.contest.start_time
        self._submit(self.u1, "10.0.0.1", start + timedelta(minutes=1), result=1, score=0)
        self._submit(self.u1, "10.0.0.2", start + timedelta(minutes=5), result=0, score=100)
        self._submit(self.u2, "10.0.0.1", start + timedelta(minutes=2), result=1, score=100)
        # 名单外账号也提交过（v1.1 之前的场次会出现）
        self._submit(self.outsider, "10.0.0.9", start + timedelta(minutes=3), result=1, score=100)

        # u3 只进入了考试，从未提交 —— IP 来自 mark_enter（迁移 0018）
        ContestParticipation.objects.create(
            user=self.u3, contest=self.contest, enter_count=2,
            first_ip="10.0.0.7", last_ip="10.0.0.7")

        OIContestRank.objects.create(contest=self.contest, user=self.u1, total_score=100,
                                     submission_number=2)
        OIContestRank.objects.create(contest=self.contest, user=self.u2, total_score=50,
                                     submission_number=1)

        self.client.login(username="exam_dash_admin", password="exam_dash_admin_123")

    def _submit(self, user, ip, create_time, result, score=0):
        sub = Submission.objects.create(
            contest=self.contest, problem=self.problem, user_id=user.id,
            username=user.username, language="Python3", code="print(1)", result=result,
            ip=ip, statistic_info={"score": score})
        Submission.objects.filter(id=sub.id).update(create_time=create_time)
        return sub

    def _dashboard(self, **params):
        params.setdefault("contest_id", self.contest.id)
        resp = self.client.get(self.reverse("exam_dashboard_api"), params)
        self.assertSuccess(resp)
        return resp.data["data"]

    @staticmethod
    def _row(data, username):
        return next(r for r in data["rows"] if r["username"] == username)

    def test_ip_aggregation(self):
        data = self._dashboard(limit=50)
        row = self._row(data, self.u1.username)
        self.assertEqual(row["first_ip"], "10.0.0.1")
        self.assertEqual(row["last_ip"], "10.0.0.2")
        self.assertEqual(row["ip_list"], ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(row["distinct_ip_count"], 2)
        self.assertTrue(row["ip_changed"])
        self.assertEqual(row["submission_count"], 2)
        self.assertEqual(row["accepted_count"], 1)

    def test_entry_ip_fallback_for_no_submission(self):
        data = self._dashboard(limit=50)
        row = self._row(data, self.u3.username)
        self.assertEqual(row["status"], "entered")
        self.assertEqual(row["submission_count"], 0)
        self.assertEqual(row["first_ip"], "10.0.0.7")
        self.assertEqual(row["last_ip"], "10.0.0.7")
        self.assertEqual(row["enter_count"], 2)

    def test_shared_ip_detection(self):
        data = self._dashboard(limit=50)
        u1 = self._row(data, self.u1.username)
        u2 = self._row(data, self.u2.username)
        self.assertIn(self.u2.username, [s["username"] for s in u1["shared_ip_with"]])
        self.assertIn(self.u1.username, [s["username"] for s in u2["shared_ip_with"]])
        self.assertEqual(data["summary"]["shared_ip_pairs"], 1)
        self.assertEqual(data["summary"]["ip_changed"], 1)
        shared = data["anomalies"]["shared_ips"]
        self.assertEqual(shared[0]["ip"], "10.0.0.1")
        self.assertEqual(sorted(u["username"] for u in shared[0]["users"]),
                         sorted([self.u1.username, self.u2.username]))

    def test_outsider_submissions(self):
        data = self._dashboard(limit=50)
        self.assertEqual(data["summary"]["outsider_submissions"], 1)
        outsiders = data["anomalies"]["outsiders"]
        self.assertEqual([o["username"] for o in outsiders], [self.outsider.username])
        self.assertEqual(outsiders[0]["submission_count"], 1)
        # 名单外账号不占名单人数
        self.assertEqual(data["summary"]["total"], 3)

    def test_summary_and_default_sort(self):
        data = self._dashboard(limit=50)
        summary = data["summary"]
        self.assertEqual(summary["entered"], 3)
        self.assertEqual(summary["submitted"], 2)
        self.assertEqual(summary["unsubmitted"], 1)
        self.assertEqual(summary["ac_users"], 1)
        self.assertEqual([r["username"] for r in data["rows"]],
                         [self.u1.username, self.u2.username, self.u3.username])

    def test_keyword_matches_ip(self):
        data = self._dashboard(keyword="10.0.0.2")
        self.assertEqual([r["username"] for r in data["rows"]], [self.u1.username])

    def test_status_filter(self):
        data = self._dashboard(status="unsubmitted")
        self.assertEqual([r["username"] for r in data["rows"]], [self.u3.username])
        data = self._dashboard(status="anomaly")
        self.assertEqual(sorted(r["username"] for r in data["rows"]),
                         sorted([self.u1.username, self.u2.username]))

    def test_sort_by_username(self):
        data = self._dashboard(sort="username")
        self.assertEqual([r["username"] for r in data["rows"]],
                         sorted([self.u1.username, self.u2.username, self.u3.username]))

    def test_score_sort_uses_oi_finish_time(self):
        # u2 也拿 100 分，但 2 分钟就完成；u1 5 分钟才完成 ⇒ u2 必须排在 u1 前面。
        OIContestRank.objects.filter(contest=self.contest, user=self.u2).update(total_score=100)
        data = self._dashboard(sort="score")
        self.assertEqual([r["username"] for r in data["rows"]],
                         [self.u2.username, self.u1.username, self.u3.username])
        self.assertEqual(self._row(data, self.u2.username)["elapsed_seconds"], 120)
        self.assertEqual(self._row(data, self.u1.username)["elapsed_seconds"], 300)
        self.assertIsNone(self._row(data, self.u3.username)["finish_time"])

    def test_anomaly_sort_keeps_oi_finish_order(self):
        OIContestRank.objects.filter(contest=self.contest, user=self.u2).update(total_score=100)
        data = self._dashboard(sort="anomaly")
        # 异常优先（u1/u2 同 IP），同组内仍按完成时间：u2(2m) → u1(5m) → u3。
        self.assertEqual([r["username"] for r in data["rows"]],
                         [self.u2.username, self.u1.username, self.u3.username])

    def test_xlsx_export(self):
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "download": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertIn("exam-dashboard-%s.xlsx" % self.contest.id,
                      resp["Content-Disposition"])
        self.assertEqual(resp.content[:2], b"PK")

    def test_only_owner_can_view(self):
        self.client.logout()
        self.create_admin("exam_dash_other", "exam_dash_other_123")
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id})
        self.assertFailed(resp, "Contest does not exist")


class ExamDashboardClassScopeTest(APITestCase):
    """任课老师 / 教学班维度（2026-12-24）：自动推断、老师只读本班、筛选、导出。"""

    def setUp(self):
        self.owner = self.create_admin("dash_owner", "dash_owner_123", login=False)
        self.teacher1 = self.create_admin("dash_t1", "dash_t1_123", login=False)
        self.teacher2 = self.create_admin("dash_t2", "dash_t2_123", login=False)
        self.other_admin = self.create_admin("dash_other", "dash_other_123", login=False)
        self.u1 = self.create_user("dash_s1", "dash_s1_123", login=False)
        self.u2 = self.create_user("dash_s2", "dash_s2_123", login=False)
        self.u3 = self.create_user("dash_s3", "dash_s3_123", login=False)
        self.outsider = self.create_user("dash_out", "dash_out_123", login=False)

        self.contest = Contest.objects.create(
            title="多班级考试看板测试", description="", created_by=self.owner,
            start_time=now() - timedelta(hours=1), end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.OI, password=None, allowed_ip_ranges=[],
            visible=True, real_time_rank=True, is_exam=True,
            exam_users=[self.u1.username, self.u2.username, self.u3.username],
        )
        # 两个教学班：t1 → u1/u2；t2 → u3（自动推断，contest 未显式绑定）
        self.c1 = TeachingClass.objects.create(name="Python1班", teacher=self.teacher1,
                                               term="2026-2027-1")
        self.c1.students.add(self.u1, self.u2)
        self.c2 = TeachingClass.objects.create(name="Python2班", teacher=self.teacher2,
                                               term="2026-2027-1")
        self.c2.students.add(self.u3)

        data = deepcopy(DEFAULT_PROBLEM_DATA)
        data.pop("tags", None)
        data.update({"_id": "EXAMDASH-CLASS-1", "contest": self.contest,
                     "created_by": self.owner, "rule_type": ContestRuleType.OI})
        self.problem = Problem.objects.create(**data)

        start = self.contest.start_time
        self._submit(self.u1, "10.1.1.1", start + timedelta(minutes=1), result=0, score=100)
        self._submit(self.u2, "10.2.2.2", start + timedelta(minutes=2), result=1, score=50)
        self._submit(self.u3, "10.2.2.2", start + timedelta(minutes=3), result=1, score=0)
        self._submit(self.outsider, "10.9.9.9", start + timedelta(minutes=4), result=1, score=100)

        self.owner_pw = "dash_owner_123"
        self.teacher1_pw = "dash_t1_123"
        self.teacher2_pw = "dash_t2_123"
        self.other_pw = "dash_other_123"

    def _submit(self, user, ip, create_time, result, score=0):
        sub = Submission.objects.create(
            contest=self.contest, problem=self.problem, user_id=user.id,
            username=user.username, language="Python3", code="print(1)", result=result,
            ip=ip, statistic_info={"score": score})
        Submission.objects.filter(id=sub.id).update(create_time=create_time)
        return sub

    def _as(self, username, password):
        self.client.logout()
        self.client.login(username=username, password=password)

    def _dashboard(self, **params):
        params.setdefault("contest_id", self.contest.id)
        resp = self.client.get(self.reverse("exam_dashboard_api"), params)
        self.assertSuccess(resp)
        return resp.data["data"]

    def test_owner_sees_classes_and_global_anomalies(self):
        self._as("dash_owner", self.owner_pw)
        data = self._dashboard(limit=50)
        self.assertEqual(data["summary"]["total"], 3)
        self.assertTrue(data["can_manage"])
        self.assertEqual(data["viewer"]["role"], "owner")
        self.assertEqual(data["viewer"]["class_ids"], sorted([self.c1.id, self.c2.id]))
        self.assertEqual(sorted(c["id"] for c in data["classes"]),
                         sorted([self.c1.id, self.c2.id]))
        self.assertTrue(all(c["bound"] is False for c in data["classes"]))
        self.assertEqual(data["unassigned_count"], 0)
        row1 = next(r for r in data["rows"] if r["username"] == self.u1.username)
        self.assertEqual(row1["class_names"], "Python1班")
        self.assertIn(self.teacher1.username, row1["teacher_names"])
        # 跨班同 IP：u2 + u3；名单外提交可见
        self.assertEqual(data["summary"]["shared_ip_pairs"], 1)
        self.assertEqual(data["summary"]["outsider_submissions"], 1)
        shared = data["anomalies"]["shared_ips"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(sorted(u["username"] for u in shared[0]["users"]),
                         sorted([self.u2.username, self.u3.username]))

    def test_owner_filter_by_class_teacher_and_unassigned(self):
        self._as("dash_owner", self.owner_pw)
        data = self._dashboard(limit=50, class_id=self.c1.id)
        self.assertEqual(sorted(r["username"] for r in data["rows"]),
                         sorted([self.u1.username, self.u2.username]))
        self.assertEqual(data["summary"]["total"], 2)
        # 筛选后同 IP / 名单外不在范围内
        self.assertEqual(data["summary"]["shared_ip_pairs"], 0)
        self.assertEqual(data["summary"]["outsider_submissions"], 0)
        self.assertEqual(data["anomalies"]["outsiders"], [])
        self.assertEqual(data["unassigned_count"], 0)
        self.assertEqual(data["filters"]["class_id"], self.c1.id)

        data = self._dashboard(limit=50, teacher_id=self.teacher2.id)
        self.assertEqual([r["username"] for r in data["rows"]], [self.u3.username])
        self.assertEqual(data["summary"]["total"], 1)
        self.assertEqual(data["filters"]["teacher_id"], self.teacher2.id)

        data = self._dashboard(limit=50, class_id="unassigned")
        self.assertEqual(data["summary"]["total"], 0)
        self.assertEqual(data["rows"], [])

        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "class_id": "999999"})
        self.assertFailed(resp, "班级不存在")
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "teacher_id": "999999"})
        self.assertFailed(resp, "任课老师不存在")

    def test_teacher_only_sees_own_class(self):
        self._as("dash_t1", self.teacher1_pw)
        data = self._dashboard(limit=50)
        self.assertEqual(sorted(r["username"] for r in data["rows"]),
                         sorted([self.u1.username, self.u2.username]))
        self.assertEqual(data["summary"]["total"], 2)
        self.assertFalse(data["can_manage"])
        self.assertEqual(data["viewer"]["role"], "teacher")
        self.assertEqual(data["viewer"]["teacher_id"], self.teacher1.id)
        # 只下发自己的班级
        self.assertEqual([c["id"] for c in data["classes"]], [self.c1.id])
        # 别班学生 u3 的同 IP / 名单外提交都不能泄露
        self.assertEqual(data["summary"]["shared_ip_pairs"], 0)
        self.assertEqual(data["summary"]["outsider_submissions"], 0)
        self.assertEqual(data["anomalies"]["outsiders"], [])
        self.assertEqual(data["anomalies"]["shared_ips"], [])
        row2 = next(r for r in data["rows"] if r["username"] == self.u2.username)
        self.assertEqual(row2["shared_ip_with"], [])
        self.assertEqual(row2["class_names"], "Python1班")

        # 指定本班 ok
        data = self._dashboard(limit=50, class_id=self.c1.id)
        self.assertEqual(data["summary"]["total"], 2)
        # 越权查别班/别老师 → 拒绝
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "class_id": self.c2.id})
        self.assertFailed(resp, "无权限查看该班级")
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "teacher_id": self.teacher2.id})
        self.assertFailed(resp, "无权限查看该教师")
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "class_id": "unassigned"})
        self.assertFailed(resp, "无权限查看未分班学生")

    def test_teacher2_and_unrelated_denied(self):
        self._as("dash_t2", self.teacher2_pw)
        data = self._dashboard(limit=50)
        self.assertEqual([r["username"] for r in data["rows"]], [self.u3.username])
        self.assertEqual(data["summary"]["total"], 1)

        self._as("dash_other", self.other_pw)
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id})
        self.assertFailed(resp, "Contest does not exist")

    def test_teacher_export_only_own_class(self):
        import io
        import zipfile
        self._as("dash_t1", self.teacher1_pw)
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id, "download": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content[:2], b"PK")
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        xml = ""
        for name in zf.namelist():
            if name.endswith(".xml"):
                xml += zf.read(name).decode("utf-8", "ignore")
        self.assertIn(self.u1.username, xml)
        self.assertIn(self.u2.username, xml)
        self.assertNotIn(self.u3.username, xml)
        self.assertNotIn(self.outsider.username, xml)

    def test_explicit_binding_overrides_inference(self):
        # 显式绑定到 c2（只包含 u3）：c1 不再关联，u1/u2 算未分班
        self.contest.teaching_classes.add(self.c2)
        self._as("dash_owner", self.owner_pw)
        data = self._dashboard(limit=50)
        self.assertTrue(data["classes_bound"])
        self.assertEqual([c["id"] for c in data["classes"]], [self.c2.id])
        self.assertEqual(data["unassigned_count"], 2)
        self.assertEqual(data["summary"]["total"], 3)
        data = self._dashboard(limit=50, class_id="unassigned")
        self.assertEqual(sorted(r["username"] for r in data["rows"]),
                         sorted([self.u1.username, self.u2.username]))

        # c1 的老师不再有权限（显式绑定里没有 c1）
        self._as("dash_t1", self.teacher1_pw)
        resp = self.client.get(self.reverse("exam_dashboard_api"),
                               {"contest_id": self.contest.id})
        self.assertFailed(resp, "Contest does not exist")
        # c2 的老师仍可看本班
        self._as("dash_t2", self.teacher2_pw)
        data = self._dashboard(limit=50)
        self.assertEqual([r["username"] for r in data["rows"]], [self.u3.username])

    def test_admin_contest_list_teacher_entry(self):
        # 另一场与 t1 班级无关的考试
        other_contest = Contest.objects.create(
            title="无关考试", description="", created_by=self.owner,
            start_time=now() - timedelta(hours=1), end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.OI, password=None, allowed_ip_ranges=[],
            visible=True, real_time_rank=True, is_exam=True,
            exam_users=[self.u3.username],
        )
        self._as("dash_t1", self.teacher1_pw)
        resp = self.client.get(self.reverse("contest_admin_api"), {"limit": 50})
        self.assertSuccess(resp)
        rows = {r["id"]: r for r in resp.data["data"]["results"]}
        self.assertIn(self.contest.id, rows)
        self.assertNotIn(other_contest.id, rows)
        self.assertFalse(rows[self.contest.id]["can_manage"])

        self._as("dash_owner", self.owner_pw)
        resp = self.client.get(self.reverse("contest_admin_api"), {"limit": 50})
        self.assertSuccess(resp)
        rows = {r["id"]: r for r in resp.data["data"]["results"]}
        self.assertIn(self.contest.id, rows)
        self.assertTrue(rows[self.contest.id]["can_manage"])
