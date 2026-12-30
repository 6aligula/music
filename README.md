# El Más Arrecho

PWA privada para buscar música, guardar MP3, reproducir una biblioteca personal y organizar canciones en listas por usuario.

## Desarrollo y pruebas

```bash
python3 -m unittest discover -v
node --check app/static/app.js
POSTGRES_PASSWORD=local docker compose --profile integration run --rm integration
```

Las pruebas unitarias usan dependencias falsas. El perfil `integration` levanta un PostgreSQL temporal y verifica usuarios, sesiones, propiedad de canciones y aislamiento de listas.

## Acceso y perfiles

La aplicación requiere iniciar sesión. Las contraseñas se almacenan con `scrypt`; la sesión usa una cookie opaca `HttpOnly`, `Secure` y `SameSite=Lax`. El perfil permite cambiar el nombre visible y la contraseña. Cambiar la contraseña cierra todas las sesiones del usuario.

Para crear una cuenta administrativa sin guardar su contraseña en Git:

```bash
read -rsp "Contraseña temporal: " NEW_USER_PASSWORD && echo
export NEW_USER_PASSWORD
docker compose run --rm web python admin.py create-user correo@example.com "Nombre visible"
unset NEW_USER_PASSWORD
```

Cada cuenta nueva recibe las listas **Bachata**, **Reguetón** y **Rock**. La contraseña de descarga anterior ya no se usa: una sesión válida autoriza la búsqueda, la descarga y el acceso a la biblioteca.

## Buscar, guardar y ordenar canciones

Desde **Buscar música**, escribe una canción, artista o género. La aplicación consulta YouTube mediante `yt-dlp`, permite escuchar hasta ocho resultados mediante `youtube-nocookie.com` y guarda el resultado elegido usando Cobalt.

Cada MP3 queda asociado al usuario que lo descargó. En **Escuchar**, el botón **+ Lista** añade la canción a cualquiera de sus listas. En **Mis listas** se pueden crear y eliminar listas, reproducirlas y quitar canciones sin borrar el MP3 de la biblioteca.

Los archivos se guardan en `music/<id-de-usuario>/`. Las filas de PostgreSQL conservan usuarios, sesiones, canciones, listas y pertenencias.

## Instalar como PWA en iPhone

1. Abre `https://elmasarrecho.store` en Safari.
2. Pulsa **Compartir**.
3. Selecciona **Añadir a pantalla de inicio**.
4. Abre **El Más Arrecho** desde el nuevo icono.

Con la sesión iniciada también se puede subir un MP3 propio, de hasta 100 MB:

```text
POST /api/tracks?title=Nombre%20de%20la%20canci%C3%B3n
Content-Type: audio/mpeg
```

La interfaz funciona en modo independiente. Los MP3 y la API permanecen fuera de la caché del service worker.

## Despliegue

La variable `POSTGRES_PASSWORD` debe existir en `.env`. PostgreSQL no publica puertos en el host.

```bash
docker compose config --quiet
docker compose up -d --build
```

El contenedor web tampoco publica puertos del host. Caddy lo alcanza por la red Docker `elmasarrecho-net` y es el único punto de entrada público.

## Cobalt autohospedado

