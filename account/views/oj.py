import os
from datetime import timedelta
from importlib import import_module

import qrcode
from django.conf import settings
from django.contrib import auth
from django.db.models import Q, Count
from django.template.loader import render_to_string
from django.utils.decorators import method_decorator
from django.utils.timezone import now
from django.views.decorators.csrf import ensure_csrf_cookie, csrf_exempt
from otpauth import OtpAuth

from contest.models import Contest, ACMContestRank, OIContestRank, ContestParticipation
from problem.models import Problem
from submission.models import Submission, JudgeStatus
from utils.constants import ContestRuleType
from options.options import SysOptions
from utils.api import APIView, validate_serializer, CSRFExemptAPIView
from utils.cache import cache
from utils.captcha import Captcha
from utils.shortcuts import rand_str, img2base64, datetime2str
from utils.throttling import TokenBucket
from ..decorators import login_required
from ..models import User, UserProfile, AdminType
from ..serializers import (ApplyResetPasswordSerializer, ResetPasswordSerializer,
                           UserChangePasswordSerializer, UserLoginSerializer,
                           UserRegisterSerializer, UsernameOrEmailCheckSerializer,
                           RankInfoSerializer, UserChangeEmailSerializer, SSOSerializer)
from ..serializers import (TwoFactorAuthCodeSerializer, UserProfileSerializer,
                           EditUserProfileSerializer, ImageUploadForm)
from ..tasks import send_email_async


class UserProfileAPI(APIView):
    @method_decorator(ensure_csrf_cookie)
    def get(self, request, **kwargs):
        """
        判断是否登录， 若登录返回用户信息
        """
        user = request.user
        if not user.is_authenticated:
            return self.success()
        show_real_name = False
        username = request.GET.get("username")
        try:
            if username:
                user = User.objects.get(username=username, is_disabled=False)
            else:
                user = request.user
                # api返回的是自己的信息，可以返real_name
                show_real_name = True
        except User.DoesNotExist:
            return self.error("User does not exist")
        # Non-SuperAdmin users may only view their own profile
        if username and request.user.is_authenticated and username != request.user.username:
            if request.user.admin_type != AdminType.SUPER_ADMIN:
                return self.error("Permission denied")
        return self.success(UserProfileSerializer(user.userprofile, show_real_name=show_real_name).data)

    @validate_serializer(EditUserProfileSerializer)
    @login_required
    def put(self, request):
        data = request.data
        user_profile = request.user.userprofile
        for k, v in data.items():
            setattr(user_profile, k, v)
        user_profile.save()
        return self.success(UserProfileSerializer(user_profile, show_real_name=True).data)


class AvatarUploadAPI(APIView):
    request_parsers = ()

    @login_required
    def post(self, request):
        form = ImageUploadForm(request.POST, request.FILES)
        if form.is_valid():
            avatar = form.cleaned_data["image"]
        else:
            return self.error("Invalid file content")
        if avatar.size > 2 * 1024 * 1024:
            return self.error("Picture is too large")
        suffix = os.path.splitext(avatar.name)[-1].lower()
        if suffix not in [".gif", ".jpg", ".jpeg", ".bmp", ".png"]:
            return self.error("Unsupported file format")

        name = rand_str(10) + suffix
        with open(os.path.join(settings.AVATAR_UPLOAD_DIR, name), "wb") as img:
            for chunk in avatar:
                img.write(chunk)
        user_profile = request.user.userprofile

        user_profile.avatar = f"{settings.AVATAR_URI_PREFIX}/{name}"
        user_profile.save()
        return self.success("Succeeded")


class TwoFactorAuthAPI(APIView):
    @login_required
    def get(self, request):
        """
        Get QR code
        """
        user = request.user
        if user.two_factor_auth:
            return self.error("2FA is already turned on")
        token = rand_str()
        user.tfa_token = token
        user.save()

        label = f"{SysOptions.website_name_shortcut}:{user.username}"
        image = qrcode.make(OtpAuth(token).to_uri("totp", label, SysOptions.website_name.replace(" ", "")))
        return self.success(img2base64(image))

    @login_required
    @validate_serializer(TwoFactorAuthCodeSerializer)
    def post(self, request):
        """
        Open 2FA
        """
        code = request.data["code"]
        user = request.user
        if OtpAuth(user.tfa_token).valid_totp(code):
            user.two_factor_auth = True
            user.save()
            return self.success("Succeeded")
        else:
            return self.error("Invalid code")

    @login_required
    @validate_serializer(TwoFactorAuthCodeSerializer)
    def put(self, request):
        code = request.data["code"]
        user = request.user
        if not user.two_factor_auth:
            return self.error("2FA is already turned off")
        if OtpAuth(user.tfa_token).valid_totp(code):
            user.two_factor_auth = False
            user.save()
            return self.success("Succeeded")
        else:
            return self.error("Invalid code")


class CheckTFARequiredAPI(CSRFExemptAPIView):
    @validate_serializer(UsernameOrEmailCheckSerializer)
    def post(self, request):
        """
        Check TFA is required
        """
        data = request.data
        result = False
        if data.get("username"):
            try:
                user = User.objects.get(username=data["username"])
                result = user.two_factor_auth
            except User.DoesNotExist:
                pass
        return self.success({"result": result})


