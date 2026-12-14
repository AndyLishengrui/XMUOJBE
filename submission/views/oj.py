import ipaddress
import logging
import json
from urllib.parse import urljoin
from django.db import DatabaseError
from django.utils.timezone import now

import requests

from account.decorators import login_required, check_contest_permission
from contest.models import ContestStatus, ContestRuleType, Contest, ACMContestRank, OIContestRank
from judge.tasks import judge_task
from options.options import SysOptions
from problem.models import Problem, ProblemRuleType
from utils.api import APIView, validate_serializer
from utils.cache import cache
from utils.captcha import Captcha
from utils.throttling import TokenBucket
from ..models import Submission
from ..serializers import (CreateSubmissionSerializer, SubmissionModelSerializer,
                           ShareSubmissionSerializer)
from ..serializers import SubmissionSafeModelSerializer, SubmissionListSerializer

logger = logging.getLogger(__name__)


class SubmissionAPI(APIView):
    def throttling(self, request):
        # 使用 open_api 的请求暂不做限制
        auth_method = getattr(request, "auth_method", "")
        if auth_method == "api_key":
            return
        user_bucket = TokenBucket(key=str(request.user.id),
                                  redis_conn=cache, **SysOptions.throttling["user"])
        can_consume, wait = user_bucket.consume()
        if not can_consume:
            return "Please wait %d seconds" % (int(wait))

        # ip_bucket = TokenBucket(key=request.session["ip"],
        #                         redis_conn=cache, **SysOptions.throttling["ip"])
        # can_consume, wait = ip_bucket.consume()
        # if not can_consume:
        #     return "Captcha is required"

    @check_contest_permission(check_type="problems")
    def check_contest_permission(self, request):
        contest = self.contest
        if contest.status == ContestStatus.CONTEST_ENDED:
            return self.error("The contest have ended")
        if not request.user.is_contest_admin(contest):
            user_ip = ipaddress.ip_address(request.session.get("ip"))
            if contest.allowed_ip_ranges:
                if not any(user_ip in ipaddress.ip_network(cidr, strict=False) for cidr in contest.allowed_ip_ranges):
                    return self.error("Your IP is not allowed in this contest")

    @validate_serializer(CreateSubmissionSerializer)
    @login_required
    def post(self, request):
        data = request.data
        hide_id = False
        if data.get("contest_id"):
            error = self.check_contest_permission(request)
            if error:
                return error
            contest = self.contest
            if not contest.problem_details_permission(request.user):
                hide_id = True

        if data.get("captcha"):
            if not Captcha(request).check(data["captcha"]):
                return self.error("Invalid captcha")
        error = self.throttling(request)
        if error:
            return self.error(error)

        try:
            problem = Problem.objects.get(id=data["problem_id"], contest_id=data.get("contest_id"), visible=True)
        except Problem.DoesNotExist:
            return self.error("Problem not exist")
        if data["language"] not in problem.languages:
            return self.error(f"{data['language']} is now allowed in the problem")
        submission = Submission.objects.create(user_id=request.user.id,
                                               username=request.user.username,
                                               language=data["language"],
                                               code=data["code"],
                                               problem_id=problem.id,
                                               ip=request.session.get("ip", ""),
                                               contest_id=data.get("contest_id"))
        # use this for debug
        # judge_task.send(submission.id, problem.id)
        judge_task.send(submission.id, problem.id)
        if hide_id:
            return self.success()
        else:
            return self.success({"submission_id": submission.id})

    @login_required
    def get(self, request):
        submission_id = request.GET.get("id")
        if not submission_id:
            return self.error("Parameter id doesn't exist")
        try:
            submission = Submission.objects.select_related("problem").get(id=submission_id)
        except Submission.DoesNotExist:
            return self.error("Submission doesn't exist")
        if not submission.check_user_permission(request.user):
            return self.error("No permission for this submission")

        # 考试模式：学生只能查看本场考试的提交；历史提交 id 直接拒绝
        from account.exam_lock import get_active_exam_ids, user_is_locked
        if user_is_locked(request.user) and submission.contest_id not in get_active_exam_ids():
            return self.error("考试进行中，仅可查看本场考试的提交")

        if submission.problem.rule_type == ProblemRuleType.OI or request.user.is_admin_role():
            submission_data = SubmissionModelSerializer(submission).data
        else:
            submission_data = SubmissionSafeModelSerializer(submission).data
        # 是否有权限取消共享
        submission_data["can_unshare"] = submission.check_user_permission(request.user, check_share=False)
        return self.success(submission_data)

    @validate_serializer(ShareSubmissionSerializer)
    @login_required
    def put(self, request):
        """
        share submission
        """
        try:
            submission = Submission.objects.select_related("problem").get(id=request.data["id"])
        except Submission.DoesNotExist:
            return self.error("Submission doesn't exist")
        if not submission.check_user_permission(request.user, check_share=False):
            return self.error("No permission to share the submission")
        if submission.contest and submission.contest.status == ContestStatus.CONTEST_UNDERWAY:
            return self.error("Can not share submission now")
        submission.shared = request.data["shared"]
        submission.save(update_fields=["shared"])
        return self.success()


