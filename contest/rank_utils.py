"""OI 排名的时间并列排序（2026-12-09）。

OI 总分相同的人很多（尤其满分），原先只按 -total_score 排，顺序由数据库行序决定，
没有区分度。这里用「完成时间」做第一并列键：

    完成时间 = 按提交时间回放，该生累计最高分**首次达到最终总分**的时刻。

- 满分学生 = 最后一题首次 AC / 首次拿到满分的时刻；
- 有部分分的学生同样适用（累计分数首次到最终分）；
- 之后的失败/重复提交不影响完成时间；
- 最终总分取自 oi_contest_rank（判题/重判后的当前值）。

排序：总分↓ → 完成时间↑（无完成时间排后）→ 提交次数↑ → user_id↑。
"""

from account.models import AdminType
from submission.models import Submission

from .models import OIContestRank


class OIRankList(list):
    """给 paginate_data 用：list 有切片，但没有 count()。"""

    def count(self, *args):
        if args:  # 保留 list.count(value) 语义
            return super(OIRankList, self).count(*args)
        return len(self)


def compute_oi_finish_times(contest):
    """返回 {user_id: (finish_time, elapsed_seconds)}。"""
    finals = {uid: float(score or 0) for uid, score in
              OIContestRank.objects.filter(contest=contest)
              .values_list("user_id", "total_score")}
    if not finals:
        return {}

    best = {uid: {} for uid in finals}
    done = {}
    rows = (Submission.objects
            .filter(contest=contest, user_id__in=finals.keys())
            .order_by("user_id", "create_time", "id")
            .values_list("user_id", "problem_id", "create_time", "statistic_info"))
    for uid, problem_id, create_time, statistic_info in rows.iterator():
        if uid in done:
            continue
        try:
            score = float((statistic_info or {}).get("score", 0) or 0)
        except (TypeError, ValueError):
            score = 0.0
        per_problem = best[uid]
        if score > per_problem.get(problem_id, 0):
            per_problem[problem_id] = score
        if finals[uid] > 0 and sum(per_problem.values()) >= finals[uid]:
            done[uid] = create_time

    result = {}
    for uid, finish_time in done.items():
        elapsed = max(0.0, (finish_time - contest.start_time).total_seconds())
        result[uid] = (finish_time, elapsed)
    return result


def oi_rank_list(contest):
    """OIContestRank 列表，已按「总分↓ → 完成时间↑」排好，并挂上完成时间属性。"""
    ranks = list(OIContestRank.objects.filter(
        contest=contest,
        user__admin_type=AdminType.REGULAR_USER,
        user__is_disabled=False,
    ).select_related("user"))
    finish = compute_oi_finish_times(contest)

    for rank in ranks:
        f = finish.get(rank.user_id)
        rank.oi_finish_time = f[0] if f else None
        rank.oi_elapsed_seconds = f[1] if f else None

    def sort_key(rank):
        f = finish.get(rank.user_id)
        return (
            -int(rank.total_score or 0),
            0 if f else 1,          # 有完成时间的排前面
            f[1] if f else 0.0,     # 完成得早的排前面
            int(rank.submission_number or 0),
            rank.user_id,
        )

    ranks.sort(key=sort_key)
    return OIRankList(ranks)
