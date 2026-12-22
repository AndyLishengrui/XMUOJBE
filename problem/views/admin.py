import copy
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from wsgiref.util import FileWrapper

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q, Count
from django.http import StreamingHttpResponse, FileResponse

from account.decorators import admin_role_required, problem_permission_required, super_admin_required, ensure_created_by
from contest.models import Contest, ContestStatus
from fps.parser import FPSHelper, FPSParser
from judge.dispatcher import SPJCompiler
from options.options import SysOptions
from submission.models import Submission, JudgeStatus
from utils.api import APIView, CSRFExemptAPIView, validate_serializer, APIError
from utils.constants import Difficulty
from utils.shortcuts import rand_str, natural_sort_key
from utils.tasks import delete_files
from ..models import Problem, ProblemRuleType, ProblemTag, Course, Chapter, ChapterProblem
from ..serializers import (CreateContestProblemSerializer, CompileSPJSerializer,
                           CreateProblemSerializer, EditProblemSerializer, EditContestProblemSerializer,
                           ProblemAdminSerializer, TestCaseUploadForm, ContestProblemMakePublicSerializer,
                           AddContestProblemSerializer, ExportProblemSerializer,
                           ExportProblemRequestSerialzier, UploadProblemForm, ImportProblemSerializer,
               FPSProblemSerializer, ProblemTagAdminSerializer, UpsertProblemTagSerializer,
               MergeProblemTagSerializer, BatchUpdateContestProblemLanguagesSerializer,
               BatchUpdateProblemTagsSerializer, BatchUpdateProblemSourceSerializer)
from ..tag import (assign_problem_tags, clean_tag_aliases, clean_tag_name, DEFAULT_PROBLEM_TAG,
           normalize_problem_tag_instance, serialize_problem_tag_audit, merge_problem_tags,
           delete_problem_tag, resolve_problem_tags)
from ..utils import (TEMPLATE_BASE, build_problem_template,
                     clone_test_case,
                     is_problem_public_test_case_download_enabled,
                     set_public_test_case_download_flag)


def cleanup_test_case_dirs(test_case_ids):
    """删除导入失败时已经落盘的测试数据目录（DB 回滚不会清理文件系统）。"""
    for test_case_id in test_case_ids:
        if not test_case_id:
            continue
        test_case_dir = os.path.join(settings.TEST_CASE_DIR, test_case_id)
        if os.path.isdir(test_case_dir):
            shutil.rmtree(test_case_dir, ignore_errors=True)


class TestCaseZipProcessor(object):
    def process_zip(self, uploaded_zip_file, spj, dir=""):
        try:
            zip_file = zipfile.ZipFile(uploaded_zip_file, "r")
        except zipfile.BadZipFile:
            raise APIError("Bad zip file")
        name_list = zip_file.namelist()
        test_case_list = self.filter_name_list(name_list, spj=spj, dir=dir)
        if not test_case_list:
            raise APIError("Empty file")

        test_case_id = rand_str()
        test_case_dir = os.path.join(settings.TEST_CASE_DIR, test_case_id)
        os.mkdir(test_case_dir)
        os.chmod(test_case_dir, 0o710)
        try:
            size_cache = {}
            md5_cache = {}

            for item in test_case_list:
                with open(os.path.join(test_case_dir, item), "wb") as f:
                    content = zip_file.read(f"{dir}{item}").replace(b"\r\n", b"\n")
                    size_cache[item] = len(content)
                    if item.endswith(".out"):
                        md5_cache[item] = hashlib.md5(content.rstrip()).hexdigest()
                    f.write(content)
            test_case_info = {"spj": spj, "test_cases": {}, "allow_public_test_case_download": False}

            info = []

            if spj:
                for index, item in enumerate(test_case_list):
                    data = {"input_name": item, "input_size": size_cache[item]}
                    info.append(data)
                    test_case_info["test_cases"][str(index + 1)] = data
            else:
                # ["1.in", "1.out", "2.in", "2.out"] => [("1.in", "1.out"), ("2.in", "2.out")]
                test_case_list = zip(*[test_case_list[i::2] for i in range(2)])
                for index, item in enumerate(test_case_list):
                    data = {"stripped_output_md5": md5_cache[item[1]],
                            "input_size": size_cache[item[0]],
                            "output_size": size_cache[item[1]],
                            "input_name": item[0],
                            "output_name": item[1]}
                    info.append(data)
                    test_case_info["test_cases"][str(index + 1)] = data

            with open(os.path.join(test_case_dir, "info"), "w", encoding="utf-8") as f:
                f.write(json.dumps(test_case_info, indent=4))

            for item in os.listdir(test_case_dir):
                os.chmod(os.path.join(test_case_dir, item), 0o640)
        except Exception:
            shutil.rmtree(test_case_dir, ignore_errors=True)
            raise

        return info, test_case_id

    def filter_name_list(self, name_list, spj, dir=""):
        ret = []
        prefix = 1
        if spj:
            while True:
                in_name = f"{prefix}.in"
                if f"{dir}{in_name}" in name_list:
                    ret.append(in_name)
                    prefix += 1
                    continue
                else:
                    return sorted(ret, key=natural_sort_key)
        else:
            while True:
                in_name = f"{prefix}.in"
                out_name = f"{prefix}.out"
                if f"{dir}{in_name}" in name_list and f"{dir}{out_name}" in name_list:
                    ret.append(in_name)
                    ret.append(out_name)
                    prefix += 1
                    continue
                else:
                    return sorted(ret, key=natural_sort_key)


class TestCaseAPI(CSRFExemptAPIView, TestCaseZipProcessor):
    request_parsers = ()

    def get(self, request):
        problem_id = request.GET.get("problem_id")
        if not problem_id:
            return self.error("Parameter error, problem_id is required")
        try:
            problem = Problem.objects.get(id=problem_id)
        except Problem.DoesNotExist:
            return self.error("Problem does not exists")

        if problem.contest:
            ensure_created_by(problem.contest, request.user)
        else:
            ensure_created_by(problem, request.user)

        test_case_dir = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        if not os.path.isdir(test_case_dir):
            return self.error("Test case does not exists")
        name_list = self.filter_name_list(os.listdir(test_case_dir), problem.spj)
        name_list.append("info")
        file_name = os.path.join(test_case_dir, problem.test_case_id + ".zip")
        with zipfile.ZipFile(file_name, "w") as file:
            for test_case in name_list:
                file.write(f"{test_case_dir}/{test_case}", test_case)
        response = StreamingHttpResponse(FileWrapper(open(file_name, "rb")),
                                         content_type="application/octet-stream")

        response["Content-Disposition"] = f"attachment; filename=problem_{problem.id}_test_cases.zip"
        response["Content-Length"] = os.path.getsize(file_name)
        return response

    def post(self, request):
        form = TestCaseUploadForm(request.POST, request.FILES)
        if form.is_valid():
            spj = form.cleaned_data["spj"] == "true"
            file = form.cleaned_data["file"]
        else:
            return self.error("Upload failed")
        zip_file = f"/tmp/{rand_str()}.zip"
        with open(zip_file, "wb") as f:
            for chunk in file:
                f.write(chunk)
        info, test_case_id = self.process_zip(zip_file, spj=spj)
        os.remove(zip_file)
        return self.success({"id": test_case_id, "info": info, "spj": spj})


