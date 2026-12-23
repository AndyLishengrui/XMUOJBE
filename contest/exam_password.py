"""考试密码自动重置（2026-12-23）。

需求：考试开始 delay_minutes 分钟后，把考试名单内学生密码重置为
「学号取位 / 自定义模板 + 后缀」（默认 学号后四位 + xmuExam），
考试窗口结束后自动还原原密码。

设计要点：
- 原密码保存的是哈希（ExamPasswordBackup.original_hash），还原时原样写回，
  不再哈希 → 与考试前逐字节一致。
- 本系统 User 故意禁用了 get_session_auth_hash（account/models.py），
  也没有 SessionAuthenticationMiddleware，改 password 字段**不会**让已登录的
  会话失效：考中重置不会把正在答题的学生踢下线，只影响之后的新登录。
- 幂等：同一场考试同时最多一个 active 批次；重复触发只补齐新增名单学生。
- 并发：apply_reset / restore 用 select_for_update 锁 policy + batch 行，
  cron 与管理员手动点击同时发生也不会重复备份或错乱。
- 不存明文：考试密码按规则现算；密码表导出仅创建者 / 超管可用。
"""

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.utils.timezone import now

from account.models import AdminType, User

from .models import (Contest, ContestExamPasswordPolicy, ExamPasswordBatch,
                     ExamPasswordBackup)

logger = logging.getLogger("exam_password")

DEFAULT_RULE = ContestExamPasswordPolicy.RULE_SID4
DEFAULT_SUFFIX = "xmuExam"
DEFAULT_DELAY_MINUTES = 30
RULES = ContestExamPasswordPolicy.RULES

PLACEHOLDER_RE = re.compile(r"\{(sid6|sid4|sid)\}")


def _iso(value):
    return value.isoformat() if value else None


def _real_name(user):
    if user is None:
        return ""
    try:
        return user.userprofile.real_name or ""
    except Exception:
        return ""


def _user_label(user):
    if user is None:
        return ""
    return _real_name(user) or user.username


def roster_usernames(contest):
    return [str(u).strip() for u in (contest.exam_users or []) if str(u).strip()]


def contest_window_open(contest, at=None):
    """是否处于考试模式窗口（与 exam_lock.get_active_exams 同口径）。"""
    at = at or now()
    return bool(contest.is_exam and contest.visible
                and contest.start_time <= at < contest.end_time)


def trigger_time(contest, delay_minutes):
    return contest.start_time + timedelta(minutes=int(delay_minutes))


# ── 密码生成 / 校验 ────────────────────────────────────────────────────────

def build_prefix(username, rule, template=""):
    if rule == ContestExamPasswordPolicy.RULE_SID4:
        return username[-4:]
    if rule == ContestExamPasswordPolicy.RULE_SID6:
        return username[-6:]
    if rule == ContestExamPasswordPolicy.RULE_SID:
        return username
    if rule == ContestExamPasswordPolicy.RULE_CUSTOM:
        parts = {"sid": username, "sid4": username[-4:], "sid6": username[-6:]}
        return PLACEHOLDER_RE.sub(lambda m: parts[m.group(1)], template or "")
    raise ValueError("unknown rule: %s" % rule)


def build_password(username, rule, suffix, template=""):
    return build_prefix(username, rule, template) + (suffix or "")


