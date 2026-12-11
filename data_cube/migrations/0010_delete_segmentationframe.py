from django.db import migrations


class Migration(migrations.Migration):
    """Live segmentation (AI HAT+ 2) was removed when SENSE and HALO merged."""

    dependencies = [
        ('data_cube', '0009_segmentationframe'),
    ]

    operations = [
        migrations.DeleteModel(
            name='SegmentationFrame',
        ),
    ]
