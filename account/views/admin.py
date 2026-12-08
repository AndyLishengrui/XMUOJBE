import os
import re
import xlsxwriter

from django.db import transaction, IntegrityError
from django.db.models import Q
from django.http import HttpResponse
from django.contrib.auth.hashers import make_password
from django.contrib import auth

from submission.models import Submission
from utils.api import APIView, validate_serializer
from utils.shortcuts import rand_str

from ..decorators import super_admin_required, admin_role_required
from ..models import AdminType, ProblemPermission, User, UserProfile
from ..serializers import EditUserSerializer, UserAdminSerializer, GenerateUserSerializer, ChangeUserpasswordSerializer
from ..serializers import ImportUserSeralizer, BatchResetPasswordSerializer, ResetUserPasswordSerializer


class UserAdminAPI(APIView):
    @validate_serializer(ImportUserSeralizer)
    @super_admin_required
    def post(self, request):
        """
        Import User
        """
        data = request.data["users"]

        user_list = []
        count = 0
        for user_data in data:
            if len(user_data) != 3 or len(user_data[0]) > 32:
                return self.error(f"Error occurred while processing data '{user_data}'")

            # check if user already exists
            user = User.objects.filter(username=user_data[0]).first()
            if user is not None:
                # already exists, update classroom(school)
                p = UserProfile.objects.get(user=user)
                p.school = user_data[2]
                p.save()
                count = count + 1
            else:
                #username real_name classroom(school)
                user_list.append(User(username=user_data[0],password=make_password('123456')))
        
        if not user_list:
            if count > 0:
                return self.success()
            else:
                return self.error('empty user list')
        else:
            try:
                with transaction.atomic():
                    ret = User.objects.bulk_create(user_list)
                    UserProfile.objects.bulk_create([UserProfile(user=user) for user in ret])

                    for user_data in data:
                        user = User.objects.get(username=user_data[0])
                        p = UserProfile.objects.get(user=user)
                        p.real_name = user_data[1]
                        p.school = user_data[2]
                        p.language = 'zh-CN'
                        p.save()

                return self.success()
            except IntegrityError as e:
                # Extract detail from exception message
                #    duplicate key value violates unique constraint "user_username_key"
                #    DETAIL:  Key (username)=(root11) already exists.
                return self.error(str(e).split("\n")[1])

    @validate_serializer(EditUserSerializer)
    @super_admin_required
    def put(self, request):
        """
        Edit user api
        """
        data = request.data
        try:
            user = User.objects.get(id=data["id"])
        except User.DoesNotExist:
            return self.error("User does not exist")
        if User.objects.filter(username=data["username"].lower()).exclude(id=user.id).exists():
            return self.error("Username already exists")
        if data.get("email"):
            if User.objects.filter(email=data["email"].lower()).exclude(id=user.id).exists():
                return self.error("Email already exists")

        pre_username = user.username
        user.username = data["username"].lower()
        user.email = data["email"].lower() if data.get("email") else None
        user.admin_type = data["admin_type"]
        user.is_disabled = data["is_disabled"]

        if data["admin_type"] == AdminType.ADMIN:
            user.problem_permission = data["problem_permission"]
        elif data["admin_type"] == AdminType.SUPER_ADMIN:
            user.problem_permission = ProblemPermission.ALL
        else:
            user.problem_permission = ProblemPermission.NONE

        if data["password"]:
            user.set_password(data["password"])

        if data["open_api"]:
            # Avoid reset user appkey after saving changes
            if not user.open_api:
                user.open_api_appkey = rand_str()
        else:
            user.open_api_appkey = None
        user.open_api = data["open_api"]

        if data["two_factor_auth"]:
            # Avoid reset user tfa_token after saving changes
            if not user.two_factor_auth:
                user.tfa_token = rand_str()
        else:
            user.tfa_token = None

        user.two_factor_auth = data["two_factor_auth"]

        user.save()
        if pre_username != user.username:
            Submission.objects.filter(username=pre_username).update(username=user.username)

        UserProfile.objects.filter(user=user).update(real_name=data["real_name"])
        return self.success(UserAdminSerializer(user).data)

    @admin_role_required
    def get(self, request):
        """
        User list api / Get user by id
        """
        user_id = request.GET.get("id")
        if user_id:
            try:
                user = User.objects.get(id=user_id)
            except User.DoesNotExist:
                return self.error("User does not exist")
            # Prevent non-super-admin from fetching a Super Admin's details
            if not request.user.is_super_admin() and user.is_super_admin():
                return self.error("User does not exist")
            return self.success(UserAdminSerializer(user).data)

        user = User.objects.all().order_by("-create_time")

        # Hide Super Admin accounts from Admin (non-Super-Admin) users
        if not request.user.is_super_admin():
            user = user.exclude(admin_type=AdminType.SUPER_ADMIN)

        keyword = request.GET.get("keyword", None)
        if keyword:
            user = user.filter(Q(username__icontains=keyword) |
                               Q(userprofile__real_name__icontains=keyword) |
                               Q(email__icontains=keyword))
        return self.success(self.paginate_data(request, user, UserAdminSerializer))

    @super_admin_required
    def delete(self, request):
        id = request.GET.get("id")
        if not id:
            return self.error("Invalid Parameter, id is required")
        ids = id.split(",")
        if str(request.user.id) in ids:
            return self.error("Current user can not be deleted")
        User.objects.filter(id__in=ids).delete()
        return self.success()