LOGIN_FAIL_USER_LIMIT = 10
LOGIN_FAIL_IP_LIMIT = 600
LOGIN_FAIL_TTL = 60
# 考试期间暂时关闭登录失败锁定（2026-12-23）
LOGIN_FAIL_LOCK_ENABLED = False


class UserLoginAPI(CSRFExemptAPIView):
    @staticmethod
    def _fail_count(key):
        try:
            return int(cache.get(key) or 0)
        except Exception:
            return 0

    @staticmethod
    def _record_fail(*keys):
        for key in keys:
            try:
                if cache.get(key) is None:
                    cache.set(key, 1, timeout=LOGIN_FAIL_TTL)
                else:
                    cache.incr(key)
            except Exception:
                pass

    @validate_serializer(UserLoginSerializer)
    def post(self, request):
        """
        User login api
        """
        data = request.data
        username = data["username"].strip()
        ip = getattr(request, "ip", "") or request.META.get("REMOTE_ADDR", "")
        user_key = "login_fail:user:%s" % username.lower()
        ip_key = "login_fail:ip:%s" % ip
        if LOGIN_FAIL_LOCK_ENABLED and (
                self._fail_count(user_key) >= LOGIN_FAIL_USER_LIMIT or
                self._fail_count(ip_key) >= LOGIN_FAIL_IP_LIMIT):
            return self.error("登录失败次数过多，请 15 分钟后再试")
        user = auth.authenticate(username=username, password=data["password"])
        # None is returned if username or password is wrong
        if user:
            if user.is_disabled:
                return self.error("Your account has been disabled")
            if not user.two_factor_auth:
                auth.login(request, user)
                try:
                    cache.delete(user_key)
                except Exception:
                    pass
                return self.success("Succeeded")

            # `tfa_code` not in post data
            if user.two_factor_auth and "tfa_code" not in data:
                return self.error("tfa_required")

            if OtpAuth(user.tfa_token).valid_totp(data["tfa_code"]):
                auth.login(request, user)
                try:
                    cache.delete(user_key)
                except Exception:
                    pass
                return self.success("Succeeded")
            else:
                self._record_fail(user_key, ip_key)
                return self.error("Invalid two factor verification code")
        else:
            self._record_fail(user_key, ip_key)
            return self.error("Invalid username or password")


class UserLogoutAPI(APIView):
    def get(self, request):
        auth.logout(request)
        return self.success()


class UsernameOrEmailCheck(APIView):
    @validate_serializer(UsernameOrEmailCheckSerializer)
    def post(self, request):
        """
        check username or email is duplicate
        """
        ip = getattr(request, "ip", "") or request.META.get("REMOTE_ADDR", "")
        bucket = TokenBucket(key="username_check:ip:%s" % ip, redis_conn=cache,
                             capacity=10, fill_rate=0.05, default_capacity=10)
        can_consume, wait = bucket.consume()
        if not can_consume:
            return self.error("请求太频繁，请稍后再试")
        data = request.data
        # True means already exist.
        result = {
            "username": False,
            "email": False
        }
        if data.get("username"):
            result["username"] = User.objects.filter(username=data["username"].lower()).exists()
        if data.get("email"):
            result["email"] = User.objects.filter(email=data["email"].lower()).exists()
        return self.success(result)


class UserRegisterAPI(APIView):
    @validate_serializer(UserRegisterSerializer)
    def post(self, request):
        """
        User register api
        """
        if not SysOptions.allow_register:
            return self.error("Register function has been disabled by admin")

        data = request.data
        data["username"] = data["username"].lower()
        data["email"] = data["email"].lower()
        captcha = Captcha(request)
        if not captcha.check(data["captcha"]):
            return self.error("Invalid captcha")
        if User.objects.filter(username=data["username"]).exists():
            return self.error("Username already exists")
        if User.objects.filter(email=data["email"]).exists():
            return self.error("Email already exists")
        user = User.objects.create(username=data["username"], email=data["email"])
        user.set_password(data["password"])
        user.save()
        UserProfile.objects.create(user=user)
        return self.success("Succeeded")


class UserChangeEmailAPI(APIView):
    @validate_serializer(UserChangeEmailSerializer)
    @login_required
    def post(self, request):
        data = request.data
        user = auth.authenticate(username=request.user.username, password=data["password"])
        if user:
            if user.two_factor_auth:
                if "tfa_code" not in data:
                    return self.error("tfa_required")
                if not OtpAuth(user.tfa_token).valid_totp(data["tfa_code"]):
                    return self.error("Invalid two factor verification code")
            data["new_email"] = data["new_email"].lower()
            if User.objects.filter(email=data["new_email"]).exists():
                return self.error("The email is owned by other account")
            user.email = data["new_email"]
            user.save()
            return self.success("Succeeded")
        else:
            return self.error("Wrong password")


class UserChangePasswordAPI(APIView):
    @validate_serializer(UserChangePasswordSerializer)
    @login_required
    def post(self, request):
        """
        User change password api
        """
        data = request.data
        username = request.user.username
        user = auth.authenticate(username=username, password=data["old_password"])
        if user:
            if user.two_factor_auth:
                if "tfa_code" not in data:
                    return self.error("tfa_required")
                if not OtpAuth(user.tfa_token).valid_totp(data["tfa_code"]):
                    return self.error("Invalid two factor verification code")
            user.set_password(data["new_password"])
            user.save()
            return self.success("Succeeded")
        else:
            return self.error("Invalid old password")