class SubmissionListAPI(APIView):
    def get(self, request):
        if not request.user.is_authenticated:
            return self.error("Please login first")
        bucket = TokenBucket(key="submission_list:user:%s" % request.user.id, redis_conn=cache,
                             capacity=60, fill_rate=0.25, default_capacity=60)
        can_consume, wait = bucket.consume()
        if not can_consume:
            return self.error("请求太频繁，请等待 %d 秒" % (int(wait) + 1))
        if not request.GET.get("limit"):
            return self.error("Limit is needed")
        if request.GET.get("contest_id"):
            return self.error("Parameter error")

        submissions = Submission.objects.filter(contest_id__isnull=True).select_related("problem__created_by")
        problem_id = request.GET.get("problem_id")
        myself = request.GET.get("myself")
        result = request.GET.get("result")
        username = request.GET.get("username")
        if problem_id:
            try:
                problem = Problem.objects.get(_id=problem_id, contest_id__isnull=True, visible=True)
            except Problem.DoesNotExist:
                return self.error("Problem doesn't exist")
            submissions = submissions.filter(problem=problem)
        if (myself and myself == "1") or not SysOptions.submission_list_show_all:
            submissions = submissions.filter(user_id=request.user.id)
        elif username:
            submissions = submissions.filter(username__icontains=username)
        if result:
            submissions = submissions.filter(result=result)
        data = self.paginate_data(request, submissions)
        data["results"] = SubmissionListSerializer(data["results"], many=True, user=request.user).data
        return self.success(data)


class ContestSubmissionListAPI(APIView):
    @check_contest_permission(check_type="submissions")
    def get(self, request):
        if not request.GET.get("limit"):
            return self.error("Limit is needed")

        contest = self.contest
        submissions = Submission.objects.filter(contest_id=contest.id).select_related("problem__created_by")
        problem_id = request.GET.get("problem_id")
        myself = request.GET.get("myself")
        result = request.GET.get("result")
        username = request.GET.get("username")
        if problem_id:
            try:
                problem = Problem.objects.get(_id=problem_id, contest_id=contest.id, visible=True)
            except Problem.DoesNotExist:
                return self.error("Problem doesn't exist")
            submissions = submissions.filter(problem=problem)

        if myself and myself == "1":
            submissions = submissions.filter(user_id=request.user.id)
        elif username:
            submissions = submissions.filter(username__icontains=username)
        if result:
            submissions = submissions.filter(result=result)

        # filter the test submissions submitted before contest start
        if contest.status != ContestStatus.CONTEST_NOT_START:
            submissions = submissions.filter(create_time__gte=contest.start_time)

        # 封榜的时候只能看到自己的提交
        if contest.rule_type == ContestRuleType.ACM:
            if not contest.real_time_rank and not request.user.is_contest_admin(contest):
                submissions = submissions.filter(user_id=request.user.id)

        data = self.paginate_data(request, submissions)
        data["results"] = SubmissionListSerializer(data["results"], many=True, user=request.user).data
        return self.success(data)


class SubmissionExistsAPI(APIView):
    def get(self, request):
        if not request.GET.get("problem_id"):
            return self.error("Parameter error, problem_id is required")
        return self.success(request.user.is_authenticated and
                            Submission.objects.filter(problem_id=request.GET["problem_id"],
                                                      user_id=request.user.id).exists())
import requests as _requests


def _coach_problem_id(problem_id):
    # problem_id 可能是数字ID，转为 _id 字符串
    if problem_id and str(problem_id).isdigit():
        try:
            from problem.models import Problem
            p = Problem.objects.get(id=int(problem_id))
            return p._id
        except Exception:
            pass
    return problem_id


