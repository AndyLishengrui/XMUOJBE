from utils.api import UsernameSerializer, serializers

from .models import Contest, ContestAnnouncement, ContestRuleType
from .models import ACMContestRank, OIContestRank


class CreateConetestSeriaizer(serializers.Serializer):
    title = serializers.CharField(max_length=128)
    description = serializers.CharField()
    start_time = serializers.DateTimeField()
    end_time = serializers.DateTimeField()
    rule_type = serializers.ChoiceField(choices=[ContestRuleType.ACM, ContestRuleType.OI])
    password = serializers.CharField(allow_blank=True, max_length=32)
    visible = serializers.BooleanField()
    real_time_rank = serializers.BooleanField()
    allowed_ip_ranges = serializers.ListField(child=serializers.CharField(max_length=32), allow_empty=True)
    is_exam = serializers.BooleanField(required=False, default=False)
    exam_users = serializers.ListField(child=serializers.CharField(max_length=150), required=False, default=list)
    # 全站锁定（仅超管可开）；默认关
    exam_global = serializers.BooleanField(required=False, default=False)
    show_problem_links = serializers.BooleanField(required=False, default=False)
    is_question_bank = serializers.BooleanField(required=False, default=False)


class EditConetestSeriaizer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField(max_length=128)
    description = serializers.CharField()
    start_time = serializers.DateTimeField()
    end_time = serializers.DateTimeField()
    password = serializers.CharField(allow_blank=True, allow_null=True, max_length=32)
    visible = serializers.BooleanField()
    real_time_rank = serializers.BooleanField()
    allowed_ip_ranges = serializers.ListField(child=serializers.CharField(max_length=32))
    is_exam = serializers.BooleanField(required=False)
    # 不给 default：老后台页不回传该字段时保持原值
    exam_users = serializers.ListField(child=serializers.CharField(max_length=150), required=False)
    # 不给 default：老后台页不回传该字段时保持原值
    exam_global = serializers.BooleanField(required=False)
    show_problem_links = serializers.BooleanField(required=False)
    # 不给 default：老后台页不回传该字段时保持原值，不会被重置成 False
    is_question_bank = serializers.BooleanField(required=False)


class ContestAdminSerializer(serializers.ModelSerializer):
    # need_real_name：比赛列表要显示「任课老师」的中文名（学生端筛选/识别用）
    created_by = UsernameSerializer(need_real_name=True)
    status = serializers.CharField()
    contest_type = serializers.CharField()

    class Meta:
        model = Contest
        fields = "__all__"


class ContestSerializer(ContestAdminSerializer):
    # 2026-12-16：列表页考试特化展示（置顶 + 醒目徽标）标记。
    # 由 ContestListAPI 在序列化前动态挂到对象上；不下发 exam_users。
    exam_for_me = serializers.SerializerMethodField()

    def get_exam_for_me(self, obj):
        return bool(getattr(obj, "exam_for_me", False))

    class Meta:
        model = Contest
        exclude = ("password", "visible", "allowed_ip_ranges", "show_problem_links",
                   "exam_users", "exam_global")


class ContestAnnouncementSerializer(serializers.ModelSerializer):
    created_by = UsernameSerializer()

    class Meta:
        model = ContestAnnouncement
        fields = "__all__"


class CreateContestAnnouncementSerializer(serializers.Serializer):
    contest_id = serializers.IntegerField()
    title = serializers.CharField(max_length=128)
    content = serializers.CharField()
    visible = serializers.BooleanField()


class EditContestAnnouncementSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField(max_length=128, required=False)
    content = serializers.CharField(required=False, allow_blank=True)
    visible = serializers.BooleanField(required=False)


class ContestPasswordVerifySerializer(serializers.Serializer):
    contest_id = serializers.IntegerField()
    password = serializers.CharField(max_length=30, required=True)


class ACMContestRankSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()

    class Meta:
        model = ACMContestRank
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        self.is_contest_admin = kwargs.pop("is_contest_admin", False)
        super().__init__(*args, **kwargs)

    def get_user(self, obj):
        return UsernameSerializer(obj.user, need_real_name=self.is_contest_admin).data


class OIContestRankSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    # 2026-12-09：OI 同分按完成时间排序，前端/导出直接展示
    finish_time = serializers.SerializerMethodField()
    elapsed_seconds = serializers.SerializerMethodField()

    class Meta:
        model = OIContestRank
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        self.is_contest_admin = kwargs.pop("is_contest_admin", False)
        super().__init__(*args, **kwargs)

    def get_user(self, obj):
        return UsernameSerializer(obj.user, need_real_name=self.is_contest_admin).data

    def get_finish_time(self, obj):
        finish_time = getattr(obj, "oi_finish_time", None)
        return finish_time.isoformat() if finish_time else None

    def get_elapsed_seconds(self, obj):
        return getattr(obj, "oi_elapsed_seconds", None)


class ACMContesHelperSerializer(serializers.Serializer):
    contest_id = serializers.IntegerField()
    problem_id = serializers.CharField()
    rank_id = serializers.IntegerField()
    checked = serializers.BooleanField()