class ApplyResetPasswordAPI(APIView):
    @validate_serializer(ApplyResetPasswordSerializer)
    def post(self, request):
        if request.user.is_authenticated:
            return self.error("You have already logged in, are you kidding me? ")
        data = request.data
        captcha = Captcha(request)
        if not captcha.check(data["captcha"]):
            return self.error("验证码错误，请重新输入。 / Incorrect captcha, please try again.")
        try:
            user = User.objects.get(email__iexact=data["email"])
        except User.DoesNotExist:
            # 站内大量账号没有（或填的是假）邮箱，学生只会看到一句英文的 "User does not
            # exist" 而不知所措，这里直接给出可执行的下一步。中英双语：站内有留学生。
            return self.error("邮箱有误：系统中没有使用该邮箱注册的账号，无法自动重置密码，"
                              "请联系任课老师人工重置。 / Incorrect email: no account is registered "
                              "with this address. Automatic password reset is unavailable - please "
                              "ask your teacher to reset it for you.")
        except User.MultipleObjectsReturned:
            # 多个账号共用一个邮箱时不能猜是哪一个，否则会把重置链接发到别人的账号上
            return self.error("该邮箱关联了多个账号，无法自动重置密码，请联系任课老师人工重置。 / "
                              "This email is linked to multiple accounts. Please ask your teacher to "
                              "reset your password manually.")
        if user.reset_password_token_expire_time and 0 < int(
                (user.reset_password_token_expire_time - now()).total_seconds()) < 20 * 60:
            return self.error("20 分钟内只能申请一次重置密码，请稍后再试。 / You can only request a "
                              "password reset once every 20 minutes, please try again later.")
        user.reset_password_token = rand_str()
        user.reset_password_token_expire_time = now() + timedelta(minutes=20)
        user.save()
        render_data = {
            "username": user.username,
            "website_name": SysOptions.website_name,
            "link": f"{SysOptions.website_base_url}/reset-password/{user.reset_password_token}"
        }
        email_html = render_to_string("reset_password_email.html", render_data)
        # 重置链接发到申请人自己填的邮箱（上游原版设计）。能打开这个邮箱 = 能拿到链接，
        # 这正是该流程的安全性来源；发给站长邮箱则等于把所有人的重置权交给了站长。
        send_email_async.send(from_name=SysOptions.website_name_shortcut,
                              to_email=user.email,
                              to_name=user.username,
                              subject="Reset your password",
                              content=email_html)
        return self.success("Succeeded")


class ResetPasswordAPI(APIView):
    @validate_serializer(ResetPasswordSerializer)
    def post(self, request):
        data = request.data
        captcha = Captcha(request)
        if not captcha.check(data["captcha"]):
            return self.error("验证码错误，请重新输入。 / Incorrect captcha, please try again.")
        try:
            user = User.objects.get(reset_password_token=data["token"])
        except User.DoesNotExist:
            return self.error("重置链接无效或已被使用，请重新申请。 / This reset link is invalid or "
                              "has already been used, please apply again.")
        if user.reset_password_token_expire_time < now():
            return self.error("重置链接已过期（有效期 20 分钟），请重新申请。 / This reset link has "
                              "expired (valid for 20 minutes), please apply again.")
        user.reset_password_token = None
        user.two_factor_auth = False
        user.set_password(data["password"])
        user.save()
        return self.success("Succeeded")


class SessionManagementAPI(APIView):
    @login_required
    def get(self, request):
        engine = import_module(settings.SESSION_ENGINE)
        session_store = engine.SessionStore
        current_session = request.session.session_key
        session_keys = request.user.session_keys
        result = []
        modified = False
        for key in session_keys[:]:
            session = session_store(key)
            # session does not exist or is expiry
            if not session._session:
                session_keys.remove(key)
                modified = True
                continue

            s = {}
            if current_session == key:
                s["current_session"] = True
            s["ip"] = session.get("ip", "")
            s["user_agent"] = session.get("user_agent", "")
            s["last_activity"] = datetime2str(session.get("last_activity"))
            s["session_key"] = key
            result.append(s)
        if modified:
            request.user.save()
        return self.success(result)

    @login_required
    def delete(self, request):
        session_key = request.GET.get("session_key")
        if not session_key:
            return self.error("Parameter Error")
        request.session.delete(session_key)
        if session_key in request.user.session_keys:
            request.user.session_keys.remove(session_key)
            request.user.save()
            return self.success("Succeeded")
        else:
            return self.error("Invalid session_key")