class GenerateUserAPI(APIView):
    @super_admin_required
    def get(self, request):
        """
        download users excel
        """
        file_id = request.GET.get("file_id")
        if not file_id:
            return self.error("Invalid Parameter, file_id is required")
        if not re.match(r"^[a-zA-Z0-9]+$", file_id):
            return self.error("Illegal file_id")
        file_path = f"/tmp/{file_id}.xlsx"
        if not os.path.isfile(file_path):
            return self.error("File does not exist")
        with open(file_path, "rb") as f:
            raw_data = f.read()
        os.remove(file_path)
        response = HttpResponse(raw_data)
        response["Content-Disposition"] = f"attachment; filename=users.xlsx"
        response["Content-Type"] = "application/xlsx"
        return response

    @validate_serializer(GenerateUserSerializer)
    @super_admin_required
    def post(self, request):
        """
        Generate User
        """
        data = request.data
        number_max_length = max(len(str(data["number_from"])), len(str(data["number_to"])))
        if number_max_length + len(data["prefix"]) + len(data["suffix"]) > 32:
            return self.error("Username should not more than 32 characters")
        if data["number_from"] > data["number_to"]:
            return self.error("Start number must be lower than end number")

        file_id = rand_str(8)
        filename = f"/tmp/{file_id}.xlsx"
        workbook = xlsxwriter.Workbook(filename)
        worksheet = workbook.add_worksheet()
        worksheet.set_column("A:B", 20)
        worksheet.write("A1", "Username")
        worksheet.write("B1", "Password")
        i = 1

        user_list = []
        for number in range(data["number_from"], data["number_to"] + 1):
            raw_password = rand_str(data["password_length"])
            user = User(username=f"{data['prefix']}{number}{data['suffix']}", password=make_password(raw_password))
            user.raw_password = raw_password
            user_list.append(user)

        try:
            with transaction.atomic():

                ret = User.objects.bulk_create(user_list)
                UserProfile.objects.bulk_create([UserProfile(user=user) for user in ret])
                for item in user_list:
                    worksheet.write_string(i, 0, item.username)
                    worksheet.write_string(i, 1, item.raw_password)
                    i += 1
                workbook.close()
                return self.success({"file_id": file_id})
        except IntegrityError as e:
            # Extract detail from exception message
            #    duplicate key value violates unique constraint "user_username_key"
            #    DETAIL:  Key (username)=(root11) already exists.
            return self.error(str(e).split("\n")[1])

class ChangeUserpasswordAPI(APIView):
    @validate_serializer(ChangeUserpasswordSerializer)
    @super_admin_required
    def post(self, request):
        data = request.data
        suffix = data["suffix"]
        match_type = data["match_type"]
        right_length = data["right_length"]
        target_name = data["target_name"]
        
        if match_type == "type_username":
            try:
                for user in User.objects.filter(username__contains=target_name):
                    newpass = suffix
                    if right_length > 0:
                        newpass = user.username[-right_length:] + suffix
                    user.set_password(newpass)
                    user.save()
                return self.success()
            except IntegrityError as e:
                return self.error(str(e).split("\n")[1])
        else:
            try:
                for userprofile in UserProfile.objects.filter(school__contains=target_name):
                    user = userprofile.user
                    newpass = suffix
                    if right_length > 0:
                        newpass = user.username[-right_length:] + suffix
                    user.set_password(newpass)
                    user.save()
                return self.success()
            except IntegrityError as e:
                return self.error(str(e).split("\n")[1])


class BatchResetPasswordAPI(APIView):
    @validate_serializer(BatchResetPasswordSerializer)
    @super_admin_required
    def post(self, request):
        """
        远程批量重置密码: 给定学号列表 + 固定密码
        POST /api/admin/batch_reset_password/
        body: {"users": ["学号1","学号2",...], "password": "新密码"}
        """
        data = request.data
        usernames = data["users"]
        new_password = data["password"]

        ok = 0
        missing = []

        for username in usernames:
            try:
                user = User.objects.get(username=username)
                user.set_password(new_password)
                user.save()
                ok += 1
            except User.DoesNotExist:
                missing.append(username)

        result = {"updated": ok, "missing": missing}
        return self.success(result)


class ResetUserPasswordAPI(APIView):
    @validate_serializer(ResetUserPasswordSerializer)
    @admin_role_required
    def post(self, request):
        """
        Reset a user's password.
        Super Admin: can reset any user's password.
        Admin: can reset their own password, and Regular Users' passwords
               (but not other Admin / Super Admin accounts).
        """
        data = request.data
        try:
            user = User.objects.get(id=data["user_id"])
        except User.DoesNotExist:
            return self.error("User does not exist")

        # Admin (non-super-admin) cannot reset passwords of OTHER admin-role users.
        # Resetting your own password is always allowed -- it is not a privilege
        # escalation, since you are already authenticated as that same user.
        if not request.user.is_super_admin() and user.is_admin_role() and user.id != request.user.id:
            return self.error("You do not have permission to reset this user's password")

        user.set_password(data["new_password"])
        user.save()
        return self.success()


class UserLookupAPI(APIView):
    """批量查询学号/用户名 → 姓名，供考试名单管理页显示；最多 2000 个。"""

    @admin_role_required
    def post(self, request):
        raw = request.data.get("usernames") or []
        if not isinstance(raw, list):
            return self.error("usernames must be a list")
        usernames = list(dict.fromkeys(str(x).strip() for x in raw if str(x).strip()))[:2000]
        users = User.objects.filter(username__in=usernames).select_related("userprofile")
        by_name = {}
        for u in users:
            real_name = ""
            try:
                real_name = u.userprofile.real_name or ""
            except UserProfile.DoesNotExist:
                pass
            by_name[u.username] = {
                "id": u.id,
                "username": u.username,
                "real_name": real_name,
                "admin_type": u.admin_type,
            }
        return self.success({
            "users": list(by_name.values()),
            "unknown": [name for name in usernames if name not in by_name],
        })
