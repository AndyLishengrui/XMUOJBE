# -*- coding: utf-8 -*-
"""公共题库展示顺序：sort_order。

- None = 未编排（按 create_time 排在已编排题目之后）
- 正整数 = 人工编排的位置，越小越靠前

只影响 /problem（公共题库）的列表顺序；题号 _id 与实验/比赛内题目顺序不变。

⚠️ 依赖 0020（容器里实际已应用的最新迁移）。宿主上的 0016-0019 是未部署的
Course WIP，不在运行时迁移图里。
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('problem', '0020_problem_show_links'),
    ]

    operations = [
        migrations.AddField(
            model_name='problem',
            name='sort_order',
            field=models.IntegerField(blank=True, db_index=True, null=True),
        ),
    ]
