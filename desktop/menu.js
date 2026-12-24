"use strict";

/** The application menu. No Electron imports; covered by `node --test`. */

const DOCUMENTATION_URL = "https://github.com/Open-Source-Legal/OpenContracts#readme";

function menuTemplate({ platform, signInAgain, openDataFolder, openLog, openLink }) {
  return [
    // macOS takes Quit, Copy and Paste from the menu bar: without these menus
    // their keyboard shortcuts do nothing.
    ...(platform === "darwin" ? [{ role: "appMenu" }] : []),
    { role: "fileMenu" },
    { role: "editMenu" },
    { role: "viewMenu" },
    { role: "windowMenu" },
    {
      role: "help",
      submenu: [
        { label: "Documentation", click: () => openLink(DOCUMENTATION_URL) },
        { type: "separator" },
        // Electron passes the focused window as the second argument.
        { label: "Sign In Again", click: (_item, window) => signInAgain(window) },
        { label: "Open Data Folder", click: () => openDataFolder() },
        { label: "Open Log File", click: () => openLog() },
      ],
    },
  ];
}

module.exports = { DOCUMENTATION_URL, menuTemplate };
