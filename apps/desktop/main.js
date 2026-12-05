const { app, BrowserWindow, Menu, dialog, shell } = require('electron');
const path = require('path');
const { autoUpdater } = require('electron-updater');

const APP_URL = 'https://dualinversor.duckdns.org';
let mainWindow = null;
let manualUpdateCheck = false;

autoUpdater.autoDownload = false;
autoUpdater.autoInstallOnAppQuit = true;

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 900,
    minHeight: 620,
    title: 'Monitor Solar Familiar',
    backgroundColor: '#0b1120',
    autoHideMenuBar: true,
    icon: path.join(__dirname, 'assets', 'icon.png'),
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
    },
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const parsed = new URL(url);
      if (parsed.hostname !== 'dualinversor.duckdns.org') {
        shell.openExternal(url);
        return { action: 'deny' };
      }
    } catch {
      return { action: 'deny' };
    }
    return { action: 'allow' };
  });

  mainWindow.webContents.on('did-fail-load', (_event, errorCode, _desc, validatedURL, isMainFrame) => {
    if (isMainFrame && errorCode !== -3 && validatedURL && !validatedURL.startsWith('file://')) {
      mainWindow.loadFile(path.join(__dirname, 'offline.html'));
    }
  });

  mainWindow.loadURL(APP_URL);

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

function buildMenu() {
  const template = [
    {
      label: 'Monitor Solar',
      submenu: [
        {
          label: 'Recargar',
          accelerator: 'CmdOrCtrl+R',
          click: () => {
            if (mainWindow) mainWindow.loadURL(APP_URL);
          },
        },
        {
          label: 'Buscar actualizaciones',
          click: () => {
            manualUpdateCheck = true;
            autoUpdater.checkForUpdates().catch((err) => {
              manualUpdateCheck = false;
              dialog.showMessageBox(mainWindow, {
                type: 'error',
                title: 'Error al buscar actualizaciones',
                message: 'No se pudo conectar con GitHub para revisar actualizaciones.',
                detail: err ? String(err.message || err) : '',
              });
            });
          },
        },
        { type: 'separator' },
        {
          label: 'Salir',
          accelerator: 'Alt+F4',
          click: () => app.quit(),
        },
      ],
    },
    {
      label: 'Ver',
      submenu: [
        { role: 'togglefullscreen', label: 'Pantalla completa' },
        { role: 'zoomIn', label: 'Acercar' },
        { role: 'zoomOut', label: 'Alejar' },
        { role: 'resetZoom', label: 'Tamaño normal' },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function setupAutoUpdater() {
  autoUpdater.on('update-available', (info) => {
    manualUpdateCheck = false;
    dialog
      .showMessageBox(mainWindow, {
        type: 'info',
        title: 'Nueva actualización disponible',
        message: `Hay una nueva versión disponible (${info.version}).`,
        detail: '¿Deseas descargar e instalar la actualización ahora?',
        buttons: ['Descargar e instalar', 'Más tarde'],
        defaultId: 0,
        cancelId: 1,
      })
      .then((res) => {
        if (res.response === 0) {
          autoUpdater.downloadUpdate().catch(() => {});
        }
      });
  });

  autoUpdater.on('update-not-available', () => {
    if (manualUpdateCheck) {
      manualUpdateCheck = false;
      dialog.showMessageBox(mainWindow, {
        type: 'info',
        title: 'Sin actualizaciones',
        message: `Ya tienes la última versión instalada (${app.getVersion()}).`,
      });
    }
  });

  autoUpdater.on('download-progress', (progress) => {
    if (mainWindow) {
      const pct = Math.round(progress.percent || 0);
      mainWindow.setTitle(`Monitor Solar Familiar — Descargando actualización (${pct}%)`);
    }
  });

  autoUpdater.on('update-downloaded', (info) => {
    if (mainWindow) {
      mainWindow.setTitle('Monitor Solar Familiar');
    }
    dialog
      .showMessageBox(mainWindow, {
        type: 'question',
        title: 'Actualización lista',
        message: `La versión ${info.version} se descargó correctamente.`,
        detail: 'La aplicación se reiniciará para completar la instalación.',
        buttons: ['Reiniciar e instalar', 'Al cerrar'],
        defaultId: 0,
        cancelId: 1,
      })
      .then((res) => {
        if (res.response === 0) {
          autoUpdater.quitAndInstall();
        }
      });
  });

  autoUpdater.on('error', () => {
    manualUpdateCheck = false;
    if (mainWindow) {
      mainWindow.setTitle('Monitor Solar Familiar');
    }
  });
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.whenReady().then(() => {
    buildMenu();
    createWindow();
    setupAutoUpdater();
    setTimeout(() => {
      autoUpdater.checkForUpdates().catch(() => {});
    }, 4000);
  });

  app.on('window-all-closed', () => {
    app.quit();
  });
}
