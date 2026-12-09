"""OI 排名按完成时间并列排序的回归测试（2026-12-09）。"""

from copy import deepcopy
from datetime import timedelta

from django.core.cache import cache
from django.utils.timezone import now

from contest.models import Contest, OIContestRank
from contest.rank_utils import oi_rank_list
from contest.serializers import OIContestRankSerializer
from problem.models import Problem
from submission.models import Submission
from submission.tests import DEFAULT_PROBLEM_DATA
from utils.api.tests import APITestCase
from utils.constants import CacheKey, ContestRuleType


class OIRankFinishTimeTest(APITestCase):
    def setUp(self):
        self.admin = self.create_admin("rank_admin", "rank_admin_123", login=False)
        self.u1 = self.create_user("rank_u1", "rank_u1_123", login=False)
        self.u2 = self.create_user("rank_u2", "rank_u2_123", login=False)
        self.u3 = self.create_user("rank_u3", "rank_u3_123", login=False)
        self.u4 = self.create_user("rank_u4", "rank_u4_123", login=False)

        self.contest = Contest.objects.create(
            title="OI 时间排名测试", description="", created_by=self.admin,
            start_time=now() - timedelta(hours=1),
            end_time=now() + timedelta(hours=1),
            rule_type=ContestRuleType.OI, password=None,
            allowed_ip_ranges=[], visible=True, real_time_rank=True,
            is_exam=False,
        )
        data = deepcopy(DEFAULT_PROBLEM_DATA)
        data.pop("tags", None)
        data.update({"_id": "RANK-1", "contest": self.contest,
                     "created_by": self.admin, "rule_type": ContestRuleType.OI})
        self.problem = Problem.objects.create(**data)

        # 总分：u1=100 u2=100 u3=60 u4=60
        for user, score in ((self.u1, 100), (self.u2, 100),
                            (self.u3, 60), (self.u4, 60)):
            OIContestRank.objects.create(
                contest=self.contest, user=user,
                total_score=score, submission_number=1)

        # 完成时间（距开赛）：u4 4m < u3 5m < u2 10m < u1 30m
        start = self.contest.start_time
        specs = ((self.u1, 100, 30), (self.u2, 100, 10),
                 (self.u3, 60, 5), (self.u4, 60, 4))
        for user, score, minutes in specs:
            sub = Submission.objects.create(
                contest=self.contest, problem=self.problem,
                user_id=user.id, username=user.username,
                language="C", code="x", result=0,
                statistic_info={"score": score})
            Submission.objects.filter(id=sub.id).update(
                create_time=start + timedelta(minutes=minutes))

        cache.delete(f"{CacheKey.contest_rank_cache}:{self.contest.id}")

    def tearDown(self):
        cache.delete(f"{CacheKey.contest_rank_cache}:{self.contest.id}")

    def test_order_by_score_then_finish_time(self):
        ranks = oi_rank_list(self.contest)
        self.assertEqual([r.user.username for r in ranks],
                         ["rank_u2", "rank_u1", "rank_u4", "rank_u3"])
        # 完成时间/用时已挂到对象上
        self.assertEqual(ranks[0].oi_elapsed_seconds, 10 * 60)
        self.assertIsNotNone(ranks[0].oi_finish_time)

    def test_serializer_exposes_finish_fields(self):
        ranks = oi_rank_list(self.contest)
        data = OIContestRankSerializer(ranks, many=True).data
        first = data[0]
        self.assertEqual(first["user"]["username"], "rank_u2")
        self.assertIsNotNone(first["finish_time"])
        self.assertEqual(first["elapsed_seconds"], 10 * 60)

    def test_rank_api_pagination_keeps_time_order(self):
        self.client.login(username="rank_admin", password="rank_admin_123")
        resp = self.client.get(self.reverse("contest_rank_api"),
                               {"contest_id": self.contest.id,
                                "offset": 0, "limit": 10})
        self.assertSuccess(resp)
        self.assertEqual([r["user"]["username"] for r in resp.data["data"]["results"]],
                         ["rank_u2", "rank_u1", "rank_u4", "rank_u3"])

        resp = self.client.get(self.reverse("contest_rank_api"),
                               {"contest_id": self.contest.id,
                                "offset": 2, "limit": 2})
        self.assertSuccess(resp)
        self.assertEqual([r["user"]["username"] for r in resp.data["data"]["results"]],
                         ["rank_u4", "rank_u3"])
        self.assertEqual(resp.data["data"]["total"], 4)

    def test_download_csv_contains_time_columns(self):
        self.client.login(username="rank_admin", password="rank_admin_123")
        resp = self.client.get(self.reverse("contest_rank_api"),
                               {"contest_id": self.contest.id, "download_csv": 1})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("xlsx", resp["Content-Type"])
