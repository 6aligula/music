# El Más Arrecho

Servidor web privado de una colección MP3, con reproductor responsive y streaming por rangos HTTP.

## Desarrollo y pruebas

```bash
python3 -m unittest discover -v
python3 run.py
```

## Añadir canciones

Desde la pestaña **Añadir música**, introduce una URL HTTPS y la contraseña configurada en `IMPORT_PASSWORD`. La importación se procesa en segundo plano y el MP3 aparece automáticamente en la biblioteca.

También puedes copiar archivos MP3 directamente al directorio `music/`; la biblioteca los detecta sin reconstruir ni reiniciar el contenedor.

## Instalar como PWA en iPhone

1. Abre `https://elmasarrecho.store` en Safari.
2. Pulsa **Compartir**.
3. Selecciona **Añadir a pantalla de inicio**.
4. Abre **El Más Arrecho** desde el nuevo icono.

La interfaz se instala en modo independiente y conserva la reproducción en segundo plano. Los MP3 y la API permanecen fuera de la caché del service worker para no llenar el almacenamiento del dispositivo ni servir una biblioteca desactualizada.

## Despliegue

```bash
docker compose config --quiet
docker compose up -d --build
```

El contenedor no publica puertos del host. Caddy lo alcanza por la red Docker `elmasarrecho-net` y es el único punto de entrada público.