class UserRankAPI(APIView):
    # 算一次全站排名要 ~1.5 秒，而名次本身最多滞后几十秒也无所谓
    RANK_TTL = 20
    RANK_CACHE_KEY = "user_rank:list:v3:%s"

    def get(self, request):
        rule_type = request.GET.get("rule")
        if rule_type not in ContestRuleType.choices():
            rule_type = ContestRuleType.ACM

        try:
            limit = int(request.GET.get("limit", "20"))
            offset = int(request.GET.get("offset", "0"))
        except ValueError:
            limit, offset = 20, 0

        ranked = self._ranked_rows(rule_type)
        total = len(ranked)
        page = ranked[offset:offset + limit]

        # 只回查当页这几个用户的资料——全站的排名已经算好放在缓存里了
        profiles = UserProfile.objects.filter(
            user_id__in=[row[0] for row in page]
        ).select_related("user").defer("acm_problems_status", "oi_problems_status")
        by_id = {p.user_id: p for p in profiles}

        ordered = []
        for uid, score, submission, ac in page:
            profile = by_id.get(uid)
            if profile is None:      # 缓存写入后被删号的极端情况，跳过
                continue
            profile._combined_score = score
            profile._combined_submission = submission
            profile._combined_ac = ac
            ordered.append(profile)

        is_admin = request.user.is_authenticated and request.user.is_admin_role()
        data = {
            "results": RankInfoSerializer(ordered, many=True, context={"is_admin": is_admin}).data,
            "total": total,
            "is_admin": is_admin
        }
        return self.success(data)

    def _ranked_rows(self, rule_type):
        """取按名次排好、已过滤的 [(user_id, score, submission, ac), ...]。走 20 秒缓存。"""
        import time as _time
        from django.core.cache import cache

        key = self.RANK_CACHE_KEY % rule_type
        cached = cache.get(key)
        if cached is not None and _time.time() - cached[0] < self.RANK_TTL:
            return cached[1]

        # 缓存过期时会有多个进程同时发现"没有"，只让抢到锁的那个去算，
        # 其余的短暂等待后重读——否则高峰期一到期就是几十个请求同时算全站排名。
        lock_key = key + ":lock"
        if cache.add(lock_key, 1, 15):
            try:
                rows = self._compute_ranked_rows(rule_type)
                # Redis 里多留一会儿，但上面的年龄判断才是真正生效的 20 秒
                cache.set(key, (_time.time(), rows), self.RANK_TTL + 60)
                return rows
            finally:
                cache.delete(lock_key)

        for _ in range(10):
            _time.sleep(0.1)
            cached = cache.get(key)
            if cached is not None and _time.time() - cached[0] < self.RANK_TTL:
                return cached[1]
        # 等不到就自己算：宁可多算一次，也不能让请求失败
        return self._compute_ranked_rows(rule_type)

    def _compute_ranked_rows(self, rule_type):
        """全站重算排名。昂贵（约 1.5 秒），只在缓存未命中时调用。"""
        # defer 掉两个做题状态 JSON：排行榜不展示它们，但反序列化 5982 份要 2.9 秒
        profiles = UserProfile.objects.filter(
            user__admin_type=AdminType.REGULAR_USER, user__is_disabled=False
        ).select_related("user").defer("acm_problems_status", "oi_problems_status")

        # Prefetch contest rank data for all users
        from contest.models import OIContestRank, ACMContestRank
        all_profiles = list(profiles)
        user_ids = [p.user_id for p in all_profiles]
        # 只取用得到的列：取完整模型对象时 40701 行要 2.3 秒，取三列只要 41ms
        oi_ranks = OIContestRank.objects.filter(user_id__in=user_ids).values_list(
            "user_id", "total_score", "submission_number")
        acm_ranks = ACMContestRank.objects.filter(user_id__in=user_ids).values_list(
            "user_id", "submission_number")

        oi_by_user = {}
        for uid, total_score, submission_number in oi_ranks:
            if uid not in oi_by_user:
                oi_by_user[uid] = {'score': 0, 'submission': 0}
            oi_by_user[uid]['score'] += total_score or 0
            oi_by_user[uid]['submission'] += submission_number or 0

        acm_by_user = {}
        for uid, submission_number in acm_ranks:
            if uid not in acm_by_user:
                acm_by_user[uid] = {'ac': 0, 'submission': 0}
            acm_by_user[uid]['submission'] += submission_number or 0

        contest_ac_by_user = self._contest_ac_counts(user_ids)

        # Compute combined scores (public + contest)
        for p in all_profiles:
            uid = p.user_id
            oi_data = oi_by_user.get(uid, {'score': 0, 'submission': 0})
            acm_data = acm_by_user.get(uid, {'submission': 0})
            p._combined_score = p.total_score + oi_data['score']
            p._combined_submission = p.submission_number + oi_data['submission'] + acm_data['submission']
            p._combined_ac = p.accepted_number + contest_ac_by_user.get(uid, 0)

        if rule_type == ContestRuleType.ACM:
            all_profiles = [p for p in all_profiles if p._combined_ac > 0 or p.submission_number > 0]
            all_profiles.sort(key=lambda p: (p._combined_ac, -p._combined_submission), reverse=True)
        else:
            all_profiles = [p for p in all_profiles if p._combined_score > 0]
            all_profiles.sort(key=lambda p: p._combined_score, reverse=True)

        return [(p.user_id, p._combined_score, p._combined_submission, p._combined_ac)
                for p in all_profiles]

    @staticmethod
    def _contest_ac_counts(user_ids):
        """按 user_id 数出 acm/oi 的 contest_problems 里 status == 0 的条数。

        与原来在 Python 里遍历 JSON 的做法等价（已逐值核对总量 446938 == 446938），
        但不用把每个用户的做题状态反序列化进内存。
        """
        if not user_ids:
            return {}
        from django.db import connection
        sql = """
            SELECT p.user_id,
                   COALESCE((SELECT count(*) FROM jsonb_each(
                       COALESCE(p.acm_problems_status->'contest_problems', '{}'::jsonb)) e
                       WHERE (e.value->>'status') = '0'), 0)
                 + COALESCE((SELECT count(*) FROM jsonb_each(
                       COALESCE(p.oi_problems_status->'contest_problems', '{}'::jsonb)) e
                       WHERE (e.value->>'status') = '0'), 0)
            FROM user_profile p
            WHERE p.user_id = ANY(%s)
        """
        with connection.cursor() as cursor:
            cursor.execute(sql, [list(user_ids)])
            return {row[0]: row[1] for row in cursor.fetchall()}


