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

La interfaz funciona en modo independiente. Los MP3 y la API permanecen fuera de la caché del service worker.

## Despliegue

La variable `POSTGRES_PASSWORD` debe existir en `.env`. PostgreSQL no publica puertos en el host.

```bash
docker compose config --quiet
docker compose up -d --build
```

El contenedor web tampoco publica puertos del host. Caddy lo alcanza por la red Docker `elmasarrecho-net` y es el único punto de entrada público.