class CompileSPJAPI(APIView):
    @validate_serializer(CompileSPJSerializer)
    def post(self, request):
        data = request.data
        spj_version = rand_str(8)
        error = SPJCompiler(data["spj_code"], spj_version, data["spj_language"]).compile_spj()
        if error:
            return self.error(error)
        else:
            return self.success()


class ProblemTagAdminAPI(APIView):
    @problem_permission_required
    def get(self, request):
        tag_id = request.GET.get("id")
        if tag_id is not None:
            try:
                tag = ProblemTag.objects.annotate(problem_count=Count("problem", distinct=True)).get(id=tag_id)
            except ProblemTag.DoesNotExist:
                return self.error("Tag does not exist")
            return self.success(ProblemTagAdminSerializer(tag).data)

        keyword = request.GET.get("keyword")
        include_inactive = request.GET.get("include_inactive") == "true"
        only_used = request.GET.get("only_used") == "true"
        queryset = ProblemTag.objects.all()
        if not include_inactive:
            queryset = queryset.filter(is_active=True)
        if keyword:
            cleaned_keyword = clean_tag_name(keyword)
            queryset = queryset.filter(Q(name__icontains=cleaned_keyword) |
                                       Q(normalized_name__icontains=cleaned_keyword.lower()))
        queryset = queryset.annotate(problem_count=Count("problem", distinct=True))
        if only_used:
            queryset = queryset.filter(problem_count__gt=0)
        queryset = queryset.order_by("rank", "name", "id")
        return self.success(ProblemTagAdminSerializer(queryset, many=True).data)

    @problem_permission_required
    @validate_serializer(UpsertProblemTagSerializer)
    def post(self, request):
        data = request.data
        normalized_name = clean_tag_name(data["name"]).lower()
        matched_tag = None
        for tag in ProblemTag.objects.all().order_by("rank", "id"):
            normalized_candidates = [tag.normalized_name or clean_tag_name(tag.name).lower()]
            normalized_candidates.extend(clean_tag_name(alias).lower() for alias in (tag.aliases or []))
            if normalized_name in normalized_candidates:
                matched_tag = tag
                break
        if matched_tag is None:
            matched_tag = ProblemTag(name=data["name"])
            matched_tag.aliases = clean_tag_aliases(data.get("aliases", []), canonical_name=data["name"])
            matched_tag.is_active = data.get("is_active", True)
            matched_tag.rank = data.get("rank", matched_tag.rank or 0)
            matched_tag.description = data.get("description")
            matched_tag.category = data.get("category", "topic")
            normalize_problem_tag_instance(matched_tag)
            matched_tag.save()
        else:
            alias_candidates = list(matched_tag.aliases or [])
            if data["name"] != matched_tag.name and data["name"] not in alias_candidates:
                alias_candidates.append(data["name"])
            alias_candidates.extend(data.get("aliases", []))
            matched_tag.aliases = clean_tag_aliases(alias_candidates, canonical_name=matched_tag.name)
            matched_tag.is_active = data.get("is_active", matched_tag.is_active)
            matched_tag.rank = data.get("rank", matched_tag.rank)
            if "description" in data:
                matched_tag.description = data.get("description")
            if "category" in data:
                matched_tag.category = data["category"]
            normalize_problem_tag_instance(matched_tag)
            matched_tag.save()
        matched_tag = ProblemTag.objects.annotate(problem_count=Count("problem", distinct=True)).get(id=matched_tag.id)
        return self.success(ProblemTagAdminSerializer(matched_tag).data)

    @problem_permission_required
    @validate_serializer(UpsertProblemTagSerializer)
    def put(self, request):
        tag_id = request.data.get("id")
        if not tag_id:
            return self.error("Tag id is required")
        try:
            tag = ProblemTag.objects.get(id=tag_id)
        except ProblemTag.DoesNotExist:
            return self.error("Tag does not exist")
        normalized_name = clean_tag_name(request.data["name"]).lower()
        for other_tag in ProblemTag.objects.exclude(id=tag.id):
            normalized_candidates = [other_tag.normalized_name or clean_tag_name(other_tag.name).lower()]
            normalized_candidates.extend(clean_tag_name(alias).lower() for alias in (other_tag.aliases or []))
            if normalized_name in normalized_candidates:
                return self.error("Tag name conflicts with an existing tag", "invalid-tags")
        tag.name = request.data["name"]
        tag.aliases = clean_tag_aliases(request.data.get("aliases", []), canonical_name=request.data["name"])
        tag.is_active = request.data.get("is_active", tag.is_active)
        tag.rank = request.data.get("rank", tag.rank)
        tag.description = request.data.get("description")
        if "category" in request.data:
            tag.category = request.data["category"]
        normalize_problem_tag_instance(tag)
        tag.save()
        tag = ProblemTag.objects.annotate(problem_count=Count("problem", distinct=True)).get(id=tag.id)
        return self.success(ProblemTagAdminSerializer(tag).data)

    @problem_permission_required
    def delete(self, request):
        tag_id = request.GET.get("id")
        if not tag_id:
            return self.error("Tag id is required")
        try:
            tag = ProblemTag.objects.get(id=tag_id)
        except ProblemTag.DoesNotExist:
            return self.error("Tag does not exist")
        delete_problem_tag(tag)
        return self.success()


class ProblemTagAuditAPI(APIView):
    @problem_permission_required
    def get(self, request):
        try:
            low_frequency_threshold = int(request.GET.get("low_frequency_threshold", 2))
        except ValueError:
            low_frequency_threshold = 2
        if low_frequency_threshold < 1:
            low_frequency_threshold = 1
        return self.success(serialize_problem_tag_audit(low_frequency_threshold=low_frequency_threshold))