class ProfileProblemDisplayIDRefreshAPI(APIView):
    @login_required
    def get(self, request):
        from submission.models import JudgeStatus

        profile = request.user.userprofile
        acm_root = profile.acm_problems_status or {}
        oi_root = profile.oi_problems_status or {}
        acm_problems = acm_root.get("problems", {}) or {}
        oi_problems = oi_root.get("problems", {}) or {}
        acm_contest = acm_root.get("contest_problems", {}) or {}
        oi_contest = oi_root.get("contest_problems", {}) or {}

        # --- public problems (non-contest) ---
        ids = []
        ids.extend([str(i) for i in acm_problems.keys()])
        ids.extend([str(i) for i in oi_problems.keys()])

        valid_map = {}
        if ids:
            valid_rows = Problem.objects.filter(
                id__in=ids,
                contest_id__isnull=True,
                visible=True
            ).values("id", "_id")
            valid_map = {str(row["id"]): row["_id"] for row in valid_rows}

        new_acm = {}
        for pid, item in acm_problems.items():
            spid = str(pid)
            display_id = valid_map.get(spid)
            if not display_id or not isinstance(item, dict):
                continue
            new_item = dict(item)
            new_item["_id"] = display_id
            new_acm[spid] = new_item

        new_oi = {}
        for pid, item in oi_problems.items():
            spid = str(pid)
            display_id = valid_map.get(spid)
            if not display_id or not isinstance(item, dict):
                continue
            new_item = dict(item)
            new_item["_id"] = display_id
            new_item["score"] = int(new_item.get("score", 0) or 0)
            new_oi[spid] = new_item

        # --- contest/experiment problems ---
        contest_ids = []
        contest_ids.extend([str(i) for i in acm_contest.keys()])
        contest_ids.extend([str(i) for i in oi_contest.keys()])

        contest_valid_map = {}
        if contest_ids:
            contest_rows = Problem.objects.filter(
                id__in=contest_ids,
                visible=True
            ).values("id", "_id")
            contest_valid_map = {str(row["id"]): row["_id"] for row in contest_rows}

        new_acm_contest = {}
        for pid, item in acm_contest.items():
            spid = str(pid)
            display_id = contest_valid_map.get(spid)
            if not display_id or not isinstance(item, dict):
                continue
            new_item = dict(item)
            new_item["_id"] = display_id
            new_acm_contest[spid] = new_item

        new_oi_contest = {}
        for pid, item in oi_contest.items():
            spid = str(pid)
            display_id = contest_valid_map.get(spid)
            if not display_id or not isinstance(item, dict):
                continue
            new_item = dict(item)
            new_item["_id"] = display_id
            new_item["score"] = int(new_item.get("score", 0) or 0)
            new_oi_contest[spid] = new_item

        acm_accepted = sum(1 for item in new_acm.values() if item.get("status") == JudgeStatus.ACCEPTED)
        oi_accepted = sum(1 for item in new_oi.values() if item.get("status") == JudgeStatus.ACCEPTED)
        total_score = sum(item.get("score", 0) for item in new_oi.values())

        old_count = len(acm_problems) + len(oi_problems)
        new_count = len(new_acm) + len(new_oi)
        old_contest_count = len(acm_contest) + len(oi_contest)
        new_contest_count = len(new_acm_contest) + len(new_oi_contest)

        acm_root["problems"] = new_acm
        oi_root["problems"] = new_oi
        acm_root["contest_problems"] = new_acm_contest
        oi_root["contest_problems"] = new_oi_contest
        profile.acm_problems_status = acm_root
        profile.oi_problems_status = oi_root
        profile.accepted_number = acm_accepted + oi_accepted
        profile.total_score = total_score
        profile.save(update_fields=["acm_problems_status", "oi_problems_status", "accepted_number", "total_score"])

        return self.success({
            "removed": max(old_count - new_count, 0),
            "contest_removed": max(old_contest_count - new_contest_count, 0),
            "accepted_number": profile.accepted_number,
            "total_score": profile.total_score
        })


