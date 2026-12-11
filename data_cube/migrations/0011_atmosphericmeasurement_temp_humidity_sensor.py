from django.db import migrations, models


class Migration(migrations.Migration):
    """The merged SENSE-HALO unit measures temperature and humidity with an SHT45."""

    dependencies = [
        ('data_cube', '0010_delete_segmentationframe'),
    ]

    operations = [
        migrations.AddField(
            model_name='atmosphericmeasurement',
            name='temp_humidity_sensor',
            field=models.CharField(blank=True, default='', max_length=16),
        ),
    ]
