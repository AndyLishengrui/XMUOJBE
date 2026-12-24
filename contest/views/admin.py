import copy
import io
import logging
import os
import zipfile
from ipaddress import ip_network

import dateutil.parser
import pytz
import xlsxwriter
from django.db import OperationalError, ProgrammingError, connection, transaction
from django.db.models import Count, Q, Max, Min
from django.http import FileResponse, HttpResponse
from django.utils.timezone import now

from account.decorators import check_contest_permission, ensure_created_by
from account.exam_lock import ACTIVE_EXAM_CACHE_KEY, CONTENT_BLACKOUT_CACHE_KEY
from account.models import AdminType, User
from submission.models import Submission, JudgeStatus
from utils.api import APIView, validate_serializer
from utils.cache import cache
from utils.constants import CacheKey, ContestRuleType, ContestStatus
from utils.shortcuts import rand_str
from utils.tasks import delete_files
from .. import exam_password as exam_pw
from ..exam_classes import (dashboard_access, get_exam_classes, parse_roster,
                            teacher_exam_contest_ids)
from ..models import (Contest, ContestAnnouncement, ACMContestRank, OIContestRank,
                      ContestParticipation, ContestExamPasswordPolicy,
                      ExamPasswordBatch)
from ..rank_utils import compute_oi_finish_times
from ..serializers import (ContestAnnouncementSerializer, ContestAdminSerializer,
                           CreateConetestSeriaizer, CreateContestAnnouncementSerializer,
                           EditConetestSeriaizer, EditContestAnnouncementSerializer,
                           ACMContesHelperSerializer, )

logger = logging.getLogger(__name__)


# 后台比赛列表「点表头排序」允许的字段白名单（?ordering=start_time / -start_time …）。
# 键 == 前端传的排序键；值 == 实际 order_by 的字段序列（owner 先按中文名、再按用户名）。
# ⚠️ 不在白名单里的值一律忽略 —— 绝不能把用户输入直接丢给 order_by。
ADMIN_CONTEST_ORDERING_FIELDS = {
    "id": ("id",),
    "title": ("title",),
    "owner": ("created_by__userprofile__real_name", "created_by__username"),
    "start_time": ("start_time",),
    "end_time": ("end_time",),
    "create_time": ("create_time",),
}