class UserContestSummaryAPI(APIView):
    """
    Contest submissions within each experiment are recorded exclusively in the
    ACMContestRank / OIContestRank tables (via submission_info JSON). The global
    submission table is NOT used here — it only covers public-problem submissions.
    """

    @staticmethod
    def _get_target_user(request):
        username = request.GET.get("username")
        if not username and request.user.is_authenticated:
            return request.user
        if not username:
            raise User.DoesNotExist
        return User.objects.get(username=username, is_disabled=False)

    @staticmethod
    def _acm_rank_position(contest, rank):
        better_count = ACMContestRank.objects.filter(
            contest=contest,
            user__admin_type=AdminType.REGULAR_USER,
            user__is_disabled=False
        ).filter(
            Q(accepted_number__gt=rank.accepted_number) |
            Q(accepted_number=rank.accepted_number, total_time__lt=rank.total_time)
        ).count()
        return better_count + 1

    @staticmethod
    def _oi_rank_position(contest, rank):
        better_count = OIContestRank.objects.filter(
            contest=contest,
            user__admin_type=AdminType.REGULAR_USER,
            user__is_disabled=False,
            total_score__gt=rank.total_score
        ).count()
        return better_count + 1

    def get(self, request):
        if not request.GET.get("username") and not request.user.is_authenticated:
            return self.error("Please login first", "permission-denied")
        # Only SuperAdmin can query other users' contest history
        if request.GET.get("username") and request.user.is_authenticated:
            if request.GET["username"] != request.user.username:
                if request.user.admin_type != AdminType.SUPER_ADMIN:
                    return self.error("Permission denied")
        try:
            target_user = self._get_target_user(request)
        except User.DoesNotExist:
            return self.error("User does not exist")

        try:
            offset = max(int(request.GET.get("offset", 0)), 0)
            limit = max(int(request.GET.get("limit", 20)), 1)
        except ValueError:
            return self.error("Parameter error")

        participations = list(ContestParticipation.objects.filter(user=target_user)
                              .values("contest_id", "submission_number", "accepted_number", "total_score"))
        participation_map = {item["contest_id"]: item for item in participations}

        # Keep backward compatibility for historical data that may have rank rows
        # but no participation rows yet.
        acm_ranks = list(ACMContestRank.objects.filter(user=target_user).values(
            "contest_id", "submission_number", "accepted_number", "total_time"
        ))
        oi_ranks = list(OIContestRank.objects.filter(user=target_user).values(
            "contest_id", "submission_number", "total_score", "submission_info"
        ))

        # Some historical data only exists in submission table (without rank/participation).
        submission_fallback_rows = list(
            Submission.objects.filter(user_id=target_user.id, contest_id__isnull=False)
            .order_by()
            .values("contest_id")
            .annotate(submission_number=Count("id"))
        )
        accepted_fallback_rows = list(
            Submission.objects.filter(
                user_id=target_user.id,
                contest_id__isnull=False,
                result=JudgeStatus.ACCEPTED
            )
            .order_by()
            .values("contest_id")
            .annotate(accepted_number=Count("problem_id", distinct=True))
        )
        submission_fallback_map = {
            item["contest_id"]: {
                "submission_number": item["submission_number"],
                "accepted_number": 0
            }
            for item in submission_fallback_rows
        }
        for item in accepted_fallback_rows:
            contest_id = item["contest_id"]
            if contest_id not in submission_fallback_map:
                submission_fallback_map[contest_id] = {"submission_number": 0, "accepted_number": 0}
            submission_fallback_map[contest_id]["accepted_number"] = item["accepted_number"]

        acm_rank_map = {item["contest_id"]: item for item in acm_ranks}
        oi_rank_map = {item["contest_id"]: item for item in oi_ranks}

        contest_ids = set(participation_map.keys()) | set(acm_rank_map.keys()) | set(oi_rank_map.keys()) | set(submission_fallback_map.keys())

        contests = Contest.objects.filter(id__in=contest_ids, visible=True).order_by("-end_time", "-id")
        total = contests.count()
        contests = list(contests[offset: offset + limit])

        results = []
        for contest in contests:
            item = {
                "contest_id": contest.id,
                "contest_title": contest.title,
                "rule_type": contest.rule_type,
                "start_time": datetime2str(contest.start_time),
                "end_time": datetime2str(contest.end_time),
                "my_rank": None,
                "submission_count": 0,
                "ac_count": 0,
                "total_score": 0
            }
            participation = participation_map.get(contest.id)
            if participation:
                item["submission_count"] = participation["submission_number"]
                item["ac_count"] = participation["accepted_number"]
                item["total_score"] = participation["total_score"]

            fallback = submission_fallback_map.get(contest.id)
            if fallback:
                item["submission_count"] = max(item["submission_count"], fallback["submission_number"])
                item["ac_count"] = max(item["ac_count"], fallback["accepted_number"])

            if contest.rule_type == ContestRuleType.ACM:
                rank_data = acm_rank_map.get(contest.id)
                if rank_data:
                    rank = ACMContestRank(
                        contest_id=contest.id,
                        user_id=target_user.id,
                        submission_number=rank_data["submission_number"],
                        accepted_number=rank_data["accepted_number"],
                        total_time=rank_data["total_time"]
                    )
                    item["my_rank"] = self._acm_rank_position(contest, rank)
                    item["submission_count"] = rank_data["submission_number"]
                    item["ac_count"] = rank_data["accepted_number"]
            else:
                rank_data = oi_rank_map.get(contest.id)
                if rank_data:
                    rank = OIContestRank(
                        contest_id=contest.id,
                        user_id=target_user.id,
                        submission_number=rank_data["submission_number"],
                        total_score=rank_data["total_score"]
                    )
                    item["my_rank"] = self._oi_rank_position(contest, rank)
                    item["total_score"] = max(item["total_score"], rank_data["total_score"])
                    # OI rank submission_number is often 0 in historical data;
                    # prefer the Submission-table count already set, or fall back
                    # to the number of problems attempted (from submission_info).
                    oi_sub_count = rank_data["submission_number"] or 0
                    if oi_sub_count == 0 and rank_data.get("submission_info"):
                        oi_sub_count = len(rank_data["submission_info"])
                    item["submission_count"] = max(item["submission_count"], oi_sub_count)
                    # ac_count for OI: problems with score > 0
                    if rank_data.get("submission_info"):
                        oi_ac = sum(1 for v in rank_data["submission_info"].values() if (v or 0) > 0)
                        item["ac_count"] = max(item["ac_count"], oi_ac)
            results.append(item)

        return self.success({"total": total, "results": results})


