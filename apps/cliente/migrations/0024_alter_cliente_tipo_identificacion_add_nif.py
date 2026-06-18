# Choices alineados con apps.core.choices.TIPO_IDENTIFICACION (añade NIF)

from django.db import migrations, models


_TIPO_IDENTIFICACION = [
    ('CC', 'CÉDULA DE CIUDADANÍA'),
    ('CE', 'CÉDULA DE EXTRANJERÍA'),
    ('NIT', 'NÚMERO DE IDENTIFICACIÓN TRIBUTARIO'),
    ('PAS', 'PASAPORTE'),
    ('TI', 'TARJETA DE IDENTIDAD'),
    ('PPT', 'PERMISO PROVISIONAL DE TRABAJO'),
    ('DNI', 'DOCUMENTO NACIONAL DE IDENTIDAD'),
    ('NIE', 'NÚMERO DE IDENTIFICACIÓN DE EXTRANJERO'),
    ('NIF', 'NÚMERO DE IDENTIFICACIÓN FISCAL'),
    ('CIF', 'CÓDIGO DE IDENTIFICACIÓN FISCAL'),
    ('OTRO', 'OTRO DOCUMENTO'),
]


class Migration(migrations.Migration):

    dependencies = [
        ('cliente', '0023_alter_cliente_tipo_identificacion_choices'),
    ]

    operations = [
        migrations.AlterField(
            model_name='cliente',
            name='tipo_identificacion',
            field=models.CharField(blank=True, choices=_TIPO_IDENTIFICACION, max_length=10),
        ),
    ]
