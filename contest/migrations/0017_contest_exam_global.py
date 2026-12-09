from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("contest", "0016_contest_exam_users"),
    ]

    operations = [
        migrations.AddField(
            model_name="contest",
            name="exam_global",
            field=models.BooleanField(default=False),
        ),
    ]