class UserContestDetailAPI(APIView):
    """
    Contest/experiment detail for a user. All per-problem status is derived from
    ACMContestRank.submission_info or OIContestRank.submission_info JSON fields.
    ACM submission_info format: {"<problem_id>": {"is_ac": bool, "ac_time": int, "error_number": int}}
    OI  submission_info format: {"<problem_id>": <score_int>}
    The global submission table is NOT used here.
    """

    @staticmethod
    def _get_target_user(request):
        username = request.GET.get("username")
        if not username and request.user.is_authenticated:
            return request.user
        if not username:
            raise User.DoesNotExist
        return User.objects.get(username=username, is_disabled=False)

    @staticmethod
    def _acm_rank_position(contest, rank):
        better_count = ACMContestRank.objects.filter(
            contest=contest,
            user__admin_type=AdminType.REGULAR_USER,
            user__is_disabled=False
        ).filter(
            Q(accepted_number__gt=rank.accepted_number) |
            Q(accepted_number=rank.accepted_number, total_time__lt=rank.total_time)
        ).count()
        return better_count + 1

    @staticmethod
    def _oi_rank_position(contest, rank):
        better_count = OIContestRank.objects.filter(
            contest=contest,
            user__admin_type=AdminType.REGULAR_USER,
            user__is_disabled=False,
            total_score__gt=rank.total_score
        ).count()
        return better_count + 1

    def get(self, request):
        if not request.GET.get("username") and not request.user.is_authenticated:
            return self.error("Please login first", "permission-denied")
        # Only SuperAdmin can query other users' contest detail
        if request.GET.get("username") and request.user.is_authenticated:
            if request.GET["username"] != request.user.username:
                if request.user.admin_type != AdminType.SUPER_ADMIN:
                    return self.error("Permission denied")
        contest_id = request.GET.get("contest_id")
        if not contest_id:
            return self.error("Parameter error")

        try:
            target_user = self._get_target_user(request)
        except User.DoesNotExist:
            return self.error("User does not exist")

        try:
            contest = Contest.objects.get(id=contest_id, visible=True)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        participation = ContestParticipation.objects.filter(contest=contest, user=target_user).first()
        my_rank = None
        submission_count = participation.submission_number if participation else 0
        ac_count = participation.accepted_number if participation else 0
        total_score = participation.total_score if participation else 0
        submission_info = {}

        if contest.rule_type == ContestRuleType.ACM:
            rank = ACMContestRank.objects.filter(contest=contest, user=target_user).first()
            if rank:
                my_rank = self._acm_rank_position(contest, rank)
                submission_count = max(submission_count, rank.submission_number or 0)
                ac_count = max(ac_count, rank.accepted_number or 0)
                submission_info = rank.submission_info or {}
        else:
            rank = OIContestRank.objects.filter(contest=contest, user=target_user).first()
            if rank:
                my_rank = self._oi_rank_position(contest, rank)
                total_score = max(total_score, rank.total_score or 0)
                submission_info = rank.submission_info or {}
                # OI rank submission_number is often 0 in historical data;
                # fall back to number of problems with any entry in submission_info.
                oi_sub_count = rank.submission_number or 0
                if oi_sub_count == 0 and submission_info:
                    oi_sub_count = len(submission_info)
                submission_count = max(submission_count, oi_sub_count)
                if submission_info:
                    oi_ac = sum(1 for v in submission_info.values() if (v or 0) > 0)
                    ac_count = max(ac_count, oi_ac)

        # Fallback: if rank rows are missing/incomplete, use calibrated contest
        # problem status cached on user profile.
        if not submission_info:
            profile = target_user.userprofile
            if contest.rule_type == ContestRuleType.ACM:
                contest_problems = (profile.acm_problems_status or {}).get("contest_problems", {})
                for pid, item in contest_problems.items():
                    if isinstance(item, dict):
                        submission_info[pid] = {
                            "is_ac": item.get("status") == 0,
                            "error_number": 0,
                            "ac_time": None
                        }
            else:
                contest_problems = (profile.oi_problems_status or {}).get("contest_problems", {})
                for pid, item in contest_problems.items():
                    if isinstance(item, dict):
                        submission_info[pid] = item.get("score", 100 if item.get("status") == 0 else 0)

        # Last fallback for historical records: derive from contest submissions.
        if not submission_info:
            contest_submissions = list(
                Submission.objects.filter(user_id=target_user.id, contest_id=contest.id)
                .values("problem_id", "result", "create_time", "statistic_info")
                .order_by("create_time")
            )
            submission_count = max(submission_count, len(contest_submissions))

            if contest.rule_type == ContestRuleType.ACM:
                ac_problem_count = 0
                for row in contest_submissions:
                    pid = str(row["problem_id"])
                    if pid not in submission_info:
                        submission_info[pid] = {"is_ac": False, "error_number": 0, "ac_time": None}
                    if submission_info[pid]["is_ac"]:
                        continue
                    if row["result"] == JudgeStatus.ACCEPTED:
                        submission_info[pid]["is_ac"] = True
                        if row["create_time"] and contest.start_time:
                            submission_info[pid]["ac_time"] = int((row["create_time"] - contest.start_time).total_seconds())
                        ac_problem_count += 1
                    else:
                        submission_info[pid]["error_number"] += 1
                ac_count = max(ac_count, ac_problem_count)
            else:
                for row in contest_submissions:
                    pid = str(row["problem_id"])
                    score = 0
                    stat = row.get("statistic_info") or {}
                    if isinstance(stat, dict):
                        score = int(stat.get("score") or 0)
                    if row["result"] == JudgeStatus.ACCEPTED:
                        score = max(score, 100)
                    submission_info[pid] = max(submission_info.get(pid, 0), score)
                total_score = max(total_score, sum(submission_info.values()))
                ac_count = max(ac_count, sum(1 for v in submission_info.values() if v > 0))

        if not participation and not submission_info:
            return self.error("No participation record in this contest")

        problems = list(Problem.objects.filter(contest_id=contest.id, visible=True)
                        .values("id", "_id", "title")
                        .order_by("_id"))

        # Pre-query ACCEPTED submissions for defense-in-depth:
        # when rank.submission_info has score=0 (due to historical tcs mismatch),
        # fall back to the actual submission result.
        accepted_pids = set()
        if contest.rule_type == ContestRuleType.OI:
            accepted_pids = set(
                Submission.objects.filter(
                    user_id=target_user.id, contest_id=contest.id,
                    result=JudgeStatus.ACCEPTED
                ).values_list("problem_id", flat=True)
            )

        problem_items = []
        for problem in problems:
            info = submission_info.get(str(problem["id"]))
            if contest.rule_type == ContestRuleType.ACM:
                # info = {"is_ac": bool, "ac_time": int, "error_number": int, ...}
                is_ac = bool(info and info.get("is_ac"))
                error_number = info.get("error_number", 0) if info else 0
                ac_time = info.get("ac_time") if (info and is_ac) else None
                problem_items.append({
                    "display_id": problem["_id"],
                    "title": problem["title"],
                    "is_ac": is_ac,
                    "error_number": error_number,
                    "ac_time": ac_time,
                    "best_score": None
                })
            else:
                # info = score (int) or None
                best_score = info if info is not None else 0
                is_ac = (best_score > 0) or (problem["id"] in accepted_pids)
                problem_items.append({
                    "display_id": problem["_id"],
                    "title": problem["title"],
                    "is_ac": is_ac,
                    "error_number": 0,
                    "ac_time": None,
                    "best_score": best_score
                })

        return self.success({
            "contest_id": contest.id,
            "contest_title": contest.title,
            "rule_type": contest.rule_type,
            "my_rank": my_rank,
            "submission_count": submission_count,
            "ac_count": ac_count,
            "total_score": total_score,
            "problem_items": problem_items
        })