def validate_policy(delay_minutes, rule, suffix, template="", contest=None):
    """返回错误信息（字符串）或 None。"""
    try:
        delay = int(delay_minutes)
    except (TypeError, ValueError):
        return "触发延迟必须是整数（分钟）"
    if delay < 0 or delay > 24 * 60:
        return "触发延迟必须在 0–1440 分钟之间"
    if rule not in RULES:
        return "不支持的密码规则"

    suffix = "" if suffix is None else str(suffix)
    if not suffix:
        return "密码后缀不能为空"
    if len(suffix) > 32:
        return "密码后缀最多 32 个字符"
    if any(ch.isspace() or ord(ch) < 32 for ch in suffix):
        return "密码后缀不能包含空白或控制字符"

    template = "" if template is None else str(template)
    if rule == ContestExamPasswordPolicy.RULE_CUSTOM:
        if not template:
            return "自定义模板不能为空"
        if len(template) > 64:
            return "自定义模板最多 64 个字符"
        if not PLACEHOLDER_RE.search(template):
            return "自定义模板必须包含 {sid}、{sid4} 或 {sid6}"
        rest = PLACEHOLDER_RE.sub("", template)
        if "{" in rest or "}" in rest:
            return "自定义模板只支持 {sid}、{sid4}、{sid6} 占位符"
        if any(ch.isspace() or ord(ch) < 32 for ch in rest):
            return "自定义模板不能包含空白或控制字符"

    sample = build_password("22920262203387", rule, suffix, template)
    if len(sample) < 5:
        return "生成的密码长度至少 5 个字符"
    if len(sample) > 100:
        return "生成的密码长度不能超过 100 个字符"
    if contest is not None:
        duration = (contest.end_time - contest.start_time).total_seconds() / 60.0
        if delay >= duration:
            return "触发延迟必须小于考试时长（%d 分钟）" % int(duration)
    return None


# ── 批次查询 ──────────────────────────────────────────────────────────────

def active_batch(contest):
    return (ExamPasswordBatch.objects.filter(contest=contest, restored_at__isnull=True)
            .order_by("-id").first())


def _merge_skipped(existing, new_items):
    merged = list(existing or [])
    seen = {(i.get("username"), i.get("reason")) for i in merged if isinstance(i, dict)}
    for item in new_items or []:
        key = (item.get("username"), item.get("reason"))
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return merged


# ── 重置 / 还原 ──────────────────────────────────────────────────────────

