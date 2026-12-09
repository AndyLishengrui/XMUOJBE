"""考试看板（ExamDashboardAPI）升级回归测试（2026-12-09）。

覆盖：提交 IP 聚合（首次/最近/IP 数/IP 变化）、进入 IP 回落（迁移 0018）、
同 IP 提示、名单外提交、状态筛选、IP 搜索、排序、xlsx 导出、权限隔离。
"""

from copy import deepcopy
from datetime import timedelta

from django.utils.timezone import now

from contest.models import Contest, ContestParticipation, OIContestRank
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
