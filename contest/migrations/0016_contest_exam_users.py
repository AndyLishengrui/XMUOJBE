# -*- coding: utf-8 -*-
"""考试名单：只有名单内的学生在考试窗口进入考试模式。

空列表 = 兼容旧行为（锁定全部非管理员）。
"""
from django.db import migrations

import utils.models


class Migration(migrations.Migration):

    dependencies = [
        ('contest', '0015_contest_is_question_bank'),
    ]

    operations = [
        migrations.AddField(
            model_name='contest',
            name='exam_users',
            field=utils.models.JSONField(blank=True, default=list),
        ),
    ]