def apply_reset(contest, trigger=ExamPasswordBatch.TRIGGER_AUTO, actor=None):
    """把名单内尚未重置的普通学生重置为考试密码（幂等，可重复执行）。

    已存在生效批次时沿用该批次的规则快照，只补齐新增名单学生；
    管理员 / 停用 / 已在其他考试生效批次里的学生跳过并记录。
    """
    summary = {"batch_id": None, "created_batch": False, "reset_count": 0,
               "skipped": []}
    roster = roster_usernames(contest)
    if not roster:
        summary["skipped"] = [{"username": "", "reason": "empty_roster"}]
        return summary

    with transaction.atomic():
        policy, _ = ContestExamPasswordPolicy.objects.select_for_update().get_or_create(
            contest=contest)
        batch = (ExamPasswordBatch.objects.select_for_update()
                 .filter(contest=contest, restored_at__isnull=True)
                 .order_by("-id").first())
        if batch is None:
            batch = ExamPasswordBatch.objects.create(
                contest=contest,
                rule=policy.rule or DEFAULT_RULE,
                template=policy.template or "",
                suffix=policy.suffix if policy.suffix is not None else DEFAULT_SUFFIX,
                trigger=trigger,
                created_by=actor,
            )
            summary["created_batch"] = True
            existing_ids = set()
        else:
            existing_ids = set(
                ExamPasswordBackup.objects.filter(batch=batch)
                .values_list("user_id", flat=True))

        users = list(User.objects.filter(username__in=roster)
                     .select_related("userprofile").order_by("username"))
        by_name = {u.username: u for u in users}

        skipped = []
        candidates = []
        for name in roster:
            u = by_name.get(name)
            if u is None:
                skipped.append({"username": name, "reason": "not_found"})
                continue
            if u.id in existing_ids:
                continue
            if u.admin_type in (AdminType.ADMIN, AdminType.SUPER_ADMIN):
                skipped.append({"username": name, "reason": "admin"})
                continue
            if u.is_disabled:
                skipped.append({"username": name, "reason": "disabled"})
                continue
            candidates.append(u)

        # 同一学生同时出现在另一场进行中考试的生效批次里 → 跳过，避免互相覆盖备份
        if candidates:
            other_active = set(
                ExamPasswordBackup.objects.filter(
                    user_id__in=[u.id for u in candidates],
                    restored_at__isnull=True,
                    batch__restored_at__isnull=True,
                ).exclude(batch=batch).values_list("user_id", flat=True))
        else:
            other_active = set()
        targets = []
        for u in candidates:
            if u.id in other_active:
                skipped.append({"username": u.username, "reason": "other_exam"})
            else:
                targets.append(u)

        if skipped:
            batch.skipped_users = _merge_skipped(batch.skipped_users, skipped)
            batch.save(update_fields=["skipped_users"])

        summary["batch_id"] = batch.id
        summary["skipped"] = skipped
        if not targets:
            return summary

        originals = {u.id: u.password for u in targets}
        rule, template, suffix = batch.rule, batch.template or "", batch.suffix or ""
        passwords = [(u.id, build_password(u.username, rule, suffix, template))
                     for u in targets]
        # PBKDF2 在 hashlib 里释放 GIL，多线程并行可把 ~48s 压到 ~11s（458 人，8 线程）
        workers = min(8, os.cpu_count() or 2)
        if workers > 1 and len(passwords) > 4:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                hashes = list(ex.map(make_password, [p for _, p in passwords]))
        else:
            hashes = [make_password(p) for _, p in passwords]

        reset_at = now()
        target_names = {u.id: u.username for u in targets}
        backups = []
        for (uid, _), exam_hash in zip(passwords, hashes):
            User.objects.filter(id=uid).update(password=exam_hash)
            backups.append(ExamPasswordBackup(
                batch=batch,
                user_id=uid,
                username=target_names[uid],
                original_hash=originals[uid],
                exam_hash=exam_hash,
                reset_at=reset_at,
            ))
        ExamPasswordBackup.objects.bulk_create(backups)
        summary["reset_count"] = len(targets)
        logger.info(
            "exam_password reset|contest=%s|batch=%s|trigger=%s|reset=%d|skipped=%d",
            contest.id, batch.id, trigger, len(targets), len(skipped))
        return summary


def restore(contest, actor=None, reason="manual", batch=None):
    """把生效批次内学生的密码恢复为原哈希（逐字节一致）。

    写回前校验当前哈希是否等于考试密码哈希：若期间学生自己改过密码
    （例如考试已结束、自动还原前的间隙），跳过并在 batch 上记录，不覆盖。
    """
    result = {"batch_id": None, "restored": 0, "skipped": [], "restored_at": None}
    with transaction.atomic():
        qs = (ExamPasswordBatch.objects.select_for_update()
              .filter(contest=contest, restored_at__isnull=True))
        if batch is not None:
            qs = qs.filter(id=batch.id)
        batch = qs.order_by("-id").first()
        if batch is None:
            return result

        items = list(ExamPasswordBackup.objects.filter(
            batch=batch, restored_at__isnull=True))
        user_ids = [i.user_id for i in items]
        current = dict(User.objects.filter(id__in=user_ids)
                       .values_list("id", "password"))
        ts = now()
        restored = 0
        conflicts = []
        for item in items:
            cur = current.get(item.user_id)
            if cur is None:
                # 账号已被删除，只需标记
                item.restored_at = ts
                item.save(update_fields=["restored_at"])
                continue
            if cur == item.exam_hash:
                User.objects.filter(id=item.user_id).update(password=item.original_hash)
                restored += 1
                item.restored_at = ts
                item.save(update_fields=["restored_at"])
            else:
                item.restore_skipped = True
                item.restored_at = ts
                item.save(update_fields=["restore_skipped", "restored_at"])
                conflicts.append(item.username)

        batch.restored_at = ts
        batch.restored_by = actor
        batch.restore_reason = reason[:32]
        batch.restore_skipped_users = conflicts
        batch.save(update_fields=["restored_at", "restored_by",
                                  "restore_reason", "restore_skipped_users"])
        result.update(batch_id=batch.id, restored=restored,
                      skipped=conflicts, restored_at=_iso(ts))
        logger.info(
            "exam_password restore|contest=%s|batch=%s|reason=%s|restored=%d|skipped=%d",
            contest.id, batch.id, reason, restored, len(conflicts))
        return result


