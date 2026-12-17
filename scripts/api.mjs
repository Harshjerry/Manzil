import { execFileSync } from 'node:child_process';
import { existsSync, copyFileSync } from 'node:fs';

const win = process.platform === 'win32';
const py = win ? '.venv/Scripts/python.exe' : '.venv/bin/python';
const run = (cmd, args) => execFileSync(cmd, args, { stdio: 'inherit' });

if (process.argv[2] === 'setup') {
  if (!existsSync(py)) run(win ? 'python' : 'python3', ['-m', 'venv', '.venv']);
  run(py, ['-m', 'pip', 'install', '-q', '-r', 'backend/requirements.txt']);
  if (!existsSync('backend/.env')) copyFileSync('backend/.env.example', 'backend/.env');
} else {
  run(py, ['-m', 'uvicorn', 'app.main:app', '--app-dir', 'backend', '--reload', '--reload-dir', 'backend', '--port', '8000']);
}