class ProblemTagMergeAPI(APIView):
    @problem_permission_required
    @validate_serializer(MergeProblemTagSerializer)
    def post(self, request):
        target_tag_id = request.data["target_tag_id"]
        source_tag_ids = request.data["source_tag_ids"]
        try:
            target_tag = ProblemTag.objects.get(id=target_tag_id)
        except ProblemTag.DoesNotExist:
            return self.error("Target tag does not exist")

        source_tags = list(ProblemTag.objects.filter(id__in=source_tag_ids).order_by("rank", "name", "id"))
        if len(source_tags) != len(source_tag_ids):
            return self.error("One or more source tags do not exist")

        merged_tag = merge_problem_tags(target_tag, source_tags)
        merged_tag = ProblemTag.objects.annotate(problem_count=Count("problem", distinct=True)).get(id=merged_tag.id)
        return self.success(ProblemTagAdminSerializer(merged_tag).data)


class ProblemBase(APIView):
    def common_checks(self, request):
        data = request.data
        if data["spj"]:
            if not data["spj_language"] or not data["spj_code"]:
                return "Invalid spj"
            if not data["spj_compile_ok"]:
                return "SPJ code must be compiled successfully"
            data["spj_version"] = hashlib.md5(
                (data["spj_language"] + ":" + data["spj_code"]).encode("utf-8")).hexdigest()
        else:
            data["spj_language"] = None
            data["spj_code"] = None
        if data["rule_type"] == ProblemRuleType.OI:
            total_score = 0
            for item in data["test_case_score"]:
                if item["score"] <= 0:
                    return "Invalid score"
                else:
                    total_score += item["score"]
            data["total_score"] = total_score
        data["languages"] = list(data["languages"])

    def sync_tags(self, problem, tags):
        cleaned_tags = [tag for tag in (tags or []) if clean_tag_name(tag)]
        if not cleaned_tags:
            # 未选择标签时回退到默认标签 toTag（与后台提示一致）
            assign_problem_tags(problem, [DEFAULT_PROBLEM_TAG], allow_create=True)
            return
        assign_problem_tags(problem, cleaned_tags, allow_create=False)

    def ensure_independent_test_case(self, problem):
        shared = Problem.objects.filter(test_case_id=problem.test_case_id).exclude(id=problem.id).exists()
        if not shared:
            return
        try:
            new_test_case_id = clone_test_case(problem.test_case_id)
        except FileNotFoundError:
            raise APIError("Test case does not exists")
        problem.test_case_id = new_test_case_id
        problem.save(update_fields=["test_case_id"])

    def pop_public_test_case_download_flag(self, data):
        return bool(data.pop("allow_public_test_case_download", False))

    def sync_public_test_case_download_flag(self, problem, enabled):
        self.ensure_independent_test_case(problem)
        try:
            set_public_test_case_download_flag(problem.test_case_id, enabled)
        except FileNotFoundError:
            raise APIError("Test case does not exists")

    def serialize_problem_admin_data(self, problem):
        data = ProblemAdminSerializer(problem).data
        data["allow_public_test_case_download"] = is_problem_public_test_case_download_enabled(problem)
        return data


class ProblemAPI(ProblemBase):
    @problem_permission_required
    @validate_serializer(CreateProblemSerializer)
    def post(self, request):
        data = request.data
        allow_public_test_case_download = self.pop_public_test_case_download_flag(data)
        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")
        if Problem.objects.filter(_id=_id, contest_id__isnull=True).exists():
            return self.error("Display ID already exists")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)

        # todo check filename and score info
        tags = data.pop("tags")
        data["created_by"] = request.user
        problem = Problem.objects.create(**data)
        try:
            self.sync_public_test_case_download_flag(problem, allow_public_test_case_download)
            self.sync_tags(problem, tags)
        except APIError as error:
            problem.delete()
            return self.error(error.msg, error.err)
        return self.success(self.serialize_problem_admin_data(problem))

    @problem_permission_required
    def get(self, request):
        problem_id = request.GET.get("id")
        rule_type = request.GET.get("rule_type")
        user = request.user
        if problem_id:
            try:
                problem = Problem.objects.get(id=problem_id)
                ensure_created_by(problem, request.user)
                return self.success(self.serialize_problem_admin_data(problem))
            except Problem.DoesNotExist:
                return self.error("Problem does not exist")

        problems = Problem.objects.filter(contest_id__isnull=True).order_by("-create_time")
        if rule_type:
            if rule_type not in ProblemRuleType.choices():
                return self.error("Invalid rule_type")
            else:
                problems = problems.filter(rule_type=rule_type)

        keyword = request.GET.get("keyword", "").strip()
        if keyword:
            problems = problems.filter(Q(title__icontains=keyword) | Q(_id__icontains=keyword))
        if not user.can_mgmt_all_problem():
            problems = problems.filter(created_by=user)
        return self.success(self.paginate_data(request, problems, ProblemAdminSerializer))

    @problem_permission_required
    @validate_serializer(EditProblemSerializer)
    def put(self, request):
        data = request.data
        allow_public_test_case_download = self.pop_public_test_case_download_flag(data)
        problem_id = data.pop("id")

        try:
            problem = Problem.objects.get(id=problem_id)
            ensure_created_by(problem, request.user)
        except Problem.DoesNotExist:
            return self.error("Problem does not exist")

        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")
        if Problem.objects.exclude(id=problem_id).filter(_id=_id, contest_id__isnull=True).exists():
            return self.error("Display ID already exists")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)
        # todo check filename and score info
        tags = data.pop("tags")
        data["languages"] = list(data["languages"])

        for k, v in data.items():
            setattr(problem, k, v)
        problem.save()
        try:
            self.sync_public_test_case_download_flag(problem, allow_public_test_case_download)
            self.sync_tags(problem, tags)
        except APIError as error:
            return self.error(error.msg, error.err)

        return self.success()

    @problem_permission_required
    def delete(self, request):
        id = request.GET.get("id")
        if not id:
            return self.error("Invalid parameter, id is required")
        try:
            problem = Problem.objects.get(id=id, contest_id__isnull=True)
        except Problem.DoesNotExist:
            return self.error("Problem does not exists")
        ensure_created_by(problem, request.user)
        # d = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        # if os.path.isdir(d):
        #     shutil.rmtree(d, ignore_errors=True)
        problem.delete()
        return self.success()