class CoachReportAPI(APIView):
    @login_required
    def get(self, request):
        problem_id = _coach_problem_id(request.GET.get("problem_id"))
        if not problem_id:
            return self.error("problem_id required")
        username = request.user.username
        try:
            resp = _requests.get(
                f"http://172.18.0.1:5000/reports/{username}/{problem_id}",
                timeout=3
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("status") != "not_found":
                    return self.success(data)
            return self.success(None)
        except Exception:
            return self.success(None)


class CoachReportViewedAPI(APIView):
    @login_required
    def post(self, request):
        problem_id = _coach_problem_id(request.data.get("problem_id"))
        if not problem_id:
            return self.error("problem_id required")
        username = request.user.username
        try:
            _requests.post(
                f"http://172.18.0.1:5000/reports/{username}/{problem_id}/viewed",
                timeout=3
            )
        except Exception:
            pass
        return self.success()


class CoachReportFeedbackAPI(APIView):
    @login_required
    def post(self, request):
        problem_id = _coach_problem_id(request.data.get("problem_id"))
        feedback = request.data.get("feedback")
        if not problem_id:
            return self.error("problem_id required")
        if feedback not in ("like", "dislike"):
            return self.error("feedback must be like or dislike")
        username = request.user.username
        try:
            _requests.post(
                f"http://172.18.0.1:5000/reports/{username}/{problem_id}/feedback",
                json={"feedback": feedback},
                timeout=5
            )
        except Exception:
            return self.error("Failed to save feedback")
        return self.success()


class RunCodeAPI(APIView):
    """Debug endpoint: compile and run code, same flow as submit but returns result directly."""

    @login_required
    def post(self, request):
        bucket = TokenBucket(key="run_code:user:%s" % request.user.id, redis_conn=cache,
                             capacity=20, fill_rate=0.1, default_capacity=20)
        can_consume, wait = bucket.consume()
        if not can_consume:
            return self.error("请求太频繁，请等待 %d 秒" % (int(wait) + 1))
        problem_id = request.data.get("problem_id")
        language = request.data.get("language")
        code = request.data.get("code")
        user_input = request.data.get("input", "")
        contest_id = request.data.get("contest_id")

        if not problem_id or not language or not code:
            return self.error("problem_id, language, and code are required")

        if contest_id:
            try:
                contest = Contest.objects.get(id=contest_id, visible=True)
            except Contest.DoesNotExist:
                return self.error("Problem not found")
            # 考试场：名单外学生不能用考试题调试（防止绕过题目入口）
            from account.exam_lock import exam_user_allowed
            if not exam_user_allowed(contest, request.user):
                return self.error("你不在本场考试名单中")

        try:
            if contest_id:
                problem = Problem.objects.get(id=problem_id, contest_id=contest_id, visible=True)
            else:
                problem = Problem.objects.get(id=problem_id, contest_id__isnull=True, visible=True)
        except Problem.DoesNotExist:
            return self.error("Problem not found")

        if language not in problem.languages:
            return self.error(f"{language} is not allowed in this problem")

        # Use same judge flow as SubmissionAPI (well-tested path)
        sub_config = list(filter(lambda item: language == item["name"], SysOptions.languages))[0]
        spj_config = {}
        if problem.spj_code:
            for lang in SysOptions.spj_languages:
                if lang["name"] == problem.spj_language:
                    spj_config = lang["spj"]
                    break

        data = {
            "language_config": sub_config["config"],
            "src": code,
            "max_cpu_time": problem.time_limit,
            "max_memory": 1024 * 1024 * problem.memory_limit,
            "output": True,
            "spj_version": problem.spj_version,
            "spj_config": spj_config.get("config"),
            "spj_compile_config": spj_config.get("compile"),
            "spj_src": problem.spj_code,
            "io_mode": problem.io_mode,
        }

        # Use custom input if provided, otherwise use problem's test cases
        if user_input and user_input.strip():
            data["test_case_id"] = None
            data["test_case"] = [{"input": user_input, "output": ""}]
        else:
            data["test_case_id"] = problem.test_case_id

        from conf.models import JudgeServer
        from judge.dispatcher import ChooseJudgeServer
        import hashlib

        token = hashlib.sha256(SysOptions.judge_server_token.encode("utf-8")).hexdigest()
        # 判活有 15 秒窗口：选中的判题机可能刚好挂掉。换一台重试，
        # 而不是让学生看到 "Judge server error"（这里没有重试，碰上一次就白跑）。
        tried_urls = set()
        resp = None
        last_error = None
        while resp is None and len(tried_urls) < 3:
            with ChooseJudgeServer(exclude_urls=tried_urls) as server:
                if not server:
                    break
                tried_urls.add(server.service_url)
                try:
                    resp = requests.post(
                        urljoin(server.service_url, "/judge"),
                        json=data,
                        headers={"X-Judge-Server-Token": token},
                        timeout=30
                    ).json()
                except Exception as e:
                    last_error = e
                    logger.warning(f"Judge server {server.service_url} unreachable, retrying: {e}")

        if resp is None:
            if not tried_urls:
                return self.error("No judge server available")
            logger.error(f"Judge server error: {last_error}")
            return self.error("Judge server error")

        if resp.get("err"):
            return self.error(f"Compile error: {resp.get('data', '')}")

        result_data = resp.get("data")
        if result_data is None:
            result_data = []
        if len(result_data) > 0:
            output = result_data[0].get("output", "")
            if output and len(output) > 1000:
                output = output[:1000] + "\n..."
            return self.success({
                "output": output or "(no output)",
                "time_cost": result_data[0].get("cpu_time", 0),
                "memory_cost": result_data[0].get("memory", 0),
            })
        else:
            return self.success({
                "output": "(no output)",
                "time_cost": 0,
                "memory_cost": 0,
            })
