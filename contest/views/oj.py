import io

import dateutil.parser
import pytz
import xlsxwriter
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils.timezone import now
from django.core.cache import cache

from problem.models import Problem
from utils.api import APIView, validate_serializer
from utils.constants import CacheKey, CONTEST_PASSWORD_SESSION_KEY
from utils.shortcuts import datetime2str, check_is_id
from account.models import AdminType, User, UserProfile
from account.models import AdminType
from account.decorators import login_required, check_contest_permission, check_contest_password
from account.exam_lock import exam_user_allowed, contest_exam_eligible

from utils.constants import ContestRuleType, ContestStatus, ContestType
from ..models import (ContestAnnouncement, Contest, OIContestRank, ACMContestRank,
                      ContestParticipation, TeachingClass)
from ..rank_utils import oi_rank_list
from ..serializers import ContestAnnouncementSerializer
from ..serializers import ContestSerializer, ContestPasswordVerifySerializer
from ..serializers import OIContestRankSerializer, ACMContestRankSerializer


# 比赛列表「点表头排序」允许的字段白名单（?ordering=start_time / -start_time …）。
# ⚠️ 必须是白名单：用户输入直接丢给 order_by 等于允许按任意字段（含关联字段）排序。
# 键 == 前端列的 key；不传 ordering 时**完全保持模型默认序**（Contest.Meta.ordering
# = ("-start_time",)），线上老前端不传这个参数，它的结果必须逐字节不变。
CONTEST_ORDERING_FIELDS = {
    "title": "title",
    "start_time": "start_time",
    "end_time": "end_time",
}


class ContestAnnouncementListAPI(APIView):
    @check_contest_permission(check_type="announcements")
    def get(self, request):
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Invalid parameter, contest_id is required")
        data = ContestAnnouncement.objects.select_related("created_by").filter(contest_id=contest_id, visible=True)
        max_id = request.GET.get("max_id")
        if max_id:
            data = data.filter(id__gt=max_id)
        return self.success(ContestAnnouncementSerializer(data, many=True).data)


class ContestAPI(APIView):
    def get(self, request):
        id = request.GET.get("id")
        if not id or not check_is_id(id):
            return self.error("Invalid parameter, id is required")
        try:
            contest = Contest.objects.get(id=id, visible=True)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        if not exam_user_allowed(contest, request.user):
            if not request.user.is_authenticated:
                return self.error("Please login first.")
            return self.error("你不在本场考试名单中")
        # Record entry for authenticated users when contest page is accessed.
        if request.user.is_authenticated:
            can_record = contest.contest_type == ContestType.PUBLIC_CONTEST or request.user.is_contest_admin(contest)
            if not can_record and contest.contest_type == ContestType.PASSWORD_PROTECTED_CONTEST:
                session_pass = request.session.get(CONTEST_PASSWORD_SESSION_KEY, {}).get(contest.id)
                can_record = check_contest_password(session_pass, contest.password)
            if can_record:
                try:
                    ContestParticipation.mark_enter(request.user, contest, ip=request.ip)
                    ContestParticipation.calibrate_once(request.user, contest)
                except Exception:
                    pass
        data = ContestSerializer(contest).data
        data["now"] = datetime2str(now())
        return self.success(data)


