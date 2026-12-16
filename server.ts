import { spawn, spawnSync } from "child_process";
import fs from "fs";
import path from "path";

// Process supervisor for AI Studio environment
// Prefers workspace-local .pylibs so dependencies survive container resets, then launches server.py
const cwd = process.cwd();
const serverScript = path.resolve(cwd, "server.py");
const requirementsFile = path.resolve(cwd, "requirements.txt");
const pyLibsDir = path.resolve(cwd, ".pylibs");

const childEnv: NodeJS.ProcessEnv = { ...process.env };
if (fs.existsSync(pyLibsDir)) {
  childEnv.PYTHONPATH = childEnv.PYTHONPATH
    ? `${pyLibsDir}${path.delimiter}${childEnv.PYTHONPATH}`
    : pyLibsDir;
}

function ensurePythonDependencies() {
  const check = spawnSync(
    "python3",
    ["-c", "import uvicorn, fastapi, aiogram, aiohttp, dotenv, openai, google.genai"],
    { stdio: "ignore", env: childEnv }
  );

  if (check.status === 0 || !fs.existsSync(requirementsFile)) {
    return;
  }

  console.log("📦 Installing Python dependencies from requirements.txt into .pylibs...");
  const install = spawnSync(
    "pip3",
    ["install", "--no-cache-dir", "--break-system-packages", "--target", pyLibsDir, "-r", requirementsFile],
    { stdio: "inherit", env: childEnv }
  );

  if (install.status !== 0) {
    console.error("❌ Failed to install Python dependencies from requirements.txt");
    process.exit(install.status ?? 1);
  }

  childEnv.PYTHONPATH = childEnv.PYTHONPATH
    ? `${pyLibsDir}${path.delimiter}${childEnv.PYTHONPATH}`
    : pyLibsDir;
}

ensurePythonDependencies();

const args = [serverScript, ...process.argv.slice(2)];

console.log(`🚀 Starting Telegram Moderator (FastAPI + aiogram 3): python3 ${args.join(" ")}`);

const pyProcess = spawn("python3", args, {
  stdio: "inherit",
  env: childEnv,
});

pyProcess.on("error", (err) => {
  console.error("❌ Failed to start Python process:", err);
  process.exit(1);
});

pyProcess.on("exit", (code) => {
  process.exit(code ?? 0);
});

process.on("SIGINT", () => {
  pyProcess.kill("SIGINT");
});

process.on("SIGTERM", () => {
  pyProcess.kill("SIGTERM");
});
