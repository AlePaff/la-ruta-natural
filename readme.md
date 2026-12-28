# La Ruta Natural — Archivo público

Espejo estático de **larutanatural.gob.ar** rescatado desde Wayback Machine para mantenerlo accesible de forma pública.

## Qué se rescató

- 1,275 páginas HTML en español, inglés y portugués (`es/`, `en/`, `pt/`).
- Estilos, scripts, fuentes tipográficas, imágenes y 34 PDFs descargables.
- Quedaron fuera algunos enlaces de `/calendar/...` que ya no estaban disponibles en Wayback Machine.

## Cómo se hizo

1. **Descarga (`Dockerfile`):** contenedor Ruby con `wayback_machine_downloader_straw` para bajar el sitio completo a `websites/larutanatural.gob.ar` (~2.12 GB, excluido de git en `.gitignore`).
2. **Servidor local (`server.py`):** resuelve URLs, tipos MIME de assets sin extensión y archivos con query hash (`__q...`) al vuelo.
3. **Build estático (`build_static.py`):** traslada esas reescrituras a tiempo de build, convierte enlaces a rutas relativas, renombra assets con su extensión real y optimiza imágenes con Pillow para generar `public_site/` (~912 MB, listo para GitHub Pages).

## Levantar en local (con Docker)

- **Sitio estático compilado (`public_site/`, puerto `8081`):**
  ```powershell
  docker compose --profile pages up
  ```
  Abrir `http://localhost:8081`

- **Espejo original (`websites/`, puerto `8080`, requiere tener esa carpeta local):**
  ```powershell
  docker compose up
  ```
  Abrir `http://localhost:8080`

## Regenerar el sitio estático

```powershell
python build_static.py
```

Opciones útiles para reducir aún más el peso:

```powershell
python build_static.py --max-dim 1280 --jpeg-quality 68
python build_static.py --langs es
```
