"""
考试模式（Exam Lockdown）。

考试窗口 = is_exam=True 且 visible 且 start_time <= now <= end_time 的比赛。
窗口内，**名单内的**已登录非管理员用户被锁定：
- 只能访问覆盖自己的那一场考试 API；
- 历史提交、全局题库、往期比赛、题解/教练报告等全部拒绝。
匿名用户：仅在「全站锁定」考试开启时封禁数据 API；名单模式的匿名请求只按
allowed_ip_ranges 封（需配置）。

名单语义（2026-12-09 起）：
- exam_users 非空  → 只锁名单内用户；
- exam_users 为空  → **不锁任何人**（不再隐式锁全站）；
- exam_global=True → 全站锁定，锁所有非管理员（仅超级管理员可开）。

状态缓存 10 秒；考试结束后自动失效，无需人工开关。
紧急关闭：后台取消 is_exam 或设为不可见，≤10 秒生效
（静默窗口在考试结束后还有 30 分钟宽限，只把 end_time 改到过去不会立刻恢复提示/题解）。
"""

import ipaddress
from datetime import timedelta

from django.core.cache import cache
from django.utils.timezone import now

ACTIVE_EXAM_CACHE_KEY = "exam_lock:active_exams"
ACTIVE_EXAM_CACHE_SECONDS = 10

# 考试静默窗口（2026-12-24）：is_exam 比赛开考前 1 小时 ~ 考试结束后 30 分钟，
# 全站关闭题目提示（hint）与题解中心（/tc/），防止学生提前打开题解。
# 结束后的 30 分钟宽限：防止考完的学生把题解传给仍在答题（被延时）的同学。
CONTENT_BLACKOUT_CACHE_KEY = "exam_lock:content_blackout"
CONTENT_BLACKOUT_LEAD = timedelta(hours=1)
CONTENT_BLACKOUT_GRACE = timedelta(minutes=30)

# 被锁定的用户（以及考试期间的所有匿名请求）仍允许的通用 API。
# 注意：contest / submission / run_code 这些还要额外校验是不是本场考试。
GENERAL_ALLOWED_PATHS = (
    "/api/login",
    "/api/logout",
    "/api/website",
    "/api/languages",
    "/api/captcha",
    "/api/tfa_required",
    "/api/sso",
    "/api/profile",
    "/api/submission_exists",
    # 导航栏的未读红点；只返回数字，不含正文/链接
    "/api/notifications/unread_count",
)

# 需要带 contest_id 且必须是本场考试的 API。
EXAM_SCOPED_PATHS = (
    "/api/contest/password",
    "/api/contest/access",
    "/api/contest/announcement",
    "/api/contest/problem",
    "/api/contest_submissions",
    "/api/submission",
    "/api/run_code",
)


def _exam_row(exam):
    return {
        "id": exam.id,
        "title": exam.title,
        "end_time": exam.end_time,
        "allowed_ip_ranges": list(exam.allowed_ip_ranges or []),
        "exam_users": [str(u).strip() for u in (exam.exam_users or []) if str(u).strip()],
        "global": bool(getattr(exam, "exam_global", False)),
    }


def get_active_exams():
    """当前正在进行中的考试比赛（带 10 秒缓存）。"""
    cached = cache.get(ACTIVE_EXAM_CACHE_KEY)
    if cached is not None:
        return cached
    # 延迟导入，避免 Django 启动阶段的 app 循环依赖
    from contest.models import Contest
    exams = list(
        Contest.objects.filter(
            is_exam=True,
            visible=True,
            start_time__lte=now(),
            end_time__gte=now(),
        ).order_by("end_time").only(
            "id", "title", "end_time", "allowed_ip_ranges", "exam_users", "exam_global")
    )
    rows = [_exam_row(e) for e in exams]
    # 空结果只缓存 2 秒：考试开始/结束后尽快切换状态，又不至于每个请求都查库
    cache.set(ACTIVE_EXAM_CACHE_KEY, rows,
              ACTIVE_EXAM_CACHE_SECONDS if rows else 2)
    return rows


