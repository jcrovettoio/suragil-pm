# SurAgil.pm

Gestión de proyectos y tareas para equipos educativos, inspirada en Ora.pm. Desarrollada para el **Liceo Bicentenario Politécnico Luis Cruz Martínez** (LBPLCM), Puerto Natales.

![Tablero de SurAgil.pm](docs/tablero.png)

## Qué hace

- **Formas de gestión por proyecto**: Kanban, Scrum, GTD, Matriz de Eisenhower, Design Thinking y Lean. Cada una trae sus etapas, etiquetas sugeridas, límite de trabajo en curso y una guía de uso. Las etapas se pueden renombrar.
- **Vistas**: Tablero, Matriz de Eisenhower (urgente/importante), Tabla agrupable, Lista, Línea de tiempo (Gantt), Calendario, Resumen y Actualizaciones.
- **Tarjetas**: responsable, fechas, prioridad, etiquetas, estimación, hito, lista de verificación, comentarios con menciones `@usuario` y cronómetro.
- **Colaboración**: invita a varias personas de una vez pegando una lista de correos (de Excel o del correo), con sugerencias de tus otros proyectos. Invitación por correo a un proyecto (gestor, colaborador o lector) o solo a tarjetas específicas (invitados). También por enlace con vencimiento, por WhatsApp o desde tu propio correo.
- **Cuentas**: perfil con foto, preferencias, tema oscuro, avisos por correo y recuperación de clave con un código enviado al correo.
- **Diseño responsivo**: se usa en computadores, tablets, pantallas grandes («Modo pantalla») y celulares.
- **Sin dependencias**: un solo archivo de Python 3 (biblioteca estándar) y SQLite. Hace respaldos diarios automáticos.

![Línea de tiempo](docs/linea-de-tiempo.png)

---

## Usar la versión en línea

Si tu institución ya publicó SurAgil.pm, entra a su dirección (por ejemplo `https://suragil-pm.netlify.app`), pulsa **Crear cuenta** e ingresa. Al principio no verás proyectos de otras personas: aparecen cuando alguien te invita. También puedes crear los tuyos.

## Publicarlo en internet

GitHub guarda el código, pero no ejecuta el servidor; GitHub Pages tampoco sirve, porque solo publica páginas estáticas. Hay dos versiones del servidor con la misma interfaz: `netlify/functions/api.mts` (Netlify Functions + Netlify Database, Postgres) y `app/server.py` (Python + SQLite, para Fly.io, Render o un servidor propio).

### Opción N — Netlify (recomendada)

1. En <https://app.netlify.com>, ve a **Add new project → Import an existing project → GitHub** y elige este repositorio (o un fork). Netlify lee `netlify.toml`.
2. En **Project configuration → Environment variables** agrega `ADMIN_EMAILS=tu.correo@dominio.cl` y `OPEN_REGISTRATION=true`.
3. Despliega. Netlify crea la base de datos Postgres (Netlify Database) y aplica las migraciones de `netlify/database/migrations`.
4. Abre la dirección `https://NOMBRE.netlify.app` y crea tu cuenta con el correo de `ADMIN_EMAILS`.
5. En la app, ve a **Configurar correo** y conecta Gmail con una *clave de aplicación* (Netlify permite el puerto 587).

Para probarlo en tu equipo: `npm install` y `npx netlify dev`.

### Opción A — Fly.io

Fly.io permite enviar correo por SMTP (por ejemplo Gmail, puerto 587) y tiene discos persistentes. Cobra por uso; una máquina pequeña con 1 GB de disco cuesta unos pocos dólares al mes. Revisa el precio vigente en <https://fly.io/pricing>.

1. Crea una cuenta en <https://fly.io> e instala `flyctl`: `curl -L https://fly.io/install.sh | sh`
2. Clona este repositorio y entra a la carpeta:
   `git clone https://github.com/jcrovettoio/suragil-pm && cd suragil-pm`
3. En `fly.toml`, cambia `app = "suragil-lbplcm"` por un nombre libre.
4. Crea la aplicación sin desplegar: `fly launch --no-deploy --copy-config`
5. Define quién administra y la dirección pública:
   `fly secrets set ADMIN_EMAILS=tu.correo@dominio.cl BASE_URL=https://NOMBRE.fly.dev`
6. Despliega: `fly deploy`
7. Deja **una sola máquina**, porque SQLite no se comparte entre máquinas: `fly scale count 1`
8. Abre `https://NOMBRE.fly.dev` y crea tu cuenta con el correo de `ADMIN_EMAILS`. Esa cuenta queda como administradora.
9. En la app, ve a **Configurar correo** y conecta Gmail con una *clave de aplicación*.