def restore_if_window_closed(contest, actor=None, reason="exam_end"):
    """考试窗口已关闭且有生效批次时立即还原；否则返回 None。"""
    if not ExamPasswordBatch.objects.filter(
            contest=contest, restored_at__isnull=True).exists():
        return None
    if contest_window_open(contest):
        return None
    return restore(contest, actor=actor, reason=reason)


def tick():
    """定时任务入口（每分钟）：到点重置 + 窗口关闭还原。幂等，返回动作列表。"""
    actions = []
    at = now()

    # 1) 生效批次：考试窗口关闭 → 还原
    for batch in list(ExamPasswordBatch.objects.filter(restored_at__isnull=True)
                      .select_related("contest")):
        contest = batch.contest
        if contest_window_open(contest, at):
            continue
        try:
            res = restore(contest, reason="exam_end", batch=batch)
            if res["batch_id"]:
                actions.append({
                    "action": "restore", "contest_id": contest.id,
                    "batch_id": res["batch_id"], "restored": res["restored"],
                    "skipped": res["skipped"],
                })
        except Exception as e:  # noqa
            logger.exception("exam_password tick restore failed contest=%s", contest.id)
            actions.append({"action": "restore_error", "contest_id": contest.id,
                            "error": str(e)})

    # 2) 启用的策略：窗口内且到点 → 重置（active 批次存在时只补齐新增学生）
    for policy in list(ContestExamPasswordPolicy.objects.filter(enabled=True)
                       .select_related("contest")):
        contest = policy.contest
        try:
            if not contest_window_open(contest, at):
                continue
            if at < trigger_time(contest, policy.delay_minutes):
                continue
            res = apply_reset(contest, trigger=ExamPasswordBatch.TRIGGER_AUTO)
            if res["reset_count"]:
                actions.append({
                    "action": "reset", "contest_id": contest.id,
                    "batch_id": res["batch_id"],
                    "reset": res["reset_count"],
                    "created_batch": res["created_batch"],
                })
        except Exception as e:  # noqa
            logger.exception("exam_password tick reset failed contest=%s", contest.id)
            actions.append({"action": "reset_error", "contest_id": contest.id,
                            "error": str(e)})

    return actions


# ── 状态 / 导出 ──────────────────────────────────────────────────────────

def batch_summary(batch):
    if batch is None:
        return None
    items = ExamPasswordBackup.objects.filter(batch=batch)
    total = items.count()
    pending = items.filter(restored_at__isnull=True).count()
    return {
        "id": batch.id,
        "rule": batch.rule,
        "template": batch.template or "",
        "suffix": batch.suffix,
        "trigger": batch.trigger,
        "created_at": _iso(batch.created_at),
        "created_by": _user_label(batch.created_by) if batch.created_by_id else "",
        "restored_at": _iso(batch.restored_at),
        "restored_by": _user_label(batch.restored_by) if batch.restored_by_id else "",
        "restore_reason": batch.restore_reason or "",
        "reset_count": total,
        "restored_count": total - pending,
        "pending_restore_count": pending,
        "skipped_users": batch.skipped_users or [],
        "restore_skipped_users": batch.restore_skipped_users or [],
        "active": batch.restored_at is None,
    }


