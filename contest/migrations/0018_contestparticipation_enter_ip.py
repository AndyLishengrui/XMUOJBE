from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("contest", "0017_contest_exam_global"),
    ]

    operations = [
        migrations.AddField(
            model_name="contestparticipation",
            name="first_ip",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="contestparticipation",
            name="last_ip",
            field=models.TextField(blank=True, null=True),
        ),
    ]