def get_active_exam_ids():
    return [e["id"] for e in get_active_exams()]


def get_content_blackout_exams():
    """当前处于「提示/题解关闭」窗口的考试（带 10 秒缓存）。

    窗口 = is_exam=True 且 visible，start_time - 1h <= now <= end_time + 30min。
    开考前 1 小时即生效，考试结束后 30 分钟自动解除；与名单无关（全站统一关闭）。
    """
    cached = cache.get(CONTENT_BLACKOUT_CACHE_KEY)
    if cached is not None:
        return cached
    # 延迟导入，避免 Django 启动阶段的 app 循环依赖
    from contest.models import Contest
    t = now()
    exams = list(
        Contest.objects.filter(
            is_exam=True,
            visible=True,
            start_time__lte=t + CONTENT_BLACKOUT_LEAD,
            end_time__gte=t - CONTENT_BLACKOUT_GRACE,
        ).order_by("start_time").only("id", "title", "start_time", "end_time")
    )
    rows = [{
        "id": e.id,
        "title": e.title,
        "start_time": e.start_time,
        "end_time": e.end_time,
    } for e in exams]
    cache.set(CONTENT_BLACKOUT_CACHE_KEY, rows,
              ACTIVE_EXAM_CACHE_SECONDS if rows else 2)
    return rows


def is_content_blackout():
    """当前是否处于考试静默窗口（开考前 1 小时 ~ 考试结束后 30 分钟）。"""
    return bool(get_content_blackout_exams())


def is_exam_admin(user):
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_admin_role", lambda: False)()
    )


def _exam_covers_user(exam, user):
    """是否进入考试锁。

    - 全站模式（global）= 所有非管理员；
    - 名单非空 = 只匹配学号/用户名；
    - 名单为空且非全站 = **不锁任何人**（2026-12-09 起，空名单不再隐式锁全站）。
    """
    if exam.get("global"):
        return True
    tokens = {str(n).strip() for n in (exam.get("exam_users") or []) if str(n).strip()}
    if not tokens:
        return False
    return user.username in tokens or str(user.id) in tokens


def exam_user_allowed(contest, user):
    """非管理员是否可以访问这场考试（contest / problem / submission 入口统一校验）。

    - 非考试场：恒 True；
    - 考试管理员：放行；
    - 全站模式：放行所有已登录用户；
    - 名单模式：只放行 exam_users 内的 username/uid；
    - 空名单且非全站：拒绝所有非管理员（考试必须先填名单，或由超管开全站）。
    """
    if not getattr(contest, "is_exam", False):
        return True
    if not getattr(user, "is_authenticated", False):
        return False
    # 管理员/教师与比赛管理员一致放行（与考试锁对 admin 的豁免保持同口径）
    if user.is_contest_admin(contest) or user.is_admin_role():
        return True
    if getattr(contest, "exam_global", False):
        return True
    tokens = {str(n).strip() for n in (contest.exam_users or []) if str(n).strip()}
    return bool(tokens) and (user.username in tokens or str(user.id) in tokens)


def contest_exam_eligible(contest, user):
    """比赛列表「考试特化展示」（置顶 + 醒目徽标）是否命中当前用户（2026-12-16）。

    - 非考试场：False；
    - 未登录：False；
    - 管理员（Admin / Super Admin）：True（不看名单）；
    - 全站锁定（exam_global）：True（所有已登录用户）；
    - 名单模式：username 或 str(uid) 在 exam_users 里才 True。
    """
    if not getattr(contest, "is_exam", False):
        return False
    if not (user and getattr(user, "is_authenticated", False)):
        return False
    if is_exam_admin(user):
        return True
    if getattr(contest, "exam_global", False):
        return True
    tokens = {str(n).strip() for n in (contest.exam_users or []) if str(n).strip()}
    return bool(tokens) and (user.username in tokens or str(user.id) in tokens)