class PublicProblemOrderAPI(APIView):
    """公共题库（/problem）展示顺序编排。仅 superadmin 可读写。

    GET    -> 按当前展示顺序返回全部可见公共题
    POST   -> {"order": [problem_id, ...]} 全量重排（必须与当前可见集合一致）
    DELETE -> 清空编排，恢复按创建时间排序
    """

    def _visible_problems(self):
        return Problem.objects.filter(contest_id__isnull=True, visible=True)

    @super_admin_required
    def get(self, request):
        results = list(
            self._visible_problems()
            .order_by(F("sort_order").asc(nulls_last=True), "create_time", "id")
            .values("id", "_id", "title", "difficulty", "sort_order")
        )
        return self.success({"total": len(results), "results": results})

    @super_admin_required
    def post(self, request):
        order = request.data.get("order")
        if not isinstance(order, list) or not all(
                isinstance(item, int) and not isinstance(item, bool) for item in order):
            return self.error("Invalid order")
        if len(set(order)) != len(order):
            return self.error("Duplicate problem ids")

        with transaction.atomic():
            problems = {
                problem.id: problem
                for problem in self._visible_problems().select_for_update()
            }
            if set(problems) != set(order):
                return self.error("题库可见题目已变化，请刷新页面后重试")
            # Django 2.1 没有 bulk_update；逐行 save(update_fields=...) 不会碰 last_update_time
            for index, problem_id in enumerate(order, 1):
                problem = problems[problem_id]
                problem.sort_order = index
                problem.save(update_fields=["sort_order"])
        return self.success({"updated": len(order)})

    @super_admin_required
    def delete(self, request):
        updated = self._visible_problems().update(sort_order=None)
        return self.success({"updated": updated})


