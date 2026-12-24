"""考试看板的「任课老师 / 教学班」归属与权限（2026-12-24）。

老师提出：多个班级的期末考试共用一场考试时，看板要能按任课老师查看，
并让每位任课老师只看到自己班级的学生。

班级归属：
1. 比赛显式绑定了 ``Contest.teaching_classes`` → 以绑定为准；
2. 未绑定 → 自动推断：与该场名单 ``exam_users`` 有交集的教学班；
3. 两边都不属于的学生 = 「未分班」，只有比赛创建者/超管能看。

权限：
- 比赛创建者 / 超管：全部班级，可筛选，可管理；
- 关联班级的任课老师：只读，仅本班学生（后端强制过滤）；
- 其他管理员：拒绝（与旧的 ensure_created_by 保持同一报错口径）。
"""

from .models import Contest, TeachingClass


def _real_name(user):
    try:
        return user.userprofile.real_name or ""
    except Exception:
        return ""


def parse_roster(contest):
    return [str(u).strip() for u in (contest.exam_users or []) if str(u).strip()]


def get_exam_classes(contest, roster=None):
    """返回 (classes, user_classes, bound)。

    classes: [{
        id, name, term, teacher_id, teacher_username, teacher_real_name,
        student_count, roster_count, bound,
    }]
    user_classes: {username: [class_id, ...]}（仅名单内的学生）
    bound: 是否来自 Contest.teaching_classes 显式绑定
    """
    roster_set = set(parse_roster(contest) if roster is None else
                     [str(u).strip() for u in (roster or []) if str(u).strip()])
    bound_classes = list(
        contest.teaching_classes.select_related("teacher", "teacher__userprofile").all())
    is_bound = bool(bound_classes)
    if is_bound:
        candidates = bound_classes
    elif roster_set:
        candidates = list(
            TeachingClass.objects.filter(students__username__in=roster_set)
            .distinct().select_related("teacher", "teacher__userprofile"))
    else:
        candidates = []

    classes = []
    user_classes = {}
    for tc in candidates:
        if roster_set:
            hit = set(tc.students.filter(username__in=roster_set)
                      .values_list("username", flat=True))
        else:
            hit = set()
        if not is_bound and not hit:
            continue
        classes.append({
            "id": tc.id,
            "name": tc.name,
            "term": tc.term or "",
            "teacher_id": tc.teacher_id,
            "teacher_username": tc.teacher.username,
            "teacher_real_name": _real_name(tc.teacher),
            "student_count": tc.students.count(),
            "roster_count": len(hit),
            "bound": is_bound,
        })
        for username in hit:
            user_classes.setdefault(username, []).append(tc.id)

    classes.sort(key=lambda c: (c["teacher_real_name"] or c["teacher_username"] or "", c["id"]))
    return classes, user_classes, is_bound


def dashboard_access(contest, user, classes):
    """解析考试看板访问权限；无权返回 None。

    返回 {"role": "owner"|"teacher", "can_manage": bool,
          "class_ids": [...], "teacher_id": 当前老师 id 或 None}
    """
    if not (user and getattr(user, "is_authenticated", False)):
        return None
    if user.is_contest_admin(contest):
        return {
            "role": "owner",
            "can_manage": True,
            "class_ids": [c["id"] for c in classes],
            "teacher_id": None,
        }
    if not user.is_admin_role():
        return None
    own = [c["id"] for c in classes if c["teacher_id"] == user.id]
    if not own:
        return None
    return {
        "role": "teacher",
        "can_manage": False,
        "class_ids": own,
        "teacher_id": user.id,
    }


def teacher_exam_contest_ids(user):
    """任课老师在后台比赛列表里额外可见的考试 id（自己创建的由调用方保留）。

    口径与看板一致：显式绑定到我教的班级，或未绑定时名单与我的班级学生有交集。
    只包含 is_exam 的考试。
    """
    class_usernames = set(
        TeachingClass.objects.filter(teacher=user)
        .values_list("students__username", flat=True))
    class_usernames.discard(None)
    ids = set(
        Contest.objects.filter(is_exam=True, teaching_classes__teacher=user)
        .values_list("id", flat=True))
    if not class_usernames:
        return ids
    # 显式绑定了别的班级的考试不参与自动推断（与 get_exam_classes 一致）
    for cid, exam_users in (
            Contest.objects.filter(is_exam=True, teaching_classes__isnull=True)
            .values_list("id", "exam_users")):
        roster = {str(u).strip() for u in (exam_users or []) if str(u).strip()}
        if roster & class_usernames:
            ids.add(cid)
    return ids