Las descargas usan una instancia propia de [Cobalt](https://github.com/imputnet/cobalt) en Docker, en vez de instancias públicas (inestables y sin SLA). Cobalt corre en el contenedor `cobalt`, fijado a la imagen `ghcr.io/imputnet/cobalt:11@sha256:63186dd68afd57ce3bb1f62cc4c139f5fa95b9c3e87a3cf5c6e4c7a570523f62` (versión `11.7.1`).

**Aislamiento de red:**

- `cobalt-control` (`internal: true`): conecta `web` ↔ `cobalt`. Sin salida a Internet, sin publicación al host.
- `cobalt-egress`: conecta solo `cobalt` a Internet, para poder descargar de YouTube y otros servicios. `web` y `db` no están en esta red.
- `db` no está conectado a ninguna red de Cobalt; Cobalt no recibe `PGPASSWORD`, `POSTGRES_PASSWORD` ni el volumen `/music`.
- Cobalt usa `expose` (nunca `ports`): no hay puerto publicado al host y no existe ninguna ruta pública en Caddy hacia Cobalt.

**Autenticación interna:** no se configura ninguna clave ni secreto sustituto. El acceso se limita por topología: Cobalt no publica puertos y `cobalt-control` es una red privada `internal: true` compartida únicamente por `web` y `cobalt`. El riesgo residual es que un proceso que lograse unirse a esa red podría invocar la API; la configuración falla cerrada si el origen interno no coincide exactamente.

Internamente, `web` pasa todas las URLs potencialmente sensibles —incluidas URLs HTTPS públicas con query y URLs tunnel firmadas— mediante archivos de configuración privados de `curl` (permisos `600`, limpieza tras éxito o fallo), nunca en argv ni en excepciones. El cuerpo JSON de la petición sigue viajando por `stdin`.

**Backend:** `web` solo confía en el origen interno exacto configurado en `COBALT_INTERNAL_ENDPOINT` (`http://cobalt:9000/`): debe ser solo un origen ASCII, sin path distinto de `/`, query, fragmento ni userinfo. Toda URL de medio que Cobalt devuelva se trata como no confiable: si es `/tunnel` y su origen coincide exactamente con `COBALT_INTERNAL_ENDPOINT`, se descarga con el transporte interno acotado; la query debe contener exactamente una vez `id`, `exp`, `sig`, `sec` e `iv`, con las gramáticas y longitudes de Cobalt 11.7.1, sin campos extra, duplicados, vacíos ni percent-encoding. Este contrato se verificó contra la revisión fijada `a636575b09de1fc55d9b8cd98cac88f5f2f16b42` (`api/src/stream/manage.js` y `api/src/core/api.js`). Cualquier otro host debe ser HTTPS público, ASCII y sin punto final, con DNS válido e IP fijada (`--resolve`). Los hostnames con `%` (incluidos zone IDs IPv6) y los puertos inválidos se rechazan antes de DNS o curl; el punycode ASCII ya canónico se conserva. Los literales IPv6 se fijan con la sintaxis entre corchetes exigida por curl. El backend falla cerrado si falta `COBALT_INTERNAL_ENDPOINT` al arrancar. La respuesta JSON de la API interna de Cobalt está acotada a 64 KiB (incluso frente a respuestas `chunked` sin `Content-Length`) y su forma se valida estrictamente antes de usarla; `error.code` solo se conserva si cumple `[A-Za-z0-9._-]{1,200}`.

**Reserva con yt-dlp:** si Cobalt falla con un enlace de YouTube (a veces devuelve un archivo vacío), `web` lo intenta una vez más con el `yt-dlp` de su propia imagen. Solo recibe el identificador del vídeo, nunca la URL original, y respeta el mismo límite de tamaño. Reconstruir la imagen actualiza `yt-dlp`.

**Comandos:**

```bash
docker compose config --quiet
docker compose up -d --build cobalt
docker compose ps cobalt
docker compose exec web curl -s http://cobalt:9000/   # estado de Cobalt vía la red interna
docker compose port cobalt 9000                        # debe no imprimir nada: sin publicación al host
```

**Diagnóstico de trabajos fallidos:** los logs de `web` (`docker compose logs web`) incluyen, por cada fallo de importación, un `job` (prefijo corto), `user`, `phase` (`prepare`, `download`, `publish` o `register`) y una `category` saneada — nunca la URL fuente, la URL tunnel, cookies, contraseñas ni la API key. La UI muestra "No se pudo guardar la canción" seguido de un motivo saneado cuando se conoce.

**Rollback:** un fallo de Cobalt no requiere tocar PostgreSQL. Para revertir: restaura `docker-compose.yml`/`.env` anteriores, recrea solo `web` (`docker compose up -d --no-deps --force-recreate web`) y, si ya no se usa, detén y elimina el servicio `cobalt` y sus redes dedicadas (`docker compose rm -s -f cobalt`). No borres `postgres-data` ni `music/`.