class ContestListAPI(APIView):
    def get(self, request):
        contests = Contest.objects.select_related(
            "created_by", "created_by__userprofile").filter(visible=True)
        keyword = request.GET.get("keyword")
        rule_type = request.GET.get("rule_type")
        status = request.GET.get("status")
        owner = request.GET.get("owner")
        category = request.GET.get("category")

        # 2026-12-16 考试特化展示（置顶 + 醒目徽标）：只对「名单内学生 + 所有管理员」生效。
        # - 名单外/匿名：is_exam 比赛从实验列表隐藏（不泄露）；
        # - 命中用户：未结束（未开始/进行中）的考试固定第一行，不受 my/owner/keyword/
        #   status/rule 过滤影响；已结束的考试取消置顶/徽标，回到普通行按原规则过滤。
        is_experiment_view = category != "question_bank"
        pinned_exams, pinned_ids, ineligible_exam_ids = [], set(), set()
        if is_experiment_view:
            cur = now()
            exam_candidates = list(
                Contest.objects.select_related("created_by", "created_by__userprofile")
                .filter(visible=True, is_exam=True, is_question_bank=False)
            )
            for exam in exam_candidates:
                if not contest_exam_eligible(exam, request.user):
                    ineligible_exam_ids.add(exam.id)
                    continue
                if exam.end_time >= cur:
                    pinned_exams.append(exam)
            # 置顶顺序：进行中优先，其次未开始；组内按结束/开始时间升序
            pinned_exams.sort(key=lambda c: (
                0 if c.start_time <= cur <= c.end_time else 1,
                c.end_time if c.start_time <= cur <= c.end_time else c.start_time,
                c.id,
            ))
            pinned_ids = {c.id for c in pinned_exams}
            if ineligible_exam_ids:
                contests = contests.exclude(id__in=ineligible_exam_ids)
            if pinned_ids:
                contests = contests.exclude(id__in=pinned_ids)

        if keyword:
            # 关键词除了标题，也匹配「创建者（任课老师）」的用户名/姓名，
            # 这样学生可以直接在比赛列表的搜索框里输入老师名字筛出自己班的实验，
            # 例如 /contest?keyword=曾鸣
            contests = contests.filter(Q(title__icontains=keyword) |
                                       Q(created_by__username__icontains=keyword) |
                                       Q(created_by__userprofile__real_name__icontains=keyword))
        if owner:
            # 与后台比赛列表同款的「按老师过滤」
            contests = contests.filter(Q(created_by__username__icontains=owner) |
                                       Q(created_by__userprofile__real_name__icontains=owner))
        # 「实验」与「题库」分列表。⚠️ 不传/其它值 → 一律不过滤：
        # 生产上的老前端从不传 category，它拿全量后自己过滤，行为必须逐字节不变。
        if category == "experiment":
            contests = contests.filter(is_question_bank=False)
        elif category == "question_bank":
            contests = contests.filter(is_question_bank=True)
        # 2026-12-09「我的实验」：教学班过滤。只对实验页生效，题库页保持公共。
        # - 老师/管理员：自己创建的 + 挂在自己教学班下的（助教代建）；
        # - 学生：自己教学班关联的实验 + 未指定教学班、但创建者是自己的任课老师的实验。
        my = request.GET.get("my")
        if my == "1" and request.user.is_authenticated and category != "question_bank":
            if request.user.is_admin_role():
                contests = contests.filter(
                    Q(created_by=request.user) | Q(teaching_classes__teacher=request.user)
                ).distinct()
            else:
                contests = contests.filter(
                    Q(teaching_classes__students=request.user) |
                    Q(teaching_classes__isnull=True,
                      created_by__teaching_classes__students=request.user)
                ).distinct()
        if rule_type:
            contests = contests.filter(rule_type=rule_type)
        if status:
            cur = now()
            if status == ContestStatus.CONTEST_NOT_START:
                contests = contests.filter(start_time__gt=cur)
            elif status == ContestStatus.CONTEST_ENDED:
                contests = contests.filter(end_time__lt=cur)
            else:
                contests = contests.filter(start_time__lte=cur, end_time__gte=cur)
        # 表头点击排序（题目 / 开始时间 / 截止时间）。认不出的值一律忽略 ——
        # 前端有个「任课老师」列仍是**前端当前页**排序，它不传这个参数。
        ordering = request.GET.get("ordering")
        if ordering:
            field = CONTEST_ORDERING_FIELDS.get(ordering.lstrip("-"))
            if field:
                # 末尾补 id：时间相同的行之间顺序确定，翻页不会重复/漏行
                contests = contests.order_by(("-" if ordering.startswith("-") else "") + field, "id")
        # 先 eval 成列表再拼置顶 + 手动分页（paginate_data 不支持前缀；比赛数量很小）
        rows = list(contests)
        for c in rows:
            c.exam_for_me = False
        for c in pinned_exams:
            c.exam_for_me = True
        if pinned_ids:
            rows = pinned_exams + rows
        try:
            limit = int(request.GET.get("limit", "10"))
        except (TypeError, ValueError):
            limit = 10
        if limit < 0 or limit > 250:
            limit = 10
        try:
            offset = int(request.GET.get("offset", "0"))
        except (TypeError, ValueError):
            offset = 0
        if offset < 0:
            offset = 0
        data = ContestSerializer(rows[offset:offset + limit], many=True).data
        return self.success({"results": data, "total": len(rows)})


