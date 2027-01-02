#!/usr/bin/env node
"use strict";

const { createHash } = require("node:crypto");
const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { name, snowTargets, version } = require("./package.json");

const windows = process.platform === "win32";
const executable = windows ? "snow.exe" : "snow";

function cacheDirectory() {
  const home = os.homedir();
  if (windows) {
    return path.join(process.env.LOCALAPPDATA || path.join(home, "AppData", "Local"),
      "SnowAgent", "Cache", "npm");
  }
  const defaultCache = process.platform === "darwin" ? "Library/Caches" : ".cache";
  const cache = process.env.XDG_CACHE_HOME;
  return path.join(cache && path.isAbsolute(cache) ? cache : path.join(home, defaultCache),
    name, "npm");
}

function unpack(packagePath, bundle) {
  const cache = cacheDirectory();
  const destination = path.join(cache, version + "-" + bundle.sha256.slice(0, 20));
  const binary = path.join(destination, executable);
  if (fs.existsSync(binary)) return binary;

  if (process.stderr.isTTY) {
    fs.writeSync(process.stderr.fd, "Preparing Snow for first use. This may take a moment.\n");
  }

  const archive = path.join(path.dirname(packagePath), bundle.file);
  const digest = createHash("sha256").update(fs.readFileSync(archive)).digest("hex");
  if (digest !== bundle.sha256) throw new Error("The bundled Snow archive failed its SHA-256 check.");

  fs.mkdirSync(cache, { recursive: true, mode: 0o700 });
  const staging = fs.mkdtempSync(path.join(cache, ".unpack-"));
  try {
    const tar = windows
      ? path.join(process.env.SystemRoot || "C:\\Windows", "System32", "tar.exe")
      : "tar";
    const result = spawnSync(tar, ["-xf", archive, "-C", staging], { encoding: "utf8", windowsHide: true });
    if (result.error || result.status !== 0) {
      throw new Error("Could not unpack Snow: " + (result.error?.message || result.stderr.trim()));
    }
    const directory = path.join(staging, bundle.root);
    if (!fs.existsSync(path.join(directory, executable)) ||
        !fs.statSync(path.join(directory, "_internal"), { throwIfNoEntry: false })?.isDirectory()) {
      throw new Error("The bundled Snow installation is incomplete.");
    }
    try {
      fs.renameSync(directory, destination);
    } catch (error) {
      if (!fs.existsSync(binary)) throw error; // Another first launch may have installed it.
    }
    return binary;
  } finally {
    fs.rmSync(staging, { recursive: true, force: true });
  }
}

function launch() {
  const target = snowTargets[process.platform + "-" + process.arch];
  const musl = process.platform === "linux" &&
    !process.report.getReport().header.glibcVersionRuntime;
  if (!target || musl) {
    throw new Error("No bundled executable for " + process.platform + "/" + process.arch +
      (musl ? " without glibc" : "") + ". See https://github.com/snow-ai-labs/snow-agent#安装");
  }

  let packagePath;
  try {
    packagePath = require.resolve(target + "/package.json");
  } catch (error) {
    if (error.code !== "MODULE_NOT_FOUND") throw error;
    throw new Error("Missing platform package " + target +
      ". Reinstall with npm install -g --include=optional snow-agent.");
  }
  const platformPackage = require(packagePath);
  if (platformPackage.version !== version) {
    throw new Error("The Snow launcher and platform package versions differ. Reinstall snow-agent.");
  }

  const binary = unpack(packagePath, platformPackage.snowBundle);
  const child = spawn(binary, process.argv.slice(2), { stdio: "inherit" });
  // Terminal Ctrl+C goes to the shared process group. Keep the wrapper alive while Snow handles it.
  process.on("SIGINT", () => {});
  process.on("SIGTERM", () => child.kill("SIGTERM"));
  child.on("error", fail);
  child.on("exit", (code, signal) => {
    process.exitCode = code ?? (128 + (os.constants.signals[signal] || 0));
  });
}

function fail(error) {
  console.error("snow: " + error.message);
  process.exitCode = 1;
}

try {
  launch();
} catch (error) {
  fail(error);
}