def get_status(contest):
    """考试看板「考试密码」面板数据。会顺带做一次惰性还原自愈（快，不哈希）。"""
    restore_if_window_closed(contest, reason="exam_end")
    at = now()
    policy = (ContestExamPasswordPolicy.objects.filter(contest=contest)
              .select_related("updated_by").first())
    active = (ExamPasswordBatch.objects.filter(contest=contest, restored_at__isnull=True)
              .select_related("created_by", "restored_by").order_by("-id").first())
    last_batch = active or (ExamPasswordBatch.objects.filter(contest=contest)
                            .select_related("created_by", "restored_by")
                            .order_by("-id").first())
    roster = roster_usernames(contest)

    enabled = bool(policy.enabled) if policy else False
    delay = int(policy.delay_minutes) if policy else DEFAULT_DELAY_MINUTES
    rule = active.rule if active else (policy.rule if policy else DEFAULT_RULE)
    template = active.template if active else (policy.template if policy else "")
    suffix = active.suffix if active else (
        policy.suffix if (policy and policy.suffix is not None) else DEFAULT_SUFFIX)
    trig = trigger_time(contest, delay)
    window_open = contest_window_open(contest, at)

    if active is not None:
        state = "active"
    elif not enabled:
        state = "restored" if (last_batch and last_batch.restored_at) else "disabled"
    elif not contest.is_exam:
        state = "inactive"
    elif window_open:
        state = "due" if at >= trig else "scheduled"
    elif at < contest.start_time:
        state = "scheduled"
    elif last_batch and last_batch.restored_at:
        state = "restored"
    else:
        state = "inactive"

    sample = None
    if roster:
        sample_user = (User.objects.filter(username=roster[0])
                       .select_related("userprofile").first())
        sample = {
            "username": roster[0],
            "real_name": _real_name(sample_user),
            "password": build_password(roster[0], rule, suffix, template),
        }

    duration_minutes = int(
        (contest.end_time - contest.start_time).total_seconds() // 60)
    return {
        "contest": {
            "id": contest.id,
            "title": contest.title,
            "is_exam": bool(contest.is_exam),
            "visible": bool(contest.visible),
            "start_time": _iso(contest.start_time),
            "end_time": _iso(contest.end_time),
            "duration_minutes": duration_minutes,
        },
        "roster_count": len(roster),
        "server_time": _iso(at),
        "state": state,
        "window_open": window_open,
        "policy": {
            "enabled": enabled,
            "delay_minutes": delay,
            "rule": rule,
            "template": template,
            "suffix": suffix,
            "trigger_at": _iso(trig),
        },
        "sample": sample,
        "batch": batch_summary(last_batch),
        "can_save": active is None,
        "can_reset": bool(contest.is_exam and window_open and roster),
        "can_restore": active is not None,
        "can_export": bool(roster and (enabled or active is not None
                                       or last_batch is not None)),
    }


def export_rows(contest):
    """考试密码表（学号 / 姓名 / 考试密码 / 备注）。仅创建者 / 超管可下载。"""
    active = active_batch(contest)
    policy = ContestExamPasswordPolicy.objects.filter(contest=contest).first()
    if active is not None:
        rule, template, suffix = active.rule, active.template or "", active.suffix
    elif policy is not None:
        rule = policy.rule
        template = policy.template or ""
        suffix = policy.suffix if policy.suffix is not None else DEFAULT_SUFFIX
    else:
        rule, template, suffix = DEFAULT_RULE, "", DEFAULT_SUFFIX
    roster = roster_usernames(contest)
    users = {u.username: u for u in
             User.objects.filter(username__in=roster).select_related("userprofile")}
    rows = []
    for name in sorted(roster):
        u = users.get(name)
        note = ""
        if u is None:
            note = "账号不存在"
        elif u.admin_type in (AdminType.ADMIN, AdminType.SUPER_ADMIN):
            note = "管理员，不会重置"
        elif u.is_disabled:
            note = "账号已停用，不会重置"
        rows.append({
            "username": name,
            "real_name": _real_name(u),
            "password": build_password(name, rule, suffix, template),
            "note": note,
        })
    config = {"rule": rule, "template": template, "suffix": suffix}
    return rows, config