class ContestTeacherListAPI(APIView):
    """比赛列表页「任课老师」下拉的候选项。

    只列**至少有一场可见比赛**的创建者 —— 这样下拉里每一条点下去都有结果，
    不会出现选了某位老师却一场都筛不出来的死选项。category 语义与 ContestListAPI
    完全一致（experiment / question_bank），保证下拉里的人数与列表页当前分类对得上。
    """

    def get(self, request):
        contests = Contest.objects.filter(visible=True)
        category = request.GET.get("category")
        if category == "experiment":
            contests = contests.filter(is_question_bank=False)
        elif category == "question_bank":
            contests = contests.filter(is_question_bank=True)
        # ⚠️ 必须先 order_by() 清掉模型的默认序（Contest.Meta.ordering = ("-start_time",)）：
        #    values()+annotate() 会把默认序的字段**一并塞进 GROUP BY**，于是同一个人
        #    按 start_time 被拆成好几行、count 全是碎的小数字（实测 andy 变成 4 行 x2）。
        rows = (contests
                .order_by()
                .values("created_by__username", "created_by__userprofile__real_name")
                .annotate(count=Count("id")))
        data = []
        for row in rows:
            username = row["created_by__username"]
            real_name = (row["created_by__userprofile__real_name"] or "").strip()
            data.append({
                # 用户名是身份，中文名只用来显示；前端把 username 塞进 ?owner=，
                # 后端 ContestListAPI 的 owner 过滤对两者都做 icontains ⇒ 天然兼容。
                "username": username,
                "real_name": real_name or username,
                "count": row["count"],
            })
        data.sort(key=lambda x: (-x["count"], x["real_name"]))
        return self.success(data)


class ContestMyInfoAPI(APIView):
    """当前用户的任课关系（2026-12-09）。

    前端用它决定「我的实验」的默认档位：
    - 学生有教学班 → 默认 my=1；没有 → 回退显示全部 + 提示；
    - 老师同样返回自己的教学班（可用于后台/提示）。
    """

    @login_required
    def get(self, request):
        classes = (TeachingClass.objects
                   .filter(students=request.user, is_active=True)
                   .select_related("teacher", "teacher__userprofile")
                   .order_by("teacher_id", "name"))
        data = []
        for item in classes:
            try:
                real_name = item.teacher.userprofile.real_name or ""
            except Exception:
                real_name = ""
            data.append({
                "id": item.id,
                "name": item.name,
                "term": item.term or "",
                "teacher": {
                    "username": item.teacher.username,
                    "real_name": real_name or item.teacher.username,
                },
            })
        return self.success({"classes": data, "is_teacher": request.user.is_admin_role()})


class ContestPasswordVerifyAPI(APIView):
    @validate_serializer(ContestPasswordVerifySerializer)
    @login_required
    def post(self, request):
        data = request.data
        try:
            contest = Contest.objects.get(id=data["contest_id"], visible=True, password__isnull=False)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        if not exam_user_allowed(contest, request.user):
            return self.error("你不在本场考试名单中")
        if not check_contest_password(data["password"], contest.password):
            return self.error("Wrong password or password expired")

        # password verify OK.
        if CONTEST_PASSWORD_SESSION_KEY not in request.session:
            request.session[CONTEST_PASSWORD_SESSION_KEY] = {}
        request.session[CONTEST_PASSWORD_SESSION_KEY][contest.id] = data["password"]
        # https://docs.djangoproject.com/en/dev/topics/http/sessions/#when-sessions-are-saved
        request.session.modified = True
        try:
            ContestParticipation.mark_enter(request.user, contest, ip=request.ip)
            ContestParticipation.calibrate_once(request.user, contest)
        except Exception:
            pass
        return self.success(True)


class ContestAccessAPI(APIView):
    @login_required
    def get(self, request):
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error()
        try:
            contest = Contest.objects.get(id=contest_id, visible=True, password__isnull=False)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        if not exam_user_allowed(contest, request.user):
            return self.error("你不在本场考试名单中")
        session_pass = request.session.get(CONTEST_PASSWORD_SESSION_KEY, {}).get(contest.id)
        access = check_contest_password(session_pass, contest.password)
        if access:
            try:
                ContestParticipation.mark_enter(request.user, contest, ip=request.ip)
                ContestParticipation.calibrate_once(request.user, contest)
            except Exception:
                pass
        return self.success({"access": access})


