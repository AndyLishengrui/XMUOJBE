"""
考试模式（Exam Lockdown）。

考试窗口 = is_exam=True 且 visible 且 start_time <= now <= end_time 的比赛。
窗口内，所有已登录的非管理员用户被锁定：
- 只能访问本场考试相关 API；
- 历史提交、全局题库、往期比赛、题解/教练报告等全部拒绝。
匿名用户也会被封禁数据类 API，防止退出登录后翻题库。

状态缓存 10 秒；考试结束后自动失效，无需人工开关。
紧急关闭：后台把 end_time 改到过去，或取消 is_exam，≤10 秒生效。
"""

import ipaddress

from django.core.cache import cache
from django.utils.timezone import now

ACTIVE_EXAM_CACHE_KEY = "exam_lock:active_exams"
ACTIVE_EXAM_CACHE_SECONDS = 10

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
        ).order_by("end_time").only("id", "title", "end_time", "allowed_ip_ranges")
    )
    rows = [_exam_row(e) for e in exams]
    cache.set(ACTIVE_EXAM_CACHE_KEY, rows, ACTIVE_EXAM_CACHE_SECONDS)
    return rows


def get_active_exam_ids():
    return [e["id"] for e in get_active_exams()]


def is_exam_admin(user):
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_admin_role", lambda: False)()
    )


def user_is_locked(user):
    """已登录的非管理员用户，在考试窗口内一律锁定。"""
    if not get_active_exams():
        return False
    if not getattr(user, "is_authenticated", False):
        return False
    return not is_exam_admin(user)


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
    exams = get_active_exams()
    if not exams:
        return {"active": False, "locked": False}
    exam = exams[0]
    return {
        "active": True,
        "contest_id": exam["id"],
        "title": exam["title"],
        "end_time": exam["end_time"].isoformat() if exam["end_time"] else None,
        "locked": user_is_locked(getattr(request, "user", None)),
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


def _match_prefix(path, prefixes):
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def allowed_for_locked_user(request):
    """锁定的已登录用户是否放行当前请求。"""
    path = request.path_info.rstrip("/")
    active_ids = set(get_active_exam_ids())
    if not active_ids:
        return True

    # 本场考试详情 / 密码 / 题目 / 公告 / 提交 / 运行
    if path == "/api/contest":
        cid = _contest_id_of(request, path)
        return cid in active_ids

    if _match_prefix(path, EXAM_SCOPED_PATHS):
        # 只查看我们自己的提交详情：本场考试之外的在 SubmissionAPI.get 里再拦截
        if path == "/api/submission" and request.method == "GET":
            return True
        cid = _contest_id_of(request, path)
        return cid in active_ids

    if _match_prefix(path, GENERAL_ALLOWED_PATHS):
        return True
    return False


def allowed_for_anonymous(request):
    """匿名请求是否放行（只放登录/站点配置等，不放开任何题库/提交数据）。"""
    path = request.path_info.rstrip("/")
    return _match_prefix(path, GENERAL_ALLOWED_PATHS)