class ContestAPI(APIView):
    @staticmethod
    def _check_exam_users(data, request, contest=None):
        """考试名单只认学号/用户名；必须真实存在，防止姓名/表头混进来后静默不生效。

        同时校验考试发布规则（2026-12-09）：
        - 「全站锁定」exam_global 只有超级管理员能设/改；
        - is_exam 且 visible 时，名单不能为空（除非开了全站锁定）——
          空名单不再隐式锁全站，也不能在没名单的情况下对外发布考试。
        """
        if "exam_users" in data:
            cleaned = sorted({str(u).strip() for u in (data.get("exam_users") or []) if str(u).strip()})
            data["exam_users"] = cleaned
        else:
            cleaned = [str(u).strip() for u in ((contest.exam_users if contest else []) or [])
                       if str(u).strip()]

        # 有效值：PUT 允许缺省（沿用原值）
        is_exam = data.get("is_exam", contest.is_exam if contest else False)
        visible = data.get("visible", contest.visible if contest else True)
        old_global = bool(contest.exam_global) if contest else False
        exam_global = bool(data.get("exam_global", old_global))

        if exam_global != old_global and not request.user.is_super_admin():
            return "只有超级管理员可以修改「全站锁定」"
        if exam_global and not is_exam:
            return "「全站锁定」只能用于考试场（请先打开考试模式）"
        if is_exam and visible and not exam_global and not cleaned:
            return ("考试名单不能为空：请先填写考生名单，"
                    "或由超级管理员开启「全站锁定」后再发布。")

        if not is_exam or not cleaned:
            return None
        existing = set(User.objects.filter(username__in=cleaned).values_list("username", flat=True))
        unknown = [u for u in cleaned if u not in existing]
        if unknown:
            return "考试名单中不存在这些学号/用户名：" + "、".join(unknown)
        return None

    @validate_serializer(CreateConetestSeriaizer)
    def post(self, request):
        data = request.data
        data["start_time"] = dateutil.parser.parse(data["start_time"])
        data["end_time"] = dateutil.parser.parse(data["end_time"])
        data["created_by"] = request.user
        if data["end_time"] <= data["start_time"]:
            return self.error("Start time must occur earlier than end time")
        if data.get("password") and data["password"] == "":
            data["password"] = None
        for ip_range in data["allowed_ip_ranges"]:
            try:
                ip_network(ip_range, strict=False)
            except ValueError:
                return self.error(f"{ip_range} is not a valid cidr network")
        err = self._check_exam_users(data, request)
        if err:
            return self.error(err)
        contest = Contest.objects.create(**data)
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)
        return self.success(ContestAdminSerializer(contest).data)

    @validate_serializer(EditConetestSeriaizer)
    def put(self, request):
        data = request.data
        try:
            contest = Contest.objects.get(id=data.pop("id"))
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        data["start_time"] = dateutil.parser.parse(data["start_time"])
        data["end_time"] = dateutil.parser.parse(data["end_time"])
        if data["end_time"] <= data["start_time"]:
            return self.error("Start time must occur earlier than end time")
        if not data["password"]:
            data["password"] = None
        for ip_range in data["allowed_ip_ranges"]:
            try:
                ip_network(ip_range, strict=False)
            except ValueError:
                return self.error(f"{ip_range} is not a valid cidr network")
        err = self._check_exam_users(data, request, contest)
        if err:
            return self.error(err)
        if not contest.real_time_rank and data.get("real_time_rank"):
            cache_key = f"{CacheKey.contest_rank_cache}:{contest.id}"
            cache.delete(cache_key)

        for k, v in data.items():
            setattr(contest, k, v)
        contest.save()
        cache.delete(ACTIVE_EXAM_CACHE_KEY)
        cache.delete(CONTENT_BLACKOUT_CACHE_KEY)
        # 老师关掉考试模式 / 取消可见 / 把 end_time 改到过去 → 立即还原考试密码
        try:
            exam_pw.restore_if_window_closed(contest, actor=request.user,
                                             reason="contest_edit")
        except Exception:
            logger.exception("exam_password restore on contest edit failed contest=%s",
                             contest.id)
        return self.success(ContestAdminSerializer(contest).data)

    def get(self, request):
        contest_id = request.GET.get("id")
        if contest_id:
            try:
                contest = Contest.objects.get(id=contest_id)
                ensure_created_by(contest, request.user)
                return self.success(ContestAdminSerializer(contest).data)
            except Contest.DoesNotExist:
                return self.error("Contest does not exist")

        contests = Contest.objects.select_related(
            'created_by', 'created_by__userprofile').all().order_by("-create_time")
        if request.user.is_admin():
            # 任课老师：除了自己创建的，还能看到「我教的班级」的考试（只读看板入口）
            teacher_ids = teacher_exam_contest_ids(request.user)
            if teacher_ids:
                contests = contests.filter(
                    Q(created_by=request.user) | Q(id__in=teacher_ids)).distinct()
            else:
                contests = contests.filter(created_by=request.user)

        keyword = request.GET.get("keyword")
        if keyword:
            contests = contests.filter(title__icontains=keyword)
        owner = request.GET.get("owner")
        if owner:
            # 与公开列表同款：用户名或中文姓名都能筛。下拉传的是 username，
            # 但老链接/手输中文名（2026-09-22 那版分享格式）也必须能用。
            contests = contests.filter(Q(created_by__username__icontains=owner) |
                                       Q(created_by__userprofile__real_name__icontains=owner))
        rule_type = request.GET.get("rule_type")
        if rule_type in (ContestRuleType.ACM, ContestRuleType.OI):
            contests = contests.filter(rule_type=rule_type)
        status = request.GET.get("status")
        if status:
            # 与公开 ContestListAPI 完全一致的语义；非法值自然落入「不过滤」。
            cur = now()
            if status == ContestStatus.CONTEST_NOT_START:
                contests = contests.filter(start_time__gt=cur)
            elif status == ContestStatus.CONTEST_ENDED:
                contests = contests.filter(end_time__lt=cur)
            elif status == ContestStatus.CONTEST_UNDERWAY:
                contests = contests.filter(start_time__lte=cur, end_time__gte=cur)
        # 表头点击排序。认不出的值一律忽略（保持默认 -create_time）。
        ordering = request.GET.get("ordering")
        if ordering:
            fields = ADMIN_CONTEST_ORDERING_FIELDS.get(ordering.lstrip("-"))
            if fields:
                desc = ordering.startswith("-")
                # 末尾补 id：时间/姓名相同的行之间顺序确定，翻页不会重复或漏行。
                contests = contests.order_by(
                    *[("-" if desc else "") + field for field in fields], "id")
        data = self.paginate_data(request, contests, ContestAdminSerializer)
        page_ids = [row["id"] for row in data["results"]]
        owner_map = dict(Contest.objects.filter(id__in=page_ids)
                         .values_list("id", "created_by_id"))
        for row in data["results"]:
            # 前端据此隐藏「编辑/删除/下载」等管理按钮（任课老师只读看板）
            row["can_manage"] = bool(
                request.user.is_super_admin()
                or owner_map.get(row["id"]) == request.user.id)
        return self.success(data)

    def delete(self, request):
        contest_id = request.GET.get("id")
        if not contest_id:
            return self.error("Parameter error")

        hard_delete = request.GET.get("hard") == "1"

        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        cache_key = f"{CacheKey.contest_rank_cache}:{contest.id}"

        if hard_delete:
            # 硬删除会级联删掉备份表；先把生效中的考试密码还原，避免学生密码被永久留在考试密码上
            if exam_pw.active_batch(contest):
                try:
                    exam_pw.restore(contest, actor=request.user, reason="contest_delete")
                except Exception:
                    logger.exception("exam_password restore before delete failed contest=%s",
                                     contest.id)
            # Running contest data is still being mutated by submissions and rank updates.
            if contest.status == ContestStatus.CONTEST_UNDERWAY:
                return self.error("Running contest cannot be hard deleted")
            try:
                deleted_rows, _ = contest.delete()
            except OperationalError:
                # PostgreSQL submission table can be physically corrupted on disk in some deployments.
                # Fallback to a SQL cleanup path that does not touch submission table.
                try:
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL session_replication_role = replica")
                            cursor.execute(
                                "DELETE FROM problem_tags "
                                "WHERE problem_id IN (SELECT id FROM problem WHERE contest_id = %s)",
                                [contest.id]
                            )
                            cursor.execute("DELETE FROM acm_contest_rank WHERE contest_id = %s", [contest.id])
                            cursor.execute("DELETE FROM oi_contest_rank WHERE contest_id = %s", [contest.id])
                            cursor.execute("DELETE FROM contest_announcement WHERE contest_id = %s", [contest.id])
                            cursor.execute("DELETE FROM problem WHERE contest_id = %s", [contest.id])
                            cursor.execute("DELETE FROM contest WHERE id = %s", [contest.id])
                            deleted_rows = cursor.rowcount
                except (OperationalError, ProgrammingError):
                    return self.error("Database storage is inconsistent (submission table corrupted). Contact DBA and repair PostgreSQL before hard delete.")
            cache.delete(cache_key)
            return self.success({"id": int(contest_id), "mode": "hard", "deleted_rows": deleted_rows})

        if contest.visible:
            contest.visible = False
            contest.save(update_fields=["visible"])
        try:
            exam_pw.restore_if_window_closed(contest, actor=request.user,
                                             reason="contest_delete")
        except Exception:
            logger.exception("exam_password restore on delete failed contest=%s", contest.id)
        cache.delete(cache_key)
        return self.success({"id": contest.id, "mode": "soft", "visible": contest.visible})


