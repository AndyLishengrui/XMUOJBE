from django.db import migrations


def normalize_tag_name(name):
    return " ".join(str(name or "").strip().split()).lower()


def backfill_problem_tag_normalized_names(apps, schema_editor):
    ProblemTag = apps.get_model("problem", "ProblemTag")
    for tag in ProblemTag.objects.all().order_by("id"):
        normalized_name = normalize_tag_name(tag.name)
        if tag.normalized_name != normalized_name:
            tag.normalized_name = normalized_name
            tag.save(update_fields=["normalized_name"])


class Migration(migrations.Migration):

    dependencies = [
        ("problem", "0022_problem_public_display_id_unique"),
    ]

    operations = [
        migrations.RunPython(
            backfill_problem_tag_normalized_names,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
