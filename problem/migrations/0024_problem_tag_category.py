from django.db import migrations, models

CATEGORY_BY_NAME = {'BJGW1': 'source', '翔安ACM': 'source', 'BJGW': 'source', '校外实训': 'source', '算法竞赛进阶指南': 'source', '基础算法': 'source', '区分问题': 'other', 'Noip2017': 'exam', '南强百练': 'source', '算法设计与分析': 'source', '蓝桥杯': 'source', '历年试题': 'source', '算法提高': 'source', '蓝桥杯基础训练': 'source', '进阶指南': 'source', '算法提高进阶': 'source', '算法竞赛进阶': 'source', 'spj': 'other', '初赛': 'exam', '决赛': 'exam', '实验课2': 'source', '实验课': 'source', '2022校赛': 'exam', '2023校赛': 'exam', 'Python语法基础': 'source', '上机考试': 'source', '2023': 'exam', 'xmu': 'source', 'simple': 'other', '第15届Java': 'exam', '2025': 'exam', '会计': 'other', 'toTag': 'other', '剑道试炼': 'source', '机试': 'source', '北大郭炜': 'source', 'NOIP': 'source', '无': 'other', '专业课实验': 'source', '第1章 变量与输入输出': 'series', '第2章 条件判断与分支': 'series', '第3章 循环结构': 'series', '第4章 一维数组': 'series', '第5章 二维数组': 'series', '第6章 字符串处理': 'series', '第7章 函数与递归': 'series', '第8章 链表与STL初步': 'series', '第9章 排序与二分': 'series', '第10章 前缀和、差分与双指针': 'series', '第11章 高精度与位运算': 'series', '第12章 基础数据结构': 'series', '第13章 搜索与回溯': 'series', '第14章 图论基础': 'series', '第15章 动态规划': 'series', '第16章 贪心、并查集与数学基础': 'series', 'py': 'other', 'PTA公共课': 'source', '期中复习': 'source', 'T1变量引用': 'series', 'T2浮点误差': 'series', 'T3range惰性': 'series', 'T4数位拆解': 'series', 'T5回文逆序': 'series', 'T6求和四法': 'series', 'T7最值模式': 'series', 'T8flag标记': 'series', 'T9素数': 'series', 'T10哥德巴赫': 'series', 'T11等差数列': 'series', 'T12完数因子': 'series', '公共课': 'source', '蓝桥杯真题': 'source', '第16届蓝桥杯PythonA组': 'exam', '第13届蓝桥杯PythonB组': 'exam', '第13届蓝桥杯C++A组': 'exam', '第13届蓝桥杯C++B组': 'exam', '第13届蓝桥杯PythonA组': 'exam', '第14届蓝桥杯C++A组': 'exam', '第14届蓝桥杯C++B组': 'exam', '第14届蓝桥杯PythonA组': 'exam', '第14届蓝桥杯PythonB组': 'exam', '第15届蓝桥杯C++A组': 'exam', '第15届蓝桥杯C++B组': 'exam', '第15届蓝桥杯PythonA组': 'exam', '第15届蓝桥杯PythonB组': 'exam', '第16届蓝桥杯C++A组': 'exam', '第16届蓝桥杯C++B组': 'exam', '第16届蓝桥杯PythonB组': 'exam', '第17届蓝桥杯C++A组': 'exam', '第17届蓝桥杯C++B组': 'exam', '第17届蓝桥杯PythonA组': 'exam', '第17届蓝桥杯PythonB组': 'exam', 'c': 'other'}


def classify_problem_tags(apps, schema_editor):
    ProblemTag = apps.get_model("problem", "ProblemTag")
    for tag in ProblemTag.objects.all().order_by("id"):
        category = CATEGORY_BY_NAME.get(tag.name, "topic")
        if tag.category != category:
            tag.category = category
            tag.save(update_fields=["category"])


def unclassify_problem_tags(apps, schema_editor):
    ProblemTag = apps.get_model("problem", "ProblemTag")
    ProblemTag.objects.update(category="topic")


class Migration(migrations.Migration):

    dependencies = [
        ("problem", "0023_backfill_problem_tag_normalized_names"),
    ]

    operations = [
        migrations.AddField(
            model_name="problemtag",
            name="category",
            field=models.CharField(
                choices=[("topic", "知识点"), ("source", "来源/题库"), ("exam", "赛事/试卷"),
                         ("series", "课程/系列"), ("other", "其他")],
                db_index=True, default="topic", max_length=16,
            ),
        ),
        migrations.RunPython(classify_problem_tags, reverse_code=unclassify_problem_tags),
    ]
