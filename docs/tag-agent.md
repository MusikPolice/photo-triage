# Tagging on another machine

A Windows PC with an NVIDIA graphics card tags photos about 20 times faster than the NUC's CPU: about 2–3 seconds a photo on an 8 GB card. The tagging agent (`tools/tag_agent.py`) lets such a PC take tagging work from the NUC while nobody is using it. It stops whenever a game or another program uses the GPU, someone uses the keyboard or mouse, it's within hours you set, or you pause it.

The PC only makes outgoing requests to the NUC: it needs no open port, and Ollama stays on the PC.

## Set it up

1. **Install Ollama and uv.** In PowerShell:

   ```powershell
   winget install Ollama.Ollama
   winget install astral-sh.uv
   ```

   Ollama runs in the background and listens only on the PC itself (`127.0.0.1:11434`). uv runs the agent, and fetches Python itself.

2. **Get the agent.** It's one file, with nothing to install:

   ```powershell
   mkdir $env:USERPROFILE\photo-triage
   curl.exe -o $env:USERPROFILE\photo-triage\tag_agent.py https://raw.githubusercontent.com/MusikPolice/photo-triage/main/tools/tag_agent.py
   ```

3. **Add the PC on the NUC.** On the photo-triage Activity page, under **Machines**, choose **Add a machine** and give it a name. The page shows a command with the PC's key in it, once. Copy it.

4. **Run it once from that folder,** with the command the page gave you, for example:

   ```powershell
   cd $env:USERPROFILE\photo-triage
   uv run tag_agent.py --server http://192.168.1.20:8000 --key Xk3…
   ```

   The first run saves the server and key in `%APPDATA%\photo-triage\tag-agent.json`, and downloads the model (about 3 GB) before its first photo. On the Activity page the PC shows as **Free**, **Tagging**, or **Busy** and why. Ctrl-C stops it.

5. **Start it when you sign in.** Create a scheduled task:

   ```powershell
   schtasks /Create /SC ONLOGON /TN "photo-triage tagging" /TR "uv run --directory %USERPROFILE%\photo-triage tag_agent.py"
   ```

   Remove it with `schtasks /Delete /TN "photo-triage tagging"`.

## Choosing when it tags

Edit `%APPDATA%\photo-triage\tag-agent.json`:

| Setting | Default | Meaning |
|---|---|---|
| `idle_minutes` | `30` | Tag only after this long with no keyboard or mouse use. |
| `hours` | `""` | Hours it never tags, in local time and the same format as the NUC's `WORKER_QUIET_HOURS`, e.g. `"Mon-Fri 17:00-23:00; Sat-Sun 08:00-23:00"`. |
| `gpu_busy_percent` | `30` | Between photos, a GPU busier than this means another program is using it. |
| `ollama_url` | `http://127.0.0.1:11434` | Where Ollama is. |

To stop and start tagging by hand: `uv run tag_agent.py pause` and `uv run tag_agent.py resume`. `uv run tag_agent.py status` says whether it would tag right now, and if not, why.

## If something's wrong

- **"The NUC refused this machine's key":** the key was revoked on the Activity page, or mistyped. Add the PC again and run the new command.
- **Busy: "Ollama isn't answering":** start Ollama from the Start menu, or check `ollama list` in PowerShell.
- **The PC shows "Not seen lately":** the agent isn't running, or can't reach the NUC's address. Try opening `http://<NUC>:<port>/activity` in the PC's browser.
- **A photo the PC was working on when it shut down** goes back to the NUC's queue after 10 minutes. Nothing is lost.