class ContestRankAPI(APIView):
    def get_rank(self):
        if self.contest.rule_type == ContestRuleType.ACM:
            return ACMContestRank.objects.filter(contest=self.contest,
                                                 user__admin_type=AdminType.REGULAR_USER,
                                                 user__is_disabled=False).\
                select_related("user").order_by("-accepted_number", "total_time")
        else:
            # 2026-12-09：OI 同分按完成时间排序（总分↓ → 完成时间↑）
            return oi_rank_list(self.contest)

    def column_string(self, n):
        string = ""
        while n > 0:
            n, remainder = divmod(n - 1, 26)
            string = chr(65 + remainder) + string
        return string

    @check_contest_permission(check_type="ranks")
    def get(self, request):
        download_csv = request.GET.get("download_csv")
        force_refresh = request.GET.get("force_refresh")
        is_contest_admin = request.user.is_authenticated and request.user.is_contest_admin(self.contest)
        if self.contest.rule_type == ContestRuleType.OI:
            serializer = OIContestRankSerializer
        else:
            serializer = ACMContestRankSerializer

        if force_refresh == "1" and is_contest_admin:
            qs = self.get_rank()
        else:
            cache_key = f"{CacheKey.contest_rank_cache}:{self.contest.id}"
            qs = cache.get(cache_key)
            if not qs:
                qs = self.get_rank()
                cache.set(cache_key, qs)

        if download_csv:
            data = serializer(qs, many=True, is_contest_admin=is_contest_admin).data
            contest_problems = Problem.objects.filter(contest=self.contest, visible=True).order_by("_id")
            problem_ids = [item.id for item in contest_problems]

            f = io.BytesIO()
            workbook = xlsxwriter.Workbook(f)
            worksheet = workbook.add_worksheet()
            worksheet.write("A1", "UserID")
            worksheet.write("C1", "学号")
            worksheet.write("D1", "姓名")
            worksheet.write("B1", "班级") 
            if self.contest.rule_type == ContestRuleType.OI:
                worksheet.write("E1", "总分")
                worksheet.write("F1", "完成时间(CST)")
                worksheet.write("G1", "用时(分钟)")
                for item in range(contest_problems.count()):
                    worksheet.write(self.column_string(8 + item) + "1", f"{contest_problems[item].title}")
                cst = pytz.timezone("Asia/Shanghai")
                for index, item in enumerate(data):
                    worksheet.write_string(index + 1, 0, str(item["user"]["id"]))
                    worksheet.write_string(index + 1, 2, item["user"]["username"])
                    worksheet.write_string(index + 1, 3, item["user"]["real_name"] or "")
                    usera = User.objects.get(id=item["user"]["id"])
                    user = UserProfile.objects.get(user=usera)
                    worksheet.write_string(index + 1, 1, user.school or "")
                    worksheet.write_string(index + 1, 4, str(item["total_score"]))
                    finish_time = item.get("finish_time")
                    if finish_time:
                        finish_str = dateutil.parser.parse(finish_time).astimezone(cst).strftime("%Y-%m-%d %H:%M:%S")
                    else:
                        finish_str = ""
                    elapsed = item.get("elapsed_seconds")
                    elapsed_str = "%.1f" % (float(elapsed) / 60.0) if elapsed is not None else ""
                    worksheet.write_string(index + 1, 5, finish_str)
                    worksheet.write_string(index + 1, 6, elapsed_str)
                    for k, v in item["submission_info"].items():
                        worksheet.write_string(index + 1, 7 + problem_ids.index(int(k)), str(v))
            else:
                worksheet.write("D1", "AC")
                worksheet.write("E1", "Total Submission")
                worksheet.write("F1", "Total Time")
                for item in range(contest_problems.count()):
                    worksheet.write(self.column_string(7 + item) + "1", f"{contest_problems[item].title}")

                for index, item in enumerate(data):
                    worksheet.write_string(index + 1, 0, str(item["user"]["id"]))
                    worksheet.write_string(index + 1, 1, item["user"]["username"])
                    worksheet.write_string(index + 1, 2, item["user"]["real_name"] or "")
                    worksheet.write_string(index + 1, 3, str(item["accepted_number"]))
                    worksheet.write_string(index + 1, 4, str(item["submission_number"]))
                    worksheet.write_string(index + 1, 5, str(item["total_time"]))
                    for k, v in item["submission_info"].items():
                        worksheet.write_string(index + 1, 6 + problem_ids.index(int(k)), str(v["is_ac"]))

            workbook.close()
            f.seek(0)
            response = HttpResponse(f.read())
            response["Content-Disposition"] = f"attachment; filename=content-{self.contest.id}-rank.xlsx"
            response["Content-Type"] = "application/xlsx"
            return response

        page_qs = self.paginate_data(request, qs)
        page_qs["results"] = serializer(page_qs["results"], many=True, is_contest_admin=is_contest_admin).data
        return self.success(page_qs)
