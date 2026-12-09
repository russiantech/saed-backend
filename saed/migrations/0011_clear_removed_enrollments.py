from django.db import migrations


def clear(apps, schema_editor):
    """Declined / removed enrolments are now deleted outright; clear any left by 2.7.0 so those people can enrol again."""
    apps.get_model("saed", "CourseEnrollment").objects.filter(status__in=("rejected", "removed")).delete()


class Migration(migrations.Migration):
    dependencies = [("saed", "0010_enrollment_management")]
    operations = [migrations.RunPython(clear, migrations.RunPython.noop)]