class ContestCalibrateAPI(APIView):
    """
    Manually trigger calibration for a specific contest.
    This allows users to re-sync data from rank tables into participation record.
    """

    @login_required
    def post(self, request):
        contest_id = request.data.get("contest_id")
        if not contest_id:
            return self.error("Parameter error")

        try:
            contest = Contest.objects.get(id=contest_id, visible=True)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        user = request.user

        try:
            # Force calibration regardless of previous state. If participation
            # does not exist yet, calibrate_once will create it automatically.
            participation = ContestParticipation.calibrate_once(user, contest, force=True)
            return self.success({
                "success": True,
                "is_calibrated": participation.is_calibrated,
                "submission_number": participation.submission_number,
                "accepted_number": participation.accepted_number,
                "total_score": participation.total_score
            })
        except Exception as e:
            return self.error(f"Calibration failed: {str(e)}")


class OpenAPIAppkeyAPI(APIView):
    @login_required
    def post(self, request):
        user = request.user
        if not user.open_api:
            return self.error("OpenAPI function is truned off for you")
        api_appkey = rand_str()
        user.open_api_appkey = api_appkey
        user.save()
        return self.success({"appkey": api_appkey})


class SSOAPI(CSRFExemptAPIView):
    @login_required
    def get(self, request):
        token = rand_str()
        request.user.auth_token = token
        request.user.save()
        return self.success({"token": token})

    @method_decorator(csrf_exempt)
    @validate_serializer(SSOSerializer)
    def post(self, request):
        try:
            user = User.objects.get(auth_token=request.data["token"])
        except User.DoesNotExist:
            return self.error("User does not exist")
        try:
            avatar = user.userprofile.avatar
        except UserProfile.DoesNotExist:
            avatar = ""
        return self.success({"username": user.username, "avatar": avatar, "admin_type": user.admin_type})
