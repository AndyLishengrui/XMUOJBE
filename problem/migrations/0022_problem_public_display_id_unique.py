from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("problem", "0021_problem_sort_order"),
    ]

    operations = [
        migrations.RunSQL(
            sql="CREATE UNIQUE INDEX IF NOT EXISTS problem_public__id_uniq "
                "ON problem (_id) WHERE contest_id IS NULL;",
            reverse_sql="DROP INDEX IF EXISTS problem_public__id_uniq;",
        ),
    ]
