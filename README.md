# Dual-Inversor Solar Telemetry System (Growatt + Solis)

Sistema autónomo 24/7 para consultar cada 5 minutos las APIs de dos inversores solares de distintas marcas (**Growatt TL-X** y **SolisCloud**), unificar la potencia en tiempo real (W) y energía diaria acumulada (kWh), almacenar el historial en **PostgreSQL**, visualizarlo en un **Panel Web privado con acceso familiar** y enviar reportes diarios + alertas de anomalías a **Discord**.

Toda la configuración sensible (credenciales de inversores, PostgreSQL, sesión web y token de Discord) se gestiona exclusivamente mediante variables de entorno en `.env`.

## Características Principales

- **Telemetría Dual Unificada:** Combina datos de **Growatt** (`growattServer`) y **SolisCloud** (API firmada HMAC-SHA1) en una sola tabla `mediciones` en PostgreSQL.
- **Panel Web Privado (`solar_web` en FastAPI + Chart.js):**
  - Acceso protegido con usuario y contraseña (`PBKDF2-HMAC-SHA256`), cookies `HttpOnly` firmadas con HMAC-SHA256 y bloqueo anti-fuerza bruta por IP.
  - Panel de Administrador para crear/eliminar cuentas personales de familiares, restablecer contraseñas y ajustar la tarifa eléctrica (`$ MXN/kWh`) y meta diaria.
  - Gráficas interactivas de potencia en tiempo real (W), generación diaria/mensual apilada (kWh), participación por inversor, récords históricos, ahorro estimado en pesos (`$ MXN`), CO₂ evitado y exportación a CSV (resumen diario y detalle cada 5 min).
- **Blindaje Anti-Congelamientos (4 capas):**
  - Timeouts explícitos `(15, 30)` inyectados en `requests.Session` (incluso dentro de `growattServer` para evitar bloqueos de lectura en `urllib3`).
  - Alarma dura a nivel de sistema operativo (`signal.SIGALRM`) + 3 reintentos por inversor.
  - Timeouts de conexión y consulta en PostgreSQL (`connect_timeout` y `statement_timeout`).
  - Hilo **Watchdog** independiente que reinicia el proceso automáticamente si el ciclo principal se detiene más de 10 minutos.
- **Filtro Nocturno Solis:** Filtra lecturas residuales en caché de SolisCloud (`<= 20 W` / equipo offline) durante la noche para mostrar `0 W` limpios sin afectar `eToday`.
- **Autorecuperación Intradía (Backfill):** Si se corta el WiFi en el sitio físico, al reconectarse los inversores el sistema descarga automáticamente el historial intradía de las nubes (`/v1/api/inverterDay` y `tlx_data`) y rellena los registros faltantes del día en PostgreSQL.
- **Reportes y Alertas en Discord:**
  - **Reporte diario inteligente:** A partir de las `19:00 hrs` (UTC-6) verifica cada 30 minutos que la generación haya llegado a `0 W` y envía el resumen diario completo.
  - **Monitor de anomalías:** Alerta automática con `@everyone` ante fallos de BD, caídas de APIs, inversores `OFFLINE` en horario solar, asimetría entre inversores o producción nula a mediodía, más aviso de recuperación.

## Estructura del Proyecto

- `solar_sync.py`: Servicio principal de recolección, backfill, watchdog y notificaciones a Discord.
- `web/`: Aplicación web privada en FastAPI con soporte PWA instalable (`app.py`, `Dockerfile`, `requirements.txt`, `static/`).
- `apps/desktop/`: Aplicación de escritorio para Windows (Electron + auto-actualizador `electron-updater`).
- `apps/android/`: Aplicación nativa para Android (Kotlin + WebView + auto-actualizador de APK).
- `.github/workflows/release.yml`: Compilación automática en la nube de `.exe` y `.apk` hacia GitHub Releases.
- `docker-compose.yml`: Contenedores de PostgreSQL 16 y `solar_web` (enlazado a `127.0.0.1:3000` detrás de Caddy HTTPS).
- `sacar_growatt.py` / `sacar_sn.py`: Scripts auxiliares para descubrir dispositivos y números de serie usando `.env`.
- `.env.example`: Plantilla de variables de entorno requeridas.

## Apps de Escritorio (Windows) y Celular (Android)

1. Ve a la pestaña **[Releases](https://github.com/Edu4rrdo/Dual-inversor-sistem/releases)** de este repositorio y descarga:
   - **Windows:** `Monitor-Solar-Setup-X.Y.Z.exe`
   - **Android:** `Monitor-Solar-vX.Y.Z.apk`
2. Para publicar una nueva versión de las apps automáticamente con GitHub Actions:
   ```bash
   git tag v1.0.1
   git push origin v1.0.1
   ```
   Tanto la app de Windows como la de Android detectarán la nueva versión al abrirse y ofrecerán actualizarse automáticamente. Los cambios en la web se reflejan al instante sin reinstalar las apps.

## Instalación y Uso

1. Clona el repositorio:
   ```bash
   git clone https://github.com/Edu4rrdo/Dual-inversor-sistem.git
   cd Dual-inversor-sistem
   ```

2. Crea tu archivo `.env` a partir de la plantilla y completa tus credenciales:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

3. Levanta PostgreSQL y el Panel Web privado con Docker:
   ```bash
   docker compose up -d --build
   ```

4. Instala las dependencias de Python para el recolector:
   ```bash
   pip install -r requirements.txt
   ```

5. Ejecuta el recolector:
   ```bash
   python3 -u solar_sync.py
   ```
