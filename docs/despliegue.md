# Despliegue del backend en producción

Una sola EC2 con Docker corre dos contenedores: la API (gunicorn, `Dockerfile.production`) y
Postgres 16. CloudFront sirve el frontend desde S3 y manda `/api/*`, `/auth/*` y `/admin/*` a la
EC2, así todo vive en un solo dominio (`lumet-beta.online`).

## Piezas en AWS (us-east-2)

| Pieza | Configuración |
| --- | --- |
| EC2 | Ubuntu 24.04 arm64, `t4g.micro`, 20 GiB gp3, IP pública automática (sin Elastic IP) |
| Grupo de seguridad | 22 abierto (SSH); 8000 solo desde la lista de prefijos `com.amazonaws.global.cloudfront.origin-facing` |
| S3 `lumetbeta` | build del frontend |
| CloudFront `E3QQEA0P5QJ232` | default → S3; `/api/*`, `/auth/*`, `/admin/*` → EC2 puerto 8000 por HTTP, política de caché `CachingDisabled`, política de origen `AllViewer` |
| ACM (us-east-1) | `lumet-beta.online` + `*.lumet-beta.online`. El CNAME de validación debe quedarse en Route 53 o el certificado no se renueva |
| Route 53 | zona `lumet-beta.online`; el dominio raíz y `www` son alias de CloudFront |

Sin Elastic IP, la IP y el DNS público de la EC2 cambian cada vez que se detiene y se vuelve a
encender: después de encenderla, actualiza el origen de la EC2 en CloudFront con el nuevo
`ec2-…compute.amazonaws.com`.

Postgres no publica puerto: solo la API llega a la base, por la red interna de compose.

## Variables (`.env.production` en el servidor, nunca en git)

```
SECRET_KEY=<cadena larga aleatoria>
DEBUG=False
FRONTEND_URL=https://lumet-beta.online
ALLOWED_HOSTS=lumet-beta.online,www.lumet-beta.online
CSRF_TRUSTED_ORIGINS=https://lumet-beta.online,https://www.lumet-beta.online
CORS_ALLOWED_ORIGINS=https://lumet-beta.online,https://www.lumet-beta.online
DB_PASSWORD=<contraseña>
POSTGRES_PASSWORD=<la misma contraseña>
RESEND_API_KEY=<key de Resend>
RESEND_FROM_EMAIL=<remitente verificado>
```

`DB_PASSWORD` la lee Django y `POSTGRES_PASSWORD` la lee Postgres al crear la base: deben ser
iguales. Usuario y base son fijos (`lumet_user`, `lumet_db`).

El frontend se compila con `VITE_API_URL=https://lumet-beta.online`.

## Primer despliegue

En la EC2 (con Docker y el plugin de compose instalados):

```bash
git clone <repo> ~/lumet-backend && cd ~/lumet-backend
nano .env.production                      # pegar las variables de arriba
docker compose -f docker-compose.production.yml up -d db
```

Restaurar los datos (dump en formato custom de `pg_dump -Fc`, copiado al servidor con `scp`):

```bash
docker compose -f docker-compose.production.yml exec -T db \
  pg_restore -U lumet_user -d lumet_db --no-owner --clean --if-exists < lumet.dump
```

Migrar y levantar la API:

```bash
docker compose -f docker-compose.production.yml run --rm migrate
docker compose -f docker-compose.production.yml up -d --build web
```

## Actualizar a una versión nueva

```bash
cd ~/lumet-backend && git pull
docker compose -f docker-compose.production.yml run --rm --build migrate
docker compose -f docker-compose.production.yml up -d --build web
```

## Respaldos

La base está en el volumen `lumet_pgdata` de la EC2: si se borra la instancia sin respaldo, se
pierde. Respaldo manual, desde la EC2:

```bash
docker compose -f docker-compose.production.yml exec -T db \
  pg_dump -U lumet_user -Fc lumet_db > ~/lumet_$(date +%F).dump
```

Y desde tu Mac, para bajarlo: `scp ubuntu@<ip-ec2>:~/lumet_<fecha>.dump .`

Los documentos subidos (DNI, facturas) están en el volumen `lumet_media`; respáldalos con
`docker run --rm -v lumet_media:/m -v ~/:/out alpine tar czf /out/media_$(date +%F).tgz -C /m .`

## Notas

- La API corre con un solo worker de gunicorn (4 hilos): los códigos de login viven en la
  memoria del proceso (`LocMemCache`). Para más workers, cambia antes `CACHES` a Redis o
  `DatabaseCache`.
- El admin de Django funciona pero sin estilos: no hay `collectstatic` ni servidor de estáticos.