class ExamDashboardAPI(APIView):
    """考试看板：按名单显示 IP / 进入 / 提交 / AC / 总分 / 最后活动。

    2026-12-09 升级（参考 py-exam Monitor）：
    - IP：提交里记录的真实客户端 IP（X-Real-IP）+ 进入考试时记录的 IP（迁移 0018 起）；
      下发首次/最近 IP、去重 IP 列表、IP 变化标记；
    - 同 IP 检测：名单内多名考生共用 IP → 「疑似同网络」，只提示不下结论；
    - 名单外提交：复核考试期间不在名单里的账号也提交过的情况（v1.1 前存在）；
    - 状态筛选 / 白名单排序 / IP 搜索 / xlsx 导出（CST）。

    2026-12-24 升级：任课老师 / 教学班维度 + 老师只读本班
    - 班级归属见 contest/exam_classes.py（显式绑定优先，否则按名单 ∩ 教学班自动推断）；
    - 比赛创建者/超管：全部学生，可按 class_id / teacher_id 筛选，可管理；
    - 关联班级的任课老师：只读，仅本班学生；统计/同 IP/分页/导出都按可见范围计算；
    - 同 IP 只在可见范围内配对，不泄露别班学生；名单外提交仅创建者/超管（未筛选时）可见。
    """

    STATUS_LABELS = {
        "not_started": "未进入",
        "entered": "已进入未提交",
        "submitted": "已提交",
    }

    @staticmethod
    def _iso(value):
        return value.isoformat() if value else None

    def _export_xlsx(self, contest, rows, summary, anomalies, outsiders):
        cst = pytz.timezone("Asia/Shanghai")

        def cst_str(value):
            if not value:
                return ""
            return value.astimezone(cst).strftime("%Y-%m-%d %H:%M:%S")

        out = io.BytesIO()
        workbook = xlsxwriter.Workbook(out)
        bold = workbook.add_format({"bold": True})
        sheet = workbook.add_worksheet("考试看板")
        headers = ["学号", "姓名", "班级", "任课老师", "状态", "首次 IP", "最近 IP", "IP 数",
                   "同 IP 考生", "进入次数", "提交数", "AC 数", "总分",
                   "完成时间(CST)", "用时(分钟)",
                   "首次进入(CST)", "最近进入(CST)", "首次提交(CST)", "最近提交(CST)", "最后活动(CST)"]
        for col, title in enumerate(headers):
            sheet.write(0, col, title, bold)
        for index, row in enumerate(rows, start=1):
            shared = "；".join("%s %s" % (s["username"], s["real_name"] or "")
                               for s in row["shared_ip_with"])
            values = [
                row["username"], row["real_name"] or "",
                row.get("class_names") or "未分班", row.get("teacher_names") or "",
                self.STATUS_LABELS.get(row["status"], row["status"]),
                row["first_ip"] or "", row["last_ip"] or "",
                row["distinct_ip_count"], shared, row["enter_count"],
                row["submission_count"], row["accepted_count"], row["total_score"],
                cst_str(row["finish_time"]),
                round(float(row["elapsed_seconds"]) / 60.0, 1) if row["elapsed_seconds"] is not None else "",
                cst_str(row["first_enter_time"]), cst_str(row["last_enter_time"]),
                cst_str(row["first_submit_time"]), cst_str(row["last_submit_time"]),
                cst_str(row["last_activity"]),
            ]
            for col, value in enumerate(values):
                sheet.write(index, col, value)
        sheet.set_column(0, 0, 18)
        sheet.set_column(1, 1, 12)
        sheet.set_column(2, 2, 18)
        sheet.set_column(3, 3, 14)
        sheet.set_column(4, 4, 14)
        sheet.set_column(5, 6, 18)
        sheet.set_column(8, 8, 36)
        sheet.set_column(13, 19, 20)

        detail = workbook.add_worksheet("异常汇总")
        line = 0

        def section(title):
            nonlocal line
            detail.write(line, 0, title, bold)
            line += 1

        section("汇总")
        for key, label in (("total", "名单人数"), ("entered", "已进入"),
                           ("submitted", "已提交"), ("unsubmitted", "未提交"),
                           ("ac_users", "有 AC"), ("avg_score", "平均总分"),
                           ("ip_changed", "IP 变化"), ("shared_ip_pairs", "同 IP 对"),
                           ("outsider_submissions", "名单外提交")):
            detail.write(line, 0, label)
            detail.write(line, 1, summary.get(key, 0))
            line += 1

        line += 1
        section("IP 变化")
        for item in anomalies["ip_changed"]:
            detail.write(line, 0, item["username"])
            detail.write(line, 1, item["real_name"] or "")
            detail.write(line, 2, " → ".join(item["ip_list"]))
            line += 1
        if not anomalies["ip_changed"]:
            detail.write(line, 0, "无")
            line += 1

        line += 1
        section("同 IP 考生（疑似同网络，仅供参考）")
        for item in anomalies["shared_ips"]:
            detail.write(line, 0, item["ip"])
            detail.write(line, 1, "；".join(
                "%s %s(%d 次提交)" % (u["username"], u["real_name"] or "", u["submission_count"])
                for u in item["users"]))
            line += 1
        if not anomalies["shared_ips"]:
            detail.write(line, 0, "无")
            line += 1

        line += 1
        section("名单外提交")
        for item in outsiders:
            detail.write(line, 0, item["username"])
            detail.write(line, 1, item["real_name"] or "")
            detail.write(line, 2, item["submission_count"])
            detail.write(line, 3, cst_str(item["_first"]))
            detail.write(line, 4, cst_str(item["_last"]))
            line += 1
        if not outsiders:
            detail.write(line, 0, "无")

        workbook.close()
        response = HttpResponse(
            out.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = \
            "attachment; filename=exam-dashboard-%s.xlsx" % contest.id
        return response

    def _viewer_payload(self, request, access):
        user = request.user
        try:
            real_name = user.userprofile.real_name or ""
        except Exception:
            real_name = ""
        return {
            "role": access["role"],
            "can_manage": access["can_manage"],
            "user_id": user.id,
            "username": user.username,
            "real_name": real_name,
            "teacher_id": access.get("teacher_id"),
            "class_ids": access["class_ids"],
        }

    def _empty_payload(self, contest, viewer, classes, filters, can_manage):
        entered = ContestParticipation.objects.filter(contest=contest).count()
        submitted = Submission.objects.filter(contest=contest).values("user_id").distinct().count()
        return {
            "contest": {"id": contest.id, "title": contest.title, "is_exam": contest.is_exam},
            "exam_global": bool(contest.exam_global),
            "roster_configured": False,
            "roster_count": 0,
            "unknown": [],
            "summary": {"total": 0, "entered": entered, "not_entered": 0,
                        "submitted": submitted, "unsubmitted": 0,
                        "ac_users": 0, "avg_score": 0,
                        "ip_changed": 0, "shared_ip_pairs": 0,
                        "outsider_submissions": submitted if can_manage else 0},
            "anomalies": {"ip_changed": [], "shared_ips": [], "outsiders": []},
            "rows": [], "total": 0, "page": 1, "limit": 50,
            "viewer": viewer,
            "classes": classes,
            "can_manage": can_manage,
            "unassigned_count": 0,
            "filters": filters,
        }

    def get(self, request):
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Parameter error, contest_id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        roster = parse_roster(contest)
        classes, user_classes, classes_bound = get_exam_classes(contest, roster)
        access = dashboard_access(contest, request.user, classes)
        if access is None:
            return self.error("Contest does not exist")

        role = access["role"]
        can_manage = access["can_manage"]
        allowed_class_ids = set(access["class_ids"])
        visible_classes = classes if role == "owner" else [
            c for c in classes if c["id"] in allowed_class_ids]
        viewer = self._viewer_payload(request, access)

        # ── 筛选参数校验（后端强制，防止越权查别班） ──────────────────
        class_filter = (request.GET.get("class_id") or "").strip()
        teacher_filter = (request.GET.get("teacher_id") or "").strip()
        selected_class_id = None
        selected_teacher_id = None
        selected_class_ids = None
        unassigned_mode = False
        owner_filter_active = False

        if role == "owner":
            all_class_ids = {c["id"] for c in classes}
            if class_filter:
                if class_filter in ("unassigned", "none"):
                    unassigned_mode = True
                else:
                    try:
                        cid = int(class_filter)
                    except (TypeError, ValueError):
                        return self.error("班级不存在")
                    if cid not in all_class_ids:
                        return self.error("班级不存在")
                    selected_class_id = cid
                    selected_class_ids = {cid}
            if teacher_filter:
                try:
                    tid = int(teacher_filter)
                except (TypeError, ValueError):
                    return self.error("任课老师不存在")
                t_ids = {c["id"] for c in classes if c["teacher_id"] == tid}
                if not t_ids:
                    return self.error("任课老师不存在")
                selected_teacher_id = tid
                selected_class_ids = t_ids if selected_class_ids is None \
                    else (selected_class_ids & t_ids)
            owner_filter_active = bool(class_filter or teacher_filter)
            if unassigned_mode and selected_class_ids is not None:
                selected_class_ids = set()
        else:
            selected_teacher_id = request.user.id
            if teacher_filter and teacher_filter != str(request.user.id):
                return self.error("无权限查看该教师")
            if class_filter:
                if class_filter in ("unassigned", "none"):
                    return self.error("无权限查看未分班学生")
                try:
                    cid = int(class_filter)
                except (TypeError, ValueError):
                    return self.error("无权限查看该班级")
                if cid not in allowed_class_ids:
                    return self.error("无权限查看该班级")
                selected_class_id = cid
                selected_class_ids = {cid}
            else:
                selected_class_ids = set(allowed_class_ids)

        filters = {
            "class_id": "unassigned" if unassigned_mode else selected_class_id,
            "teacher_id": selected_teacher_id,
        }

        if not roster:
            return self.success(self._empty_payload(
                contest, viewer, visible_classes, filters, can_manage))

        users = list(User.objects.filter(username__in=roster)
                     .select_related("userprofile").order_by("username"))
        known_names = {u.username for u in users}
        unknown = [u for u in roster if u not in known_names]
        user_ids = [u.id for u in users]

        parts = {
            p["user_id"]: p for p in ContestParticipation.objects.filter(
                contest=contest, user_id__in=user_ids
            ).values("user_id", "first_ip", "last_ip", "first_enter_time", "last_enter_time",
                     "enter_count", "has_submission", "submission_number",
                     "accepted_number", "total_score")
        }

        # 每条提交的 IP / 时间 / 结果一次性取出，按 user 聚合（避免 N+1）。
        by_user = {}
        for user_id, ip, create_time, result in (
                Submission.objects.filter(contest=contest, user_id__in=user_ids)
                .order_by("user_id", "create_time", "id")
                .values_list("user_id", "ip", "create_time", "result")):
            info = by_user.setdefault(user_id, {
                "ips": [], "first_ip": None, "first_time": None,
                "last_ip": None, "last_time": None, "count": 0, "accepted": 0,
            })
            info["count"] += 1
            if result == JudgeStatus.ACCEPTED:
                info["accepted"] += 1
            ip = (ip or "").strip()
            if ip and ip not in info["ips"]:
                info["ips"].append(ip)
            if create_time:
                if info["first_time"] is None or create_time < info["first_time"]:
                    info["first_time"], info["first_ip"] = create_time, ip
                if info["last_time"] is None or create_time >= info["last_time"]:
                    info["last_time"], info["last_ip"] = create_time, ip

        if contest.rule_type == ContestRuleType.OI:
            rank_model = OIContestRank
            rank_fields = ("user_id", "total_score", "submission_number")
        else:
            rank_model = ACMContestRank
            rank_fields = ("user_id", "accepted_number", "submission_number")
        ranks = {
            r["user_id"]: r for r in rank_model.objects.filter(
                contest=contest, user_id__in=user_ids
            ).values(*rank_fields)
        }
        # OI「按总分」与排名页同一套并列规则：总分↓ → 完成时间↑ → 提交次数↑ → user_id↑。
        # 完成时间 = 累计最高分首次达到最终总分的时刻（见 rank_utils.compute_oi_finish_times）。
        is_oi = contest.rule_type == ContestRuleType.OI
        finish_info = compute_oi_finish_times(contest) if is_oi else {}

        class_by_id = {c["id"]: c for c in classes}
        all_rows = []
        for u in users:
            part = parts.get(u.id)
            sub = by_user.get(u.id)
            rank = ranks.get(u.id)
            sub_cnt = sub["count"] if sub else 0
            ac_cnt = sub["accepted"] if sub else 0

            ip_list = list(sub["ips"]) if sub else []
            for ip in ((part or {}).get("first_ip"), (part or {}).get("last_ip")):
                ip = (ip or "").strip()
                if ip and ip not in ip_list:
                    ip_list.append(ip)

            first_candidates, last_candidates = [], []
            if sub and sub["first_time"] and sub["first_ip"]:
                first_candidates.append((sub["first_time"], sub["first_ip"]))
            if sub and sub["last_time"] and sub["last_ip"]:
                last_candidates.append((sub["last_time"], sub["last_ip"]))
            if part and part["first_ip"] and part["first_enter_time"]:
                first_candidates.append((part["first_enter_time"], part["first_ip"]))
            if part and part["last_ip"] and part["last_enter_time"]:
                last_candidates.append((part["last_enter_time"], part["last_ip"]))
            first_ip = min(first_candidates)[1] if first_candidates else None
            last_ip = max(last_candidates)[1] if last_candidates else None

            if sub_cnt:
                status = "submitted"
            elif part:
                status = "entered"
            else:
                status = "not_started"

            last_times = []
            if sub and sub["last_time"]:
                last_times.append(sub["last_time"])
            if part and part["last_enter_time"]:
                last_times.append(part["last_enter_time"])
            last_activity = max(last_times) if last_times else None

            if rank is not None and "total_score" in rank:
                total_score = rank["total_score"] or 0
            elif part:
                total_score = part["total_score"] or 0
            else:
                total_score = 0

            try:
                real_name = u.userprofile.real_name or ""
            except Exception:
                real_name = ""

            finish = finish_info.get(u.id) if is_oi else None

            row_class_ids = user_classes.get(u.username, [])
            row_class_objs = [class_by_id[cid] for cid in row_class_ids
                              if cid in class_by_id]
            all_rows.append({
                "user_id": u.id,
                "username": u.username,
                "real_name": real_name,
                "classes": [{
                    "id": c["id"],
                    "name": c["name"],
                    "teacher_id": c["teacher_id"],
                    "teacher_username": c["teacher_username"],
                    "teacher_real_name": c["teacher_real_name"],
                } for c in row_class_objs],
                "class_names": "；".join(c["name"] for c in row_class_objs),
                "teacher_names": "；".join(
                    c["teacher_real_name"] or c["teacher_username"] for c in row_class_objs),
                "status": status,
                "first_ip": first_ip,
                "last_ip": last_ip,
                "ip_list": ip_list,
                "distinct_ip_count": len(ip_list),
                "ip_changed": len(ip_list) > 1,
                "shared_ip_with": [],
                "enter_count": part["enter_count"] if part else 0,
                "first_enter_time": part["first_enter_time"] if part else None,
                "last_enter_time": part["last_enter_time"] if part else None,
                "submission_count": sub_cnt,
                "accepted_count": ac_cnt,
                "total_score": total_score,
                "finish_time": finish[0] if finish else None,
                "elapsed_seconds": finish[1] if finish else None,
                "first_submit_time": sub["first_time"] if sub else None,
                "last_submit_time": sub["last_time"] if sub else None,
                "last_activity": last_activity,
            })

        # ── 按班级/老师权限裁剪（所有统计、同 IP、导出都只在可见范围内） ──
        def row_in_scope(row):
            row_cids = user_classes.get(row["username"], [])
            if role == "teacher":
                return any(cid in selected_class_ids for cid in row_cids)
            if unassigned_mode:
                return not row_cids
            if selected_class_ids is not None:
                return any(cid in selected_class_ids for cid in row_cids)
            return True

        scoped_rows = [r for r in all_rows if row_in_scope(r)]

        # 同 IP：IP → 可见范围内使用它的考生。只提示「疑似同网络」，不作作弊结论。
        ip_users = {}
        for row in scoped_rows:
            for ip in row["ip_list"]:
                ip_users.setdefault(ip, []).append(row)
        pairs = set()
        for ip, rows in ip_users.items():
            usernames = sorted({r["username"] for r in rows})
            for i in range(len(usernames)):
                for j in range(i + 1, len(usernames)):
                    pairs.add((usernames[i], usernames[j]))
        for row in scoped_rows:
            seen, shared = set(), []
            for ip in row["ip_list"]:
                for other in ip_users[ip]:
                    if other["username"] == row["username"] or other["username"] in seen:
                        continue
                    seen.add(other["username"])
                    shared.append({
                        "username": other["username"],
                        "real_name": other["real_name"],
                        "ip": ip,
                        "submission_count": other["submission_count"],
                    })
            row["shared_ip_with"] = shared[:5]

        # 名单外提交（v1.1 起已禁止名单外进入，这里用于复核历史场次）。
        # 仅创建者/超管在「全部」视图可见；老师/筛选视图不下发（无法归属班级）。
        outsider_rows, outsiders = [], []
        if role == "owner" and not owner_filter_active:
            outsider_rows = list(
                Submission.objects.filter(contest=contest)
                .exclude(user_id__in=user_ids)
                .exclude(user_id__in=User.objects.filter(
                    admin_type__in=[AdminType.ADMIN, AdminType.SUPER_ADMIN]).values("id"))
                .values("username")
                .annotate(cnt=Count("id"), first=Min("create_time"), last=Max("create_time"))
                .order_by("-cnt"))
            outsider_names = [o["username"] for o in outsider_rows if o["username"]]
            outsider_profiles = {
                item["username"]: item["userprofile__real_name"] or ""
                for item in User.objects.filter(username__in=outsider_names)
                .values("username", "userprofile__real_name")
            }
            outsiders = [{
                "username": o["username"],
                "real_name": outsider_profiles.get(o["username"], ""),
                "submission_count": o["cnt"],
                "first_submit_time": self._iso(o["first"]),
                "last_submit_time": self._iso(o["last"]),
                "_first": o["first"],
                "_last": o["last"],
            } for o in outsider_rows if o["username"]]

        anomalies = {
            "ip_changed": [{
                "username": r["username"], "real_name": r["real_name"],
                "ip_list": r["ip_list"],
            } for r in scoped_rows if r["ip_changed"]],
            "shared_ips": [{
                "ip": ip,
                "users": [{
                    "username": u["username"], "real_name": u["real_name"],
                    "submission_count": u["submission_count"],
                } for u in rows],
            } for ip, rows in sorted(ip_users.items(), key=lambda kv: -len(kv[1]))
                if len({u["username"] for u in rows}) > 1],
            "outsiders": [{k: v for k, v in o.items() if not k.startswith("_")}
                          for o in outsiders],
        }

        keyword = (request.GET.get("keyword") or "").strip().lower()
        status_filter = (request.GET.get("status") or "").strip()
        sort = (request.GET.get("sort") or "score").strip()

        filtered = scoped_rows
        if keyword:
            filtered = [
                r for r in filtered
                if keyword in r["username"].lower()
                or keyword in (r["real_name"] or "").lower()
                or any(keyword in ip.lower() for ip in r["ip_list"])]
        if status_filter == "not_started":
            filtered = [r for r in filtered if r["status"] == "not_started"]
        elif status_filter == "entered":
            filtered = [r for r in filtered if r["status"] == "entered"]
        elif status_filter == "submitted":
            filtered = [r for r in filtered if r["status"] == "submitted"]
        elif status_filter == "unsubmitted":
            filtered = [r for r in filtered if r["submission_count"] == 0]
        elif status_filter == "anomaly":
            filtered = [r for r in filtered if r["ip_changed"] or r["shared_ip_with"]]

        def oi_rank_key(r):
            """与 OI 排名页完全一致：总分↓ → 完成时间↑ → 提交次数↑ → user_id↑。"""
            return (
                -int(r["total_score"] or 0),
                0 if r["finish_time"] else 1,           # 有完成时间的排前面
                r["elapsed_seconds"] if r["finish_time"] else 0.0,
                r["submission_count"],
                r["user_id"],
            )

        if sort == "username":
            filtered.sort(key=lambda r: r["username"])
        elif sort == "activity":
            filtered.sort(key=lambda r: (
                r["last_activity"] is None,
                -r["last_activity"].timestamp() if r["last_activity"] else 0,
                r["username"]))
        elif sort == "submissions":
            filtered.sort(key=lambda r: (-r["submission_count"], r["username"]))
        elif sort == "anomaly":
            if is_oi:
                filtered.sort(key=lambda r: (0 if (r["ip_changed"] or r["shared_ip_with"]) else 1,)
                              + oi_rank_key(r))
            else:
                filtered.sort(key=lambda r: (
                    0 if (r["ip_changed"] or r["shared_ip_with"]) else 1,
                    -r["accepted_count"], r["username"]))
        elif is_oi:
            filtered.sort(key=oi_rank_key)
        else:
            filtered.sort(key=lambda r: (-r["accepted_count"], -r["total_score"], r["username"]))

        entered = sum(1 for r in scoped_rows if r["status"] in ("entered", "submitted"))
        submitted = sum(1 for r in scoped_rows if r["submission_count"] > 0)
        ac_users = sum(1 for r in scoped_rows if r["accepted_count"] > 0)
        avg_score = round(sum(r["total_score"] or 0 for r in scoped_rows) / len(scoped_rows), 2) \
            if scoped_rows else 0
        summary = {
            "total": len(scoped_rows),
            "entered": entered,
            "not_entered": len(scoped_rows) - entered,
            "submitted": submitted,
            "unsubmitted": len(scoped_rows) - submitted,
            "ac_users": ac_users,
            "avg_score": avg_score,
            "ip_changed": sum(1 for r in scoped_rows if r["ip_changed"]),
            "shared_ip_pairs": len(pairs),
            "outsider_submissions": sum(o["submission_count"] for o in outsiders),
        }

        if request.GET.get("download") in ("1", "true", "yes"):
            return self._export_xlsx(contest, filtered, summary, anomalies, outsiders)

        total = len(filtered)
        try:
            page = max(1, int(request.GET.get("page", 1)))
            limit = min(200, max(1, int(request.GET.get("limit", 50))))
        except (TypeError, ValueError):
            page, limit = 1, 50
        start = (page - 1) * limit

        def public_row(r):
            return {
                "username": r["username"],
                "real_name": r["real_name"],
                "classes": r["classes"],
                "class_names": r["class_names"],
                "teacher_names": r["teacher_names"],
                "status": r["status"],
                "first_ip": r["first_ip"],
                "last_ip": r["last_ip"],
                "ip_list": r["ip_list"],
                "distinct_ip_count": r["distinct_ip_count"],
                "ip_changed": r["ip_changed"],
                "shared_ip_with": r["shared_ip_with"],
                "enter_count": r["enter_count"],
                "first_enter_time": self._iso(r["first_enter_time"]),
                "last_enter_time": self._iso(r["last_enter_time"]),
                "submission_count": r["submission_count"],
                "accepted_count": r["accepted_count"],
                "total_score": r["total_score"],
                "finish_time": self._iso(r["finish_time"]),
                "elapsed_seconds": r["elapsed_seconds"],
                "first_submit_time": self._iso(r["first_submit_time"]),
                "last_submit_time": self._iso(r["last_submit_time"]),
                "last_activity": self._iso(r["last_activity"]),
            }

        rows = [public_row(r) for r in filtered[start:start + limit]]
        unassigned_count = len([r for r in all_rows if not r["classes"]]) \
            if role == "owner" else 0
        return self.success({
            "contest": {"id": contest.id, "title": contest.title, "is_exam": contest.is_exam},
            "exam_global": bool(contest.exam_global),
            "roster_configured": True,
            "roster_count": len(users),
            "unknown": unknown,
            "summary": summary,
            "anomalies": anomalies,
            "sort": sort,
            "status_filter": status_filter,
            "rows": rows, "total": total, "page": page, "limit": limit,
            "viewer": viewer,
            "classes": visible_classes,
            "classes_bound": classes_bound,
            "can_manage": can_manage,
            "unassigned_count": unassigned_count,
            "filters": filters,
        })

class ExamPasswordAPI(APIView):
    """考试密码状态 / 配置（考试看板「考试密码」面板，2026-12-23）。

    权限与考试看板一致：管理员 + 比赛创建者（或超管）。
    """

    def get(self, request):
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Parameter error, contest_id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        return self.success(exam_pw.get_status(contest))


class ExamPasswordSaveAPI(APIView):
    def post(self, request):
        data = request.data
        contest_id = data.get("contest_id")
        if not contest_id:
            return self.error("Parameter error, contest_id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        if not contest.is_exam:
            return self.error("仅考试模式的比赛可以使用考试密码重置")
        if exam_pw.active_batch(contest):
            return self.error("本场考试已重置密码且处于生效中，请先「立即还原」后再修改设置")

        enabled = bool(data.get("enabled"))
        delay = data.get("delay_minutes", exam_pw.DEFAULT_DELAY_MINUTES)
        rule = data.get("rule") or exam_pw.DEFAULT_RULE
        template = data.get("template") or ""
        suffix = data.get("suffix")
        if suffix is None:
            suffix = exam_pw.DEFAULT_SUFFIX
        err = exam_pw.validate_policy(delay, rule, suffix, template, contest)
        if err:
            return self.error(err)
        if enabled and not exam_pw.roster_usernames(contest):
            return self.error("考试名单为空，无法启用考试密码自动重置")

        policy, _ = ContestExamPasswordPolicy.objects.get_or_create(contest=contest)
        policy.enabled = enabled
        policy.delay_minutes = int(delay)
        policy.rule = rule
        policy.template = (str(template)
                           if rule == ContestExamPasswordPolicy.RULE_CUSTOM else "")
        policy.suffix = str(suffix)
        policy.updated_by = request.user
        policy.save()
        return self.success(exam_pw.get_status(contest))


class ExamPasswordResetNowAPI(APIView):
    def post(self, request):
        contest_id = request.data.get("contest_id")
        if not contest_id:
            return self.error("Parameter error, contest_id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        if not contest.is_exam:
            return self.error("仅考试模式的比赛可以使用考试密码重置")
        if not exam_pw.contest_window_open(contest):
            return self.error("当前不在考试进行窗口内，不能重置考试密码")
        if not exam_pw.roster_usernames(contest):
            return self.error("考试名单为空，无法重置")
        result = exam_pw.apply_reset(
            contest, trigger=ExamPasswordBatch.TRIGGER_MANUAL, actor=request.user)
        return self.success({"result": result, "status": exam_pw.get_status(contest)})


class ExamPasswordRestoreNowAPI(APIView):
    def post(self, request):
        contest_id = request.data.get("contest_id")
        if not contest_id:
            return self.error("Parameter error, contest_id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        result = exam_pw.restore(contest, actor=request.user, reason="manual")
        # 手动还原 = 取消本场考试密码：同时关闭自动重置，避免 cron 下一分钟又重置回去
        if result["batch_id"]:
            ContestExamPasswordPolicy.objects.filter(contest=contest).update(enabled=False)
        return self.success({"result": result, "status": exam_pw.get_status(contest)})


class ExamPasswordExportAPI(APIView):
    def get(self, request):
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Parameter error, contest_id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        rows, config = exam_pw.export_rows(contest)
        if not rows:
            return self.error("考试名单为空，无法导出密码表")
        has_policy = ContestExamPasswordPolicy.objects.filter(
            contest=contest, enabled=True).exists()
        has_batch = ExamPasswordBatch.objects.filter(contest=contest).exists()
        if not (has_policy or has_batch):
            return self.error("尚未启用或重置考试密码，无法导出密码表")

        out = io.BytesIO()
        workbook = xlsxwriter.Workbook(out)
        bold = workbook.add_format({"bold": True})
        sheet = workbook.add_worksheet("考试密码")
        headers = ["学号", "姓名", "考试密码", "备注"]
        for col, title in enumerate(headers):
            sheet.write(0, col, title, bold)
        for index, row in enumerate(rows, start=1):
            sheet.write(index, 0, row["username"])
            sheet.write(index, 1, row["real_name"] or "")
            sheet.write(index, 2, row["password"])
            sheet.write(index, 3, row["note"] or "")
        sheet.set_column(0, 0, 20)
        sheet.set_column(1, 1, 12)
        sheet.set_column(2, 2, 22)
        sheet.set_column(3, 3, 20)
        workbook.close()
        response = HttpResponse(
            out.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = (
            "attachment; filename=exam-passwords-%s.xlsx" % contest.id)
        return response


class ContestTeacherListAPI(APIView):
    """后台比赛列表「任课老师」下拉的候选项。

    与公开 /api/contest_teachers 的区别：后台要管理**不可见**的比赛，
    所以这里不按 visible 过滤；scope 与后台列表完全一致
    （Admin 只统计自己的比赛，Super Admin 统计全部）。
    """

    def get(self, request):
        contests = Contest.objects.all()
        if request.user.is_admin():
            contests = contests.filter(created_by=request.user)
        # ⚠️ 必须先 order_by() 清掉模型默认序（Contest.Meta.ordering = ("-start_time",)）：
        #    values()+annotate() 会把默认序字段一并塞进 GROUP BY ⇒ 同一个人被拆成多行。
        rows = (contests
                .order_by()
                .values("created_by__username", "created_by__userprofile__real_name")
                .annotate(count=Count("id")))
        data = [{
            "username": row["created_by__username"],
            "real_name": (row["created_by__userprofile__real_name"] or "").strip(),
            "count": row["count"],
        } for row in rows]
        data.sort(key=lambda x: (-x["count"], x["real_name"], x["username"]))
        return self.success(data)


class ContestAnnouncementAPI(APIView):
    @validate_serializer(CreateContestAnnouncementSerializer)
    def post(self, request):
        """
        Create one contest_announcement.
        """
        data = request.data
        try:
            contest = Contest.objects.get(id=data.pop("contest_id"))
            ensure_created_by(contest, request.user)
            data["contest"] = contest
            data["created_by"] = request.user
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        announcement = ContestAnnouncement.objects.create(**data)
        return self.success(ContestAnnouncementSerializer(announcement).data)

    @validate_serializer(EditContestAnnouncementSerializer)
    def put(self, request):
        """
        update contest_announcement
        """
        data = request.data
        try:
            contest_announcement = ContestAnnouncement.objects.get(id=data.pop("id"))
            ensure_created_by(contest_announcement, request.user)
        except ContestAnnouncement.DoesNotExist:
            return self.error("Contest announcement does not exist")
        for k, v in data.items():
            setattr(contest_announcement, k, v)
        contest_announcement.save()
        return self.success()

    def delete(self, request):
        """
        Delete one contest_announcement.
        """
        contest_announcement_id = request.GET.get("id")
        if contest_announcement_id:
            if request.user.is_admin():
                ContestAnnouncement.objects.filter(id=contest_announcement_id,
                                                   contest__created_by=request.user).delete()
            else:
                ContestAnnouncement.objects.filter(id=contest_announcement_id).delete()
        return self.success()

    def get(self, request):
        """
        Get one contest_announcement or contest_announcement list.
        """
        contest_announcement_id = request.GET.get("id")
        if contest_announcement_id:
            try:
                contest_announcement = ContestAnnouncement.objects.get(id=contest_announcement_id)
                ensure_created_by(contest_announcement, request.user)
                return self.success(ContestAnnouncementSerializer(contest_announcement).data)
            except ContestAnnouncement.DoesNotExist:
                return self.error("Contest announcement does not exist")

        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Parameter error")
        contest_announcements = ContestAnnouncement.objects.filter(contest_id=contest_id)
        if request.user.is_admin():
            contest_announcements = contest_announcements.filter(created_by=request.user)
        keyword = request.GET.get("keyword")
        if keyword:
            contest_announcements = contest_announcements.filter(title__contains=keyword)
        return self.success(ContestAnnouncementSerializer(contest_announcements, many=True).data)


class ACMContestHelper(APIView):
    @check_contest_permission(check_type="ranks")
    def get(self, request):
        ranks = ACMContestRank.objects.filter(contest=self.contest, accepted_number__gt=0) \
            .values("id", "user__username", "user__userprofile__real_name", "submission_info")
        results = []
        for rank in ranks:
            for problem_id, info in rank["submission_info"].items():
                if info["is_ac"]:
                    results.append({
                        "id": rank["id"],
                        "username": rank["user__username"],
                        "real_name": rank["user__userprofile__real_name"],
                        "problem_id": problem_id,
                        "ac_info": info,
                        "checked": info.get("checked", False)
                    })
        results.sort(key=lambda x: -x["ac_info"]["ac_time"])
        return self.success(results)

    @check_contest_permission(check_type="ranks")
    @validate_serializer(ACMContesHelperSerializer)
    def put(self, request):
        data = request.data
        try:
            rank = ACMContestRank.objects.get(pk=data["rank_id"])
        except ACMContestRank.DoesNotExist:
            return self.error("Rank id does not exist")
        problem_rank_status = rank.submission_info.get(data["problem_id"])
        if not problem_rank_status:
            return self.error("Problem id does not exist")
        problem_rank_status["checked"] = data["checked"]
        rank.save(update_fields=("submission_info",))
        return self.success()


class DownloadContestSubmissions(APIView):
    def _dump_submissions(self, contest, exclude_admin=True, dlType="0"):
        problem_ids = contest.problem_set.all().values_list("id", "_id")
        id2display_id = {k[0]: k[1] for k in problem_ids}
        ac_map = {k[0]: False for k in problem_ids}
        if dlType == "0": # download all
            submissions = Submission.objects.filter(contest=contest).order_by("-create_time")
        else:
            submissions = Submission.objects.filter(contest=contest, result=JudgeStatus.ACCEPTED).order_by("-create_time")
        user_ids = submissions.values_list("user_id", flat=True)
        users = User.objects.filter(id__in=user_ids)
        path = f"/tmp/{rand_str()}.zip"
        with zipfile.ZipFile(path, "w") as zip_file:
            for user in users:
                if user.is_admin_role() and exclude_admin:
                    continue
                user_ac_map = copy.deepcopy(ac_map)
                user_submissions = submissions.filter(user_id=user.id)
                for submission in user_submissions:
                    problem_id = submission.problem_id
                    if user_ac_map[problem_id]:
                        continue
                    file_name = f"{user.username}_{id2display_id[submission.problem_id]}.txt"
                    compression = zipfile.ZIP_DEFLATED
                    zip_file.writestr(zinfo_or_arcname=f"{file_name}",
                                      data=submission.code,
                                      compress_type=compression)
                    user_ac_map[problem_id] = True
        return path

    def get(self, request):
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Parameter error")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        exclude_admin = request.GET.get("exclude_admin") == "1"
        dlType = request.GET.get("dlType")
        zip_path = self._dump_submissions(contest, exclude_admin, dlType)
        delete_files.send_with_options(args=(zip_path,), delay=300_000)
        resp = FileResponse(open(zip_path, "rb"))
        resp["Content-Type"] = "application/zip"
        resp["Content-Disposition"] = f"attachment;filename={os.path.basename(zip_path)}"
        return resp
