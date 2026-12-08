from django.conf import settings
from django.db import connection
from django.utils.timezone import now
from django.utils.deprecation import MiddlewareMixin

from utils.api import JSONResponse
from account.models import User


class APITokenAuthMiddleware(MiddlewareMixin):
    def _authenticate_by_appkey(self, request):
        appkey = request.META.get("HTTP_APPKEY")
        if not appkey:
            return False
        try:
            request.user = User.objects.get(open_api_appkey=appkey, open_api=True, is_disabled=False)
            request.csrf_processing_done = True
            request.auth_method = "api_key"
            return True
        except User.DoesNotExist:
            pass

    def process_request(self, request):
        self._authenticate_by_appkey(request)


class SessionRecordMiddleware(MiddlewareMixin):
    def process_request(self, request):
        request.ip = request.META.get(settings.IP_HEADER, request.META.get("REMOTE_ADDR"))
        if request.user.is_authenticated:
            session = request.session
            session["user_agent"] = request.META.get("HTTP_USER_AGENT", "")
            session["ip"] = request.ip
            session["last_activity"] = now()
            user_sessions = request.user.session_keys
            if session.session_key not in user_sessions:
                user_sessions.append(session.session_key)
                request.user.save()


class AdminRoleRequiredMiddleware(MiddlewareMixin):
    def process_request(self, request):
        path = request.path_info
        if path.startswith("/admin/") or path.startswith("/api/admin/"):
            if not (request.user.is_authenticated and request.user.is_admin_role()):
                return JSONResponse.response({"error": "login-required", "data": "Please login in first"})


class ExamLockMiddleware(MiddlewareMixin):
    """
    考试窗口内锁定非管理员学生：只允许本场考试相关 API。
    必须放在 SessionRecordMiddleware 之后（需要 request.user / request.ip）。
    """

    def process_request(self, request):
        path = request.path_info
        # 只拦 OJ 自己的 API；后台、静态资源、健康检查、非 API 页面不拦
        if not path.startswith("/api/") or path.startswith("/api/admin/"):
            return None
        if request.method == "OPTIONS":
            return None

        from account.exam_lock import (
            allowed_for_anonymous,
            allowed_for_locked_user,
            anonymous_is_locked,
            client_ip,
            get_active_exams,
            is_exam_admin,
            user_is_locked,
        )

        exams = get_active_exams()
        if not exams:
            return None

        user = getattr(request, "user", None)
        if is_exam_admin(user):
            return None

        if getattr(user, "is_authenticated", False):
            # 名单外学生（其他课程）完全不受影响
            if not user_is_locked(user):
                return None
            if allowed_for_locked_user(request):
                return None
        else:
            # 匿名请求：全站模式封所有；名单模式只封考场 IP（防止退出登录翻题库）
            if not anonymous_is_locked(request):
                return None
            if allowed_for_anonymous(request):
                return None

        import logging
        logging.getLogger("exam_audit").info(
            f"deny|user={getattr(user, 'id', None)}|username={getattr(user, 'username', '')}|"
            f"ip={client_ip(request)}|method={request.method}|path={path}"
        )
        return JSONResponse.response({
            "error": "exam-locked",
            "data": "考试进行中，仅可访问本场考试页面"
        })


class LogSqlMiddleware(MiddlewareMixin):
    def process_response(self, request, response):
        print("\033[94m", "#" * 30, "\033[0m")
        time_threshold = 0.03
        for query in connection.queries:
            if float(query["time"]) > time_threshold:
                print("\033[93m", query, "\n", "-" * 30, "\033[0m")
            else:
                print(query, "\n", "-" * 30)
        return response
