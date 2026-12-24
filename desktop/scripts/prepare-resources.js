"use strict";

/**
 * Collects in desktop/staged/ what an installed app needs beside Electron:
 *
 *   python/   a relocatable Python with requirements/lite.txt installed
 *   models/   the embedding model and NLTK data, so the app works offline
 *   backend/  manage.py, config/ and opencontractserver/, tracked files only
 *
 * electron-builder.yml copies them, and the frontend build, into the app. Needs
 * `uv` and `git`. Builds for the machine it runs on: the wheels are native.
 */

const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const PYTHON_VERSION = "3.12.13";
const REPOSITORY = path.resolve(__dirname, "..", "..");
const STAGED = path.resolve(__dirname, "..", "staged");
const FRONTEND_BUILD = path.join(REPOSITORY, "frontend", "dist");

const BACKEND_SOURCES = ["manage.py", "LICENSE", "config", "opencontractserver"];
const NOT_AT_RUNTIME = ["opencontractserver/tests/"];

// Parts of the Python distribution no server needs: headers, the Tk toolkit,
// the standard library's own tests, and on Windows the commands of the packages,
// which have the path of the build machine in them.
const UNUSED_PYTHON_PARTS = [
  "include",
  "share",
  "Scripts",
  "tcl",
  "lib/tcl",
  "lib/tk",
  "lib/itcl",
  "lib/thread",
  "lib/pkgconfig",
  "lib/libtcl9.0.so",
  "lib/libtcl9tk9.0.so",
];
const UNUSED_STDLIB_PARTS = ["test", "idlelib", "tkinter", "turtledemo", "ensurepip"];

// Tools for developers and operators that requirements/base.txt includes.
const UNUSED_PACKAGES = ["flower", "ipython", "jedi", "pip"];

// Windows opens no path longer than 260 characters. This leaves 80 for
// C:\Users\<name>\AppData\Local\Programs\opencontracts-desktop\resources\ and
// some to spare. Only compiled files are longer; without one, Python compiles
// the source when it is needed.
const MAX_COMPILED_PATH_LENGTH = 160;

const staged = (...parts) => path.join(STAGED, ...parts);

const pythonExecutable = (root, platform = process.platform) =>
  platform === "win32" ? path.join(root, "python.exe") : path.join(root, "bin", "python3");

const standardLibrary = (root, platform = process.platform) =>
  platform === "win32"
    ? path.join(root, "Lib")
    : path.join(root, "lib", `python${PYTHON_VERSION.split(".").slice(0, 2).join(".")}`);

/** Those of the repository's files that make up the backend. */
const backendFiles = (files) =>
  files.filter((file) => !NOT_AT_RUNTIME.some((prefix) => file.startsWith(prefix)));

function run(command, args, options = {}) {
  console.log(`> ${path.basename(command)} ${args.join(" ")}`);
  execFileSync(command, args, { stdio: "inherit", cwd: REPOSITORY, ...options });
}

function installPython() {
  const downloads = staged("download");
  run("uv", ["python", "install", PYTHON_VERSION, "--install-dir", downloads, "--no-bin"], {
    // Not this computer's Python: keep it out of the Windows registry.
    env: { ...process.env, UV_PYTHON_INSTALL_REGISTRY: "0" },
  });
  const [distribution] = fs
    .readdirSync(downloads, { withFileTypes: true })
    .filter((entry) => entry.isDirectory() && entry.name.startsWith(`cpython-${PYTHON_VERSION}`));
  const root = staged("python");
  fs.renameSync(path.join(downloads, distribution.name), root);
  fs.rmSync(downloads, { recursive: true });

  const python = pythonExecutable(root);
  run("uv", [
    ...["pip", "install", "--python", python, "--requirement", "requirements/lite.txt"],
    // Straight into this Python (it is nobody else's), and as copies: hard
    // links would tie the files to uv's cache.
    ...["--break-system-packages", "--link-mode", "copy"],
  ]);
  run("uv", ["pip", "uninstall", "--python", python, "--break-system-packages", ...UNUSED_PACKAGES]);
  for (const part of UNUSED_PYTHON_PARTS) {
    fs.rmSync(path.join(root, part), { recursive: true, force: true });
  }
  for (const part of UNUSED_STDLIB_PARTS) {
    fs.rmSync(path.join(standardLibrary(root), part), { recursive: true, force: true });
  }
  removePackageTests(path.join(standardLibrary(root), "site-packages"));
  return python;
}

/** The test suites that packages install with themselves: 170 MB. */
function removePackageTests(folder) {
  for (const entry of fs.readdirSync(folder, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const child = path.join(folder, entry.name);
    if (entry.name === "tests") fs.rmSync(child, { recursive: true });
    else removePackageTests(child);
  }
}

function downloadModels(python) {
  run(python, ["-m", "nltk.downloader", "-d", staged("models", "nltk"), "stopwords", "punkt"]);
  const download = [
    "import sys",
    "from fastembed import TextEmbedding",
    "from opencontractserver.constants.embeddings import LOCAL_ONNX_EMBEDDER_MODEL as model",
    "list(TextEmbedding(model, cache_dir=sys.argv[1]).embed(['warm up']))",
  ].join("\n");
  run(python, ["-c", download, staged("models", "embedder")], {
    // Windows users may not create symbolic links, so an installer cannot have any.
    env: { ...process.env, HF_HUB_DISABLE_SYMLINKS: "1" },
  });
}

function trackedBackendFiles(repository) {
  const listed = execFileSync(
    "git",
    ["ls-files", "-z", "--cached", "--", ...BACKEND_SOURCES],
    { cwd: repository, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 }
  );
  return backendFiles(listed.split("\0").filter(Boolean));
}

function copyBackend() {
  for (const file of trackedBackendFiles(REPOSITORY)) {
    const target = staged("backend", file);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.copyFileSync(path.join(REPOSITORY, file), target);
  }
}

/**
 * Compile everything now, because the installed app cannot write the result
 * next to its sources and would compile on every start. The files are marked as
 * valid whatever the date of their source, which copying changes.
 */
function compile(python) {
  for (const folder of [standardLibrary(staged("python")), staged("backend")]) {
    try {
      // -f: also what Python compiled while it ran above, which depends on dates.
      run(python, [
        ...["-m", "compileall", "-f", "-qq", "-j", "0"],
        ...["--invalidation-mode", "unchecked-hash", folder],
      ]);
    } catch {
      // Some packages ship templates and samples that are not valid Python.
      console.log(`Not every file in ${folder} is Python 3; the rest is compiled.`);
    }
  }
}

function removeLongCompiledPaths(root) {
  for (const file of fs.readdirSync(root, { recursive: true })) {
    if (file.endsWith(".pyc") && file.length > MAX_COMPILED_PATH_LENGTH) {
      fs.rmSync(path.join(root, file));
    }
  }
}

function main() {
  if (!fs.existsSync(path.join(FRONTEND_BUILD, "index.html"))) {
    throw new Error("No frontend build. Run 'yarn install && yarn build' in frontend/ first.");
  }
  fs.rmSync(STAGED, { recursive: true, force: true });
  fs.mkdirSync(STAGED, { recursive: true });
  const python = installPython();
  downloadModels(python);
  copyBackend();
  compile(python);
  removeLongCompiledPaths(STAGED);
}

if (require.main === module) main();

module.exports = {
  MAX_COMPILED_PATH_LENGTH,
  backendFiles,
  pythonExecutable,
  removeLongCompiledPaths,
  removePackageTests,
  standardLibrary,
  trackedBackendFiles,
};