class ContestProblemAPI(ProblemBase):
    @validate_serializer(CreateContestProblemSerializer)
    def post(self, request):
        data = request.data
        allow_public_test_case_download = self.pop_public_test_case_download_flag(data)
        try:
            contest = Contest.objects.get(id=data.pop("contest_id"))
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        if data["rule_type"] != contest.rule_type:
            return self.error("Invalid rule type")

        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")

        if Problem.objects.filter(_id=_id, contest=contest).exists():
            return self.error("Duplicate Display id")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)

        # todo check filename and score info
        data["contest"] = contest
        tags = data.pop("tags")
        data["created_by"] = request.user
        problem = Problem.objects.create(**data)
        try:
            self.sync_public_test_case_download_flag(problem, allow_public_test_case_download)
            self.sync_tags(problem, tags)
        except APIError as error:
            problem.delete()
            return self.error(error.msg, error.err)
        return self.success(self.serialize_problem_admin_data(problem))

    def get(self, request):
        problem_id = request.GET.get("id")
        contest_id = request.GET.get("contest_id")
        user = request.user
        if problem_id:
            try:
                problem = Problem.objects.get(id=problem_id)
                ensure_created_by(problem.contest, user)
            except Problem.DoesNotExist:
                return self.error("Problem does not exist")
            return self.success(self.serialize_problem_admin_data(problem))

        if not contest_id:
            return self.error("Contest id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        problems = Problem.objects.filter(contest=contest).order_by("-create_time")
        if user.is_admin():
            problems = problems.filter(contest__created_by=user)
        keyword = request.GET.get("keyword")
        if keyword:
            problems = problems.filter(title__contains=keyword)
        # 管理后台始终显示全部题目（包括visible=false的），
        # 传入 visible_only=1 可只看可见题目
        if request.GET.get("visible_only") == "1":
            problems = problems.filter(visible=True)
        return self.success(self.paginate_data(request, problems, ProblemAdminSerializer))

    @validate_serializer(EditContestProblemSerializer)
    def put(self, request):
        data = request.data
        user = request.user
        allow_public_test_case_download = self.pop_public_test_case_download_flag(data)

        try:
            contest = Contest.objects.get(id=data.pop("contest_id"))
            ensure_created_by(contest, user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        if data["rule_type"] != contest.rule_type:
            return self.error("Invalid rule type")

        problem_id = data.pop("id")

        try:
            problem = Problem.objects.get(id=problem_id, contest=contest)
        except Problem.DoesNotExist:
            return self.error("Problem does not exist")

        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")
        if Problem.objects.exclude(id=problem_id).filter(_id=_id, contest=contest).exists():
            return self.error("Display ID already exists")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)
        # todo check filename and score info
        tags = data.pop("tags")
        data["languages"] = list(data["languages"])

        for k, v in data.items():
            setattr(problem, k, v)
        problem.save()
        try:
            self.sync_public_test_case_download_flag(problem, allow_public_test_case_download)
            self.sync_tags(problem, tags)
        except APIError as error:
            return self.error(error.msg, error.err)
        return self.success()

    def delete(self, request):
        id = request.GET.get("id")
        if not id:
            return self.error("Invalid parameter, id is required")
        try:
            problem = Problem.objects.get(id=id, contest_id__isnull=False)
        except Problem.DoesNotExist:
            return self.error("Problem does not exists")
        ensure_created_by(problem.contest, request.user)
        if Submission.objects.filter(problem=problem).exists():
            return self.error("Can't delete the problem as it has submissions")
        # d = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        # if os.path.isdir(d):
        #    shutil.rmtree(d, ignore_errors=True)
        problem.delete()
        return self.success()


class BatchUpdateContestProblemLanguagesAPI(APIView):
    @validate_serializer(BatchUpdateContestProblemLanguagesSerializer)
    def post(self, request):
        data = request.data
        try:
            contest = Contest.objects.get(id=data["contest_id"])
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        languages = list(dict.fromkeys(data["languages"]))
        if len(languages) == 0:
            return self.error("At least one language is required")

        updated_count = Problem.objects.filter(contest=contest).update(languages=languages)
        return self.success({"updated_count": updated_count})


class BatchUpdateProblemAPI(APIView):
    @problem_permission_required
    @validate_serializer(BatchUpdateProblemTagsSerializer)
    def put(self, request):
        user = request.user
        if not user.can_mgmt_all_problem():
            return self.error("No permission to batch update problems")

        data = request.data
        problem_ids = list(dict.fromkeys(data["problem_ids"]))
        operation = data["operation"]
        incoming_tags = [clean_tag_name(tag) for tag in (data.get("tags") or [])]
        incoming_tags = [tag for tag in incoming_tags if tag]

        if operation in ("append", "remove") and len(incoming_tags) == 0:
            return self.error("At least one tag is required")

        problems = list(Problem.objects.filter(id__in=problem_ids, contest_id__isnull=True))
        if len(problems) == 0:
            return self.error("No valid problems found")

        fallback_tag, _ = ProblemTag.objects.get_or_create(
            normalized_name="totag",
            defaults={"name": "toTag", "aliases": [], "is_active": True}
        )
        if not fallback_tag.is_active:
            fallback_tag.is_active = True
            fallback_tag.save(update_fields=["is_active"])

        updated = 0
        for problem in problems:
            current_tags = [tag.name for tag in problem.tags.all()]

            if operation == "replace":
                next_tags = list(dict.fromkeys(incoming_tags))
            elif operation == "append":
                merged = list(current_tags)
                existing = {clean_tag_name(tag).lower() for tag in merged}
                for tag in incoming_tags:
                    key = clean_tag_name(tag).lower()
                    if key and key not in existing:
                        existing.add(key)
                        merged.append(tag)
                next_tags = merged
            else:
                remove_set = {clean_tag_name(tag).lower() for tag in incoming_tags}
                next_tags = [tag for tag in current_tags if clean_tag_name(tag).lower() not in remove_set]

            if len(next_tags) == 0:
                next_tags = [fallback_tag.name]

            try:
                assign_problem_tags(problem, next_tags, allow_create=True)
                updated += 1
            except APIError as error:
                return self.error(error.msg, error.err)

        return self.success({"updated_count": updated})

    @problem_permission_required
    @validate_serializer(BatchUpdateProblemSourceSerializer)
    def post(self, request):
        user = request.user
        if not user.can_mgmt_all_problem():
            return self.error("No permission to batch update problems")

        data = request.data
        problem_ids = list(dict.fromkeys(data["problem_ids"]))
        source = data.get("source")
        if source is None:
            source = ""

        updated_count = Problem.objects.filter(id__in=problem_ids, contest_id__isnull=True).update(source=source)
        return self.success({"updated_count": updated_count})


class MakeContestProblemPublicAPIView(APIView):
    @validate_serializer(ContestProblemMakePublicSerializer)
    @problem_permission_required
    def post(self, request):
        data = request.data
        display_id = data.get("display_id")
        if Problem.objects.filter(_id=display_id, contest_id__isnull=True).exists():
            return self.error("Duplicate display ID")

        try:
            problem = Problem.objects.get(id=data["id"])
        except Problem.DoesNotExist:
            return self.error("Problem does not exist")

        if not problem.contest or problem.is_public:
            return self.error("Already be a public problem")
        problem.is_public = True
        problem.save()
        # https://docs.djangoproject.com/en/1.11/topics/db/queries/#copying-model-instances
        tags = problem.tags.all()
        problem.pk = None
        problem.contest = None
        problem._id = display_id
        try:
            problem.test_case_id = clone_test_case(problem.test_case_id)
        except FileNotFoundError:
            return self.error("Test case does not exists")
        problem.visible = False
        problem.submission_number = problem.accepted_number = 0
        problem.statistic_info = {}
        problem.save()
        problem.tags.set(tags)
        return self.success()


class AddContestProblemAPI(APIView):
    @validate_serializer(AddContestProblemSerializer)
    def post(self, request):
        data = request.data
        try:
            contest = Contest.objects.get(id=data["contest_id"])
            problem = Problem.objects.get(id=data["problem_id"])
        except (Contest.DoesNotExist, Problem.DoesNotExist):
            return self.error("Contest or Problem does not exist")

        if contest.status == ContestStatus.CONTEST_ENDED:
            return self.error("Contest has ended")
        if Problem.objects.filter(contest=contest, _id=data["display_id"]).exists():
            return self.error("Duplicate display id in this contest")

        tags = problem.tags.all()
        problem.pk = None
        problem.contest = contest
        problem.is_public = True
        try:
            problem.test_case_id = clone_test_case(problem.test_case_id)
        except FileNotFoundError:
            return self.error("Test case does not exists")
        problem.visible = True
        problem._id = request.data["display_id"]
        problem.submission_number = problem.accepted_number = 0
        problem.statistic_info = {}
        problem.save()
        problem.tags.set(tags)
        return self.success()


class ExportProblemAPI(APIView):
    def choose_answers(self, user, problem):
        ret = []
        for item in problem.languages:
            submission = Submission.objects.filter(problem=problem,
                                                   user_id=user.id,
                                                   language=item,
                                                   result=JudgeStatus.ACCEPTED).order_by("-create_time").first()
            if submission:
                ret.append({"language": submission.language, "code": submission.code})
        return ret

    def process_one_problem(self, zip_file, user, problem, index):
        info = ExportProblemSerializer(problem).data
        info["answers"] = self.choose_answers(user, problem=problem)
        compression = zipfile.ZIP_DEFLATED
        zip_file.writestr(zinfo_or_arcname=f"{index}/problem.json",
                          data=json.dumps(info, indent=4),
                          compress_type=compression)
        problem_test_case_dir = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        with open(os.path.join(problem_test_case_dir, "info")) as f:
            info = json.load(f)
        for k, v in info["test_cases"].items():
            zip_file.write(filename=os.path.join(problem_test_case_dir, v["input_name"]),
                           arcname=f"{index}/testcase/{v['input_name']}",
                           compress_type=compression)
            if not info["spj"]:
                zip_file.write(filename=os.path.join(problem_test_case_dir, v["output_name"]),
                               arcname=f"{index}/testcase/{v['output_name']}",
                               compress_type=compression)

    @validate_serializer(ExportProblemRequestSerialzier)
    def get(self, request):
        problems = Problem.objects.filter(id__in=request.data["problem_id"])
        for problem in problems:
            if problem.contest:
                ensure_created_by(problem.contest, request.user)
            else:
                ensure_created_by(problem, request.user)
        path = f"/tmp/{rand_str()}.zip"
        with zipfile.ZipFile(path, "w") as zip_file:
            for index, problem in enumerate(problems):
                self.process_one_problem(zip_file=zip_file, user=request.user, problem=problem, index=index + 1)
        delete_files.send_with_options(args=(path,), delay=300_000)
        resp = FileResponse(open(path, "rb"))
        resp["Content-Type"] = "application/zip"
        resp["Content-Disposition"] = "attachment;filename=problem-export.zip"
        return resp


class ImportProblemAPI(CSRFExemptAPIView, TestCaseZipProcessor):
    request_parsers = ()

    def post(self, request):
        form = UploadProblemForm(request.POST, request.FILES)
        if form.is_valid():
            file = form.cleaned_data["file"]
            tmp_file = f"/tmp/{rand_str()}.zip"
            with open(tmp_file, "wb") as f:
                for chunk in file:
                    f.write(chunk)
        else:
            return self.error("Upload failed")
        try:
            return self._import_problems(tmp_file, request.user)
        finally:
            try:
                os.remove(tmp_file)
            except OSError:
                pass

    def _import_problems(self, tmp_file, user):
        """先全量预检（格式/语言/题号重复/tag），全部通过后再落库。"""
        prepared = []
        seen_display_ids = set()
        try:
            with zipfile.ZipFile(tmp_file, "r") as zip_file:
                name_list = zip_file.namelist()
                count = 0
                for item in name_list:
                    if "/problem.json" in item:
                        count += 1
                for i in range(1, count + 1):
                    with zip_file.open(f"{i}/problem.json") as f:
                        problem_info = json.load(f)
                    serializer = ImportProblemSerializer(data=problem_info)
                    if not serializer.is_valid():
                        return self.error(f"Invalid problem format, error is {serializer.errors}")
                    problem_info = serializer.data
                    for item in problem_info["template"].keys():
                        if item not in SysOptions.language_names:
                            return self.error(f"Unsupported language {item}")

                    display_id = problem_info["display_id"][:24]
                    problem_info["display_id"] = display_id
                    if display_id in seen_display_ids:
                        return self.error(f"Duplicate display id in import file: {display_id}",
                                          "duplicate-display-id")
                    seen_display_ids.add(display_id)
                    for k, v in problem_info["template"].items():
                        problem_info["template"][k] = build_problem_template(v["prepend"], v["template"],
                                                                             v["append"])

                    if not self.filter_name_list(name_list, spj=problem_info["spj"] is not None,
                                                 dir=f"{i}/testcase/"):
                        return self.error(f"Problem {display_id}: Empty test case", "invalid-test-case")
                    resolved_tags, invalid_tags, _ = resolve_problem_tags(
                        problem_info["tags"], allow_create=False)
                    if invalid_tags:
                        return self.error(
                            f"Problem {display_id}: Unknown tags: {', '.join(invalid_tags)}", "invalid-tags")
                    if not resolved_tags:
                        return self.error(
                            f"Problem {display_id}: At least one valid tag is required", "invalid-tags")

                    prepared.append({
                        "index": i,
                        "problem_info": problem_info,
                        "spj": problem_info["spj"] is not None,
                        "rule_type": problem_info["rule_type"],
                        "test_case_score": problem_info["test_case_score"],
                        "resolved_tags": resolved_tags,
                    })
        except (zipfile.BadZipFile, KeyError, ValueError, TypeError) as error:
            return self.error(f"Parse import file error: {error}")

        if prepared:
            existing = sorted(Problem.objects.filter(
                contest_id__isnull=True, _id__in=seen_display_ids
            ).values_list("_id", flat=True))
            if existing:
                return self.error(f"Problem display id already exists: {', '.join(existing)}",
                                  "duplicate-display-id")

        created_test_case_ids = []
        try:
            with transaction.atomic():
                for item in prepared:
                    i = item["index"]
                    problem_info = item["problem_info"]
                    spj = item["spj"]
                    rule_type = item["rule_type"]
                    test_case_score = item["test_case_score"]
                    # process test case
                    _, test_case_id = self.process_zip(tmp_file, spj=spj, dir=f"{i}/testcase/")
                    created_test_case_ids.append(test_case_id)

                    problem_obj = Problem.objects.create(_id=problem_info["display_id"],
                                                         title=problem_info["title"],
                                                         description=problem_info["description"]["value"],
                                                         input_description=problem_info["input_description"][
                                                             "value"],
                                                         output_description=problem_info["output_description"][
                                                             "value"],
                                                         hint=problem_info["hint"]["value"],
                                                         test_case_score=test_case_score if test_case_score else [],
                                                         time_limit=problem_info["time_limit"],
                                                         memory_limit=problem_info["memory_limit"],
                                                         samples=problem_info["samples"],
                                                         template=problem_info["template"],
                                                         rule_type=rule_type,
                                                         source=problem_info["source"],
                                                         spj=spj,
                                                         spj_code=problem_info["spj"]["code"] if spj else None,
                                                         spj_language=problem_info["spj"][
                                                             "language"] if spj else None,
                                                         spj_version=rand_str(8) if spj else "",
                                                         languages=SysOptions.language_names,
                                                         created_by=user,
                                                         visible=False,
                                                         difficulty=Difficulty.MID,
                                                         total_score=sum(item["score"] for item in test_case_score)
                                                         if rule_type == ProblemRuleType.OI else 0,
                                                         test_case_id=test_case_id
                                                         )
                    problem_obj.tags.set(item["resolved_tags"])
                    try:
                        set_public_test_case_download_flag(
                            problem_obj.test_case_id,
                            problem_info.get("allow_public_test_case_download", False)
                        )
                    except FileNotFoundError:
                        raise APIError("Test case does not exists")
        except APIError as error:
            cleanup_test_case_dirs(created_test_case_ids)
            return self.error(error.msg, error.err or "error")
        except Exception:
            cleanup_test_case_dirs(created_test_case_ids)
            raise
        return self.success({"import_count": len(prepared)})


class FPSProblemImport(CSRFExemptAPIView):
    request_parsers = ()

    def _create_problem(self, problem_data, creator):
        if problem_data["time_limit"]["unit"] == "ms":
            time_limit = problem_data["time_limit"]["value"]
        else:
            time_limit = problem_data["time_limit"]["value"] * 1000
        template = {}
        prepend = {}
        append = {}
        for t in problem_data["prepend"]:
            prepend[t["language"]] = t["code"]
        for t in problem_data["append"]:
            append[t["language"]] = t["code"]
        for t in problem_data["template"]:
            our_lang = lang = t["language"]
            if lang == "Python":
                our_lang = "Python3"
            template[our_lang] = TEMPLATE_BASE.format(prepend.get(lang, ""), t["code"], append.get(lang, ""))
        spj = problem_data["spj"] is not None
        _id = f"fps-{rand_str(4)}"
        while Problem.objects.filter(contest_id__isnull=True, _id=_id).exists():
            _id = f"fps-{rand_str(4)}"
        problem = Problem.objects.create(_id=_id,
                         title=problem_data["title"],
                         description=problem_data["description"],
                         input_description=problem_data["input"],
                         output_description=problem_data["output"],
                         hint=problem_data["hint"],
                         test_case_score=problem_data["test_case_score"],
                         time_limit=time_limit,
                         memory_limit=problem_data["memory_limit"]["value"],
                         samples=problem_data["samples"],
                         template=template,
                         rule_type=ProblemRuleType.ACM,
                         source=problem_data.get("source", ""),
                         spj=spj,
                         spj_code=problem_data["spj"]["code"] if spj else None,
                         spj_language=problem_data["spj"]["language"] if spj else None,
                         spj_version=rand_str(8) if spj else "",
                         visible=True,
                         languages=SysOptions.language_names,
                         created_by=creator,
                         difficulty=Difficulty.MID,
                         test_case_id=problem_data["test_case_id"])
        set_public_test_case_download_flag(problem.test_case_id, False)

    def _preflight_problems(self, problems):
        for index, problem in enumerate(problems, 1):
            spj = problem.get("spj") is not None
            test_cases = problem.get("test_cases") or []
            for ci, item in enumerate(test_cases, 1):
                input_content = item.get("input")
                output_content = item.get("output")
                if not isinstance(input_content, str):
                    return f"Parse FPS file error: problem {index} test case {ci} is missing input"
                if not spj and not isinstance(output_content, str):
                    return f"Parse FPS file error: problem {index} test case {ci} is missing output"
            for img in problem.get("images") or []:
                if not isinstance(img.get("src"), str) or not img.get("src") or img.get("blob") is None:
                    return f"Parse FPS file error: problem {index} has invalid image"
            for field in ("template", "append", "prepend"):
                for t in problem.get(field) or []:
                    if not isinstance(t, dict) or "language" not in t or "code" not in t:
                        return f"Parse FPS file error: problem {index} has invalid {field}"
            predicted = copy.deepcopy(problem)
            predicted["test_case_score"] = [
                {"score": 0, "input_name": f"{ci}.in",
                 "output_name": "" if spj else f"{ci}.out"}
                for ci in range(1, len(test_cases) + 1)
            ]
            s = FPSProblemSerializer(data=predicted)
            if not s.is_valid():
                return f"Parse FPS file error: {s.errors}"
        return None

    def post(self, request):
        form = UploadProblemForm(request.POST, request.FILES)
        if form.is_valid():
            file = form.cleaned_data["file"]
            try:
                with tempfile.NamedTemporaryFile("wb") as tf:
                    for chunk in file.chunks(4096):
                        tf.file.write(chunk)

                    tf.file.flush()
                    os.fsync(tf.file)

                    problems = FPSParser(tf.name).parse()
            except Exception as error:
                return self.error(f"Parse upload file error: {error}")
        else:
            return self.error("Parse upload file error")

        preflight_error = self._preflight_problems(problems)
        if preflight_error:
            return self.error(preflight_error)

        helper = FPSHelper()
        created_test_case_ids = []
        created_upload_files = []
        try:
            with transaction.atomic():
                for _problem in problems:
                    test_case_id = rand_str()
                    test_case_dir = os.path.join(settings.TEST_CASE_DIR, test_case_id)
                    os.mkdir(test_case_dir)
                    created_test_case_ids.append(test_case_id)
                    score = []
                    for item in helper.save_test_case(_problem, test_case_dir)["test_cases"].values():
                        score.append({"score": 0, "input_name": item["input_name"],
                                      "output_name": item.get("output_name") or ""})
                    before_upload_files = set(os.listdir(settings.UPLOAD_DIR)) if _problem.get("images") else set()
                    try:
                        problem_data = helper.save_image(_problem, settings.UPLOAD_DIR,
                                                         settings.UPLOAD_PREFIX)
                    finally:
                        if _problem.get("images"):
                            for name in set(os.listdir(settings.UPLOAD_DIR)) - before_upload_files:
                                created_upload_files.append(os.path.join(settings.UPLOAD_DIR, name))
                    s = FPSProblemSerializer(data=problem_data)
                    if not s.is_valid():
                        raise APIError(f"Parse FPS file error: {s.errors}")
                    problem_data = s.data
                    problem_data["test_case_id"] = test_case_id
                    problem_data["test_case_score"] = score
                    self._create_problem(problem_data, request.user)
        except APIError as error:
            cleanup_test_case_dirs(created_test_case_ids)
            for path in created_upload_files:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return self.error(error.msg, error.err or "error")
        except Exception:
            cleanup_test_case_dirs(created_test_case_ids)
            for path in created_upload_files:
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise
        return self.success({"import_count": len(problems)})


# ========== Course / Chapter / Problem Management ==========

from ..models import Course, Chapter, ChapterProblem
from ..serializers import (
    CourseSerializer, ChapterSerializer, ChapterProblemSerializer,
    CourseCreateSerializer, CourseEditSerializer,
    ChapterCreateSerializer, ChapterEditSerializer,
    ChapterProblemCreateSerializer, ChapterProblemEditSerializer,
    ChapterProblemMoveSerializer,
)


class CourseAdminAPI(APIView):
    """教材管理 API"""

    @admin_role_required
    def get(self, request):
        course_id = request.GET.get("id")
        if course_id:
            try:
                course = Course.objects.get(id=course_id)
                return self.success(CourseSerializer(course).data)
            except Course.DoesNotExist:
                return self.error("教材不存在")
        courses = Course.objects.all().order_by("order", "id")
        return self.success(CourseSerializer(courses, many=True).data)

    @validate_serializer(CourseCreateSerializer)
    @admin_role_required
    def post(self, request):
        data = request.data
        course = Course.objects.create(
            title=data["title"],
            description=data.get("description", ""),
            visible=data.get("visible", True),
            order=data.get("order", 0),
        )
        # 自动创建配套的隐藏OI比赛（10年有效期，用于提交/AC跟踪）
        from datetime import timedelta
        from django.utils import timezone
        from contest.models import Contest
        contest = Contest.objects.create(
            title=f"[教材] {course.title}",
            description=f"教材「{course.title}」配套题库",
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(days=365 * 10),
            rule_type="OI",
            visible=True,
            password=None,
            created_by=request.user,
            real_time_rank=False,
        )
        course.contest_id = contest.id
        course.save(update_fields=["contest_id"])
        return self.success(CourseSerializer(course).data)

    @validate_serializer(CourseEditSerializer)
    @admin_role_required
    def put(self, request):
        data = request.data
        try:
            course = Course.objects.get(id=data["id"])
        except Course.DoesNotExist:
            return self.error("教材不存在")
        course.title = data["title"]
        course.description = data.get("description", "")
        course.visible = data.get("visible", True)
        course.order = data.get("order", 0)
        course.save()
        return self.success(CourseSerializer(course).data)

    @admin_role_required
    def delete(self, request):
        course_id = request.GET.get("id")
        if not course_id:
            return self.error("缺少教材ID")
        try:
            course = Course.objects.get(id=course_id)
        except Course.DoesNotExist:
            return self.error("教材不存在")

        # 统计级联删除范围
        chapters = Chapter.objects.filter(course=course).order_by("order", "id")
        chapter_count = chapters.count()
        problem_count = ChapterProblem.objects.filter(chapter__course=course).count()
        has_contest = bool(course.contest_id)

        # 未确认时返回预览信息
        if not request.GET.get("confirm") == "true":
            return self.success({
                "course": {
                    "id": course.id,
                    "title": course.title,
                },
                "cascade": {
                    "chapters": chapter_count,
                    "chapter_list": [{"id": ch.id, "title": ch.title} for ch in chapters],
                    "problems": problem_count,
                    "contest": has_contest,
                },
                "message": f"将删除教材「{course.title}」及其 {chapter_count} 个章节、{problem_count} 道题目关联"
                           + ("、配套课堂题库" if has_contest else "")
                           + "，此操作不可撤销",
            })

        # 确认后执行级联删除
        # 1. 删除关联的比赛（绕过 "运行中的实验无法删除" 限制）
        if has_contest:
            from django.db import connection
            from problem.models import Problem
            Problem.objects.filter(contest_id=course.contest_id).update(contest_id=None)
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM contest WHERE id = %s", [course.contest_id])

        # 2. 删除教材（CASCADE: chapters → chapter_problems）
        course.delete()
        return self.success({
            "message": "删除成功",
            "deleted": {
                "course": course.title,
                "chapters": chapter_count,
                "problems": problem_count,
                "contest": has_contest,
            },
        })


class ChapterAdminAPI(APIView):
    """章节管理 API"""

    @admin_role_required
    def get(self, request):
        course_id = request.GET.get("course_id")
        if not course_id:
            return self.error("缺少教材ID")
        chapters = Chapter.objects.filter(course_id=course_id).order_by("order", "id")
        return self.success(ChapterSerializer(chapters, many=True).data)

    @validate_serializer(ChapterCreateSerializer)
    @admin_role_required
    def post(self, request):
        data = request.data
        try:
            course = Course.objects.get(id=data["course_id"])
        except Course.DoesNotExist:
            return self.error("教材不存在")
        chapter = Chapter.objects.create(
            course=course,
            title=data["title"],
            visible=data.get("visible", True),
            order=data.get("order", 0),
        )
        return self.success(ChapterSerializer(chapter).data)

    @validate_serializer(ChapterEditSerializer)
    @admin_role_required
    def put(self, request):
        data = request.data
        try:
            chapter = Chapter.objects.get(id=data["id"])
        except Chapter.DoesNotExist:
            return self.error("章节不存在")
        if "title" in data:
            chapter.title = data["title"]
        if "visible" in data:
            chapter.visible = data["visible"]
        if "order" in data:
            chapter.order = data["order"]
        chapter.save()
        return self.success(ChapterSerializer(chapter).data)

    @admin_role_required
    def delete(self, request):
        chapter_id = request.GET.get("id")
        course_id = request.GET.get("course_id")
        if not chapter_id:
            return self.error("缺少章节ID")
        try:
            chapter = Chapter.objects.get(id=chapter_id)
            chapter.delete()
            return self.success("删除成功")
        except Chapter.DoesNotExist:
            return self.error("章节不存在")


class ChapterProblemAdminAPI(APIView):
    """章节题目管理 API"""

    @admin_role_required
    def get(self, request):
        course_id = request.GET.get("course_id")
        chapter_id = request.GET.get("chapter_id")
        if not chapter_id:
            return self.error("缺少章节ID")
        problems = ChapterProblem.objects.filter(chapter_id=chapter_id).order_by("order", "id")
        return self.success(ChapterProblemSerializer(problems, many=True).data)

    @validate_serializer(ChapterProblemCreateSerializer)
    @admin_role_required
    def post(self, request):
        data = request.data
        try:
            chapter = Chapter.objects.get(id=data["chapter_id"], course_id=data["course_id"])
        except Chapter.DoesNotExist:
            return self.error("章节不存在")
        if ChapterProblem.objects.filter(chapter=chapter, display_id=data["display_id"]).exists():
            return self.error("该题目已在章节中")
        prob = ChapterProblem.objects.create(
            chapter=chapter,
            display_id=data["display_id"],
            type=data.get("type", "exercise"),
            order=data.get("order", 0),
        )
        return self.success(ChapterProblemSerializer(prob).data)

    @validate_serializer(ChapterProblemEditSerializer)
    @admin_role_required
    def put(self, request):
        data = request.data
        try:
            prob = ChapterProblem.objects.get(
                chapter_id=data["chapter_id"],
                chapter__course_id=data["course_id"],
                display_id=data["display_id"]
            )
        except ChapterProblem.DoesNotExist:
            return self.error("题目不存在于该章节")
        if "type" in data:
            prob.type = data["type"]
        if "order" in data:
            prob.order = data["order"]
        prob.save()
        return self.success(ChapterProblemSerializer(prob).data)

    @admin_role_required
    def delete(self, request):
        chapter_id = request.GET.get("chapter_id")
        course_id = request.GET.get("course_id")
        display_id = request.GET.get("display_id")
        if not all([chapter_id, display_id]):
            return self.error("缺少参数")
        try:
            prob = ChapterProblem.objects.get(
                chapter_id=chapter_id,
                chapter__course_id=course_id,
                display_id=display_id
            )
            prob.delete()
            return self.success("移除成功")
        except ChapterProblem.DoesNotExist:
            return self.error("题目不存在于该章节")


class MoveChapterProblemAdminAPI(APIView):
    """移动题目到其他章节"""

    @validate_serializer(ChapterProblemMoveSerializer)
    @admin_role_required
    def post(self, request):
        data = request.data
        try:
            prob = ChapterProblem.objects.get(
                chapter_id=data["from_chapter_id"],
                chapter__course_id=data["course_id"],
                display_id=data["display_id"]
            )
        except ChapterProblem.DoesNotExist:
            return self.error("题目不存在于源章节")
        try:
            target_chapter = Chapter.objects.get(
                id=data["to_chapter_id"],
                course_id=data["course_id"]
            )
        except Chapter.DoesNotExist:
            return self.error("目标章节不存在")
        if ChapterProblem.objects.filter(chapter=target_chapter, display_id=data["display_id"]).exists():
            return self.error("目标章节已包含该题目")
        prob.chapter = target_chapter
        prob.type = data.get("type", prob.type)
        prob.save()
        return self.success(ChapterProblemSerializer(prob).data)


class ProblemTitlesAdminAPI(APIView):
    """批量获取题目标题"""

    @admin_role_required
    def post(self, request):
        ids = request.data.get("ids", [])
        if not ids:
            return self.success({})
        from ..models import Problem
        problems = Problem.objects.filter(_id__in=ids).values("_id", "title")
        result = {p["_id"]: p["title"] for p in problems}
        return self.success(result)