### Opción B — Render (plan pagado)

El plan gratuito de Render no tiene disco persistente y bloquea el correo SMTP. Usa el plan «Starter».

1. En <https://render.com>, ve a **New → Blueprint** y elige este repositorio. Render lee `render.yaml`.
2. Completa `ADMIN_EMAILS` y `BASE_URL` (la dirección `https://...onrender.com` que te asigne).
3. Despliega y crea tu cuenta con el correo de administración.

### Opción C — Servidor propio (Debian/Ubuntu)

Descarga el `.deb` desde **Releases** e instálalo:

```bash
sudo apt install ./suragil_X.Y.Z_all.deb
suragil abrir
```

Para publicarlo en internet, ponlo detrás de Apache o Nginx con HTTPS (Let's Encrypt). En `/etc/suragil/config.json` define `"base_url": "https://tu-dominio"` y `"trust_proxy": true`, y luego ejecuta `suragil reiniciar`. Comandos útiles: `suragil estado`, `suragil diagnostico`, `suragil probar-correo`, `suragil clave correo NuevaClave`, `suragil respaldo`.

### Probarlo en tu equipo sin instalar

```bash
cd app && python3 server.py     # abre http://localhost:8080
```

---

## Configuración

Se configura con variables de entorno (en la nube) o con `config.json` (en un servidor propio).

| Variable | `config.json` | Para qué sirve |
|---|---|---|
| `PORT` / `HOST` | `port` / `host` | Puerto y dirección donde escucha (por defecto `8080` / `0.0.0.0`). |
| `BASE_URL` | `base_url` | Dirección pública, usada en los enlaces de invitación. Ej.: `https://suragil.ejemplo.cl`. |
| `OPEN_REGISTRATION` | `open_registration` | `true`: cualquiera puede crear una cuenta. `false`: solo con invitación. |
| `REGISTRATION_DOMAINS` | `registration_domains` | Limita el registro abierto a dominios, por ejemplo `lbplcm.cl`. |
| `ADMIN_EMAILS` | `admin_emails` | Correos de administración (separados por coma). **Defínelo siempre en internet**: sin él, la primera cuenta creada queda como administradora. |
| `TRUST_PROXY` | `trust_proxy` | `1` detrás de un proxy HTTPS (Fly, Render, Apache): activa cookies seguras y la IP real del cliente. |
| `RUMBO_DATA` | — | Carpeta de datos (base de datos, respaldos). En el contenedor es `/data`. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_SECURITY` | `smtp` | Correo saliente opcional. Es más fácil configurarlo desde la app, en **Configurar correo**. |

## Seguridad

- **Claves:** se guardan con PBKDF2-SHA256 (200 000 iteraciones). La sesión usa una cookie `HttpOnly` y `SameSite=Lax`, que además es `Secure` bajo HTTPS.
- **Límites de intentos por conexión:** al ingresar, al registrarse, al pedir un código de recuperación y al unirse por enlace.
- **Cabeceras de seguridad:** CSP, `X-Frame-Options`, HSTS bajo HTTPS, `nosniff` y `Referrer-Policy`.
- **Datos privados por defecto:** cada persona ve solo sus proyectos y aquellos a los que la invitaron. La búsqueda de personas muestra solo a quienes ya comparten proyectos contigo.
- **Sin secretos en el repositorio:** la clave del correo se guarda en la base de datos del servidor y nunca vuelve al navegador.

Si encuentras una vulnerabilidad, escríbele a la persona que mantiene el repositorio en lugar de abrir un *issue* público.

## Desarrollo

- `app/server.py`: servidor y API REST (biblioteca estándar de Python 3.8+).
- `app/static/index.html`: aplicación web (HTML, CSS y JavaScript sin dependencias).
- `netlify/functions/api.mts` y `netlify/database/migrations/`: la misma API para Netlify Functions con Postgres. Los cambios de esquema se hacen solo con nuevos archivos de migración.
- `packaging/debian/` y `scripts/build-deb.sh`: construyen el paquete `.deb` con `bash scripts/build-deb.sh`.
- `Dockerfile`, `fly.toml`, `render.yaml`: despliegue en la nube.
- `.github/workflows/`: pruebas en cada cambio. Al crear una etiqueta `vX.Y.Z` se publica el `.deb` en **Releases**.

## Licencia

© JCrovetto – LBPLCM, 2026. Distribuido bajo **Creative Commons Atribución-CompartirIgual 4.0 Internacional (CC BY-SA 4.0)**. Ver [LICENSE](LICENSE).