def get_exam_for_user(user):
    """当前用户应进入的考试；不在名单内返回 None（其他课程学生不受影响）。"""
    if not getattr(user, "is_authenticated", False) or is_exam_admin(user):
        return None
    for exam in get_active_exams():
        if _exam_covers_user(exam, user):
            return exam
    return None


def user_is_locked(user):
    """当前用户是否处于考试锁（名单外学生 / 管理员 / 匿名均为 False）。"""
    return get_exam_for_user(user) is not None


def anonymous_is_locked(request):
    """匿名请求是否要被考试锁拦截。

    - 任一场考试开了「全站锁定」→ 所有匿名数据 API 封禁；
    - 名单模式的考试 → 只封考场 IP 的匿名请求（需配置 allowed_ip_ranges）；
    - 空名单且未开全站的考试：不封任何匿名请求（也不锁任何学生）。
    """
    exams = get_active_exams()
    if not exams:
        return False
    if any(exam.get("global") for exam in exams):
        return True
    return is_exam_ip(client_ip(request), exams)


def client_ip(request):
    ip = getattr(request, "ip", None)
    if not ip:
        from django.conf import settings
        ip = request.META.get(
            settings.IP_HEADER, request.META.get("REMOTE_ADDR", "")
        )
    return ip


def is_exam_ip(ip, exams=None):
    """请求 IP 是否落在某场考试的 allowed_ip_ranges 内。"""
    exams = exams if exams is not None else get_active_exams()
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for exam in exams:
        for cidr in exam.get("allowed_ip_ranges") or []:
            try:
                if addr in ipaddress.ip_network(cidr, strict=False):
                    return True
            except ValueError:
                continue
    return False


def get_exam_mode(request):
    """给前端 / WebsiteConfigAPI 用：当前考试状态 + 当前用户是否被锁。"""
    blackout = is_content_blackout()
    exams = get_active_exams()
    if not exams:
        return {"active": False, "locked": False,
                "content_blackout": blackout}
    exam = get_exam_for_user(getattr(request, "user", None))
    if exam is None:
        # 有考试正在进行，但当前用户不在名单内（或其他课程学生/管理员）
        return {"active": True, "locked": False,
                "content_blackout": blackout}
    return {
        "active": True,
        "contest_id": exam["id"],
        "title": exam["title"],
        "end_time": exam["end_time"].isoformat() if exam["end_time"] else None,
        "locked": True,
        "content_blackout": blackout,
    }


def _request_data(request):
    if request.method in ("GET", "DELETE"):
        return request.GET
    try:
        import json
        return json.loads(request.body or b"{}")
    except Exception:
        return {}


def _contest_id_of(request, path):
    data = _request_data(request)
    if path == "/api/contest":
        value = request.GET.get("id") or data.get("id")
    else:
        value = data.get("contest_id") or request.GET.get("contest_id")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def allowed_for_locked_user(request):
    """锁定的已登录用户是否放行当前请求。

    ⚠️ 只能访问**覆盖自己的那一场**考试；同时进行多场考试时，A 场学生不能串到 B 场
    （2026-12-09 修正：以前用的是全部 active exam ids）。
    """
    path = request.path_info.rstrip("/")
    exam = get_exam_for_user(request.user)
    if exam is None:
        return True
    own_id = exam["id"]

    # 本场考试详情 / 密码 / 题目 / 公告 / 提交 / 运行
    if path == "/api/contest":
        return _contest_id_of(request, path) == own_id

    if path in EXAM_SCOPED_PATHS:
        # 只查看我们自己的提交详情：本场考试之外的在 SubmissionAPI.get 里再拦截
        if path == "/api/submission" and request.method == "GET":
            return True
        return _contest_id_of(request, path) == own_id

    return path in GENERAL_ALLOWED_PATHS


def allowed_for_anonymous(request):
    """匿名请求是否放行（只放登录/站点配置等，不放开任何题库/提交数据）。"""
    path = request.path_info.rstrip("/")
    return path in GENERAL_ALLOWED_PATHS
