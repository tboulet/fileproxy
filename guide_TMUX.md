# TMUX Quick Reference for fileproxy

TMUX lets you run the fileproxy server in a persistent terminal session that survives SSH disconnections. This is essential on HPC clusters where you SSH into a login node, start the server, and then disconnect.

## Installation

```bash
sudo apt install tmux  # Debian/Ubuntu
```

## Basic Usage

### Create a new session and start the server

```bash
tmux new -s fileproxy
```

This create and log into a new TMUX session (named "fileproxy" for example). Start the server there:

```bash
python server_script.py
```

### Detach from the session (leave it running)

Press: **Ctrl+B**, then release both keys, then press **D**.

The session and thus the server keeps running in the background, even if you SSH out.

### Re-attach to the session (enter the TMUX session again)

```bash
tmux attach -t fileproxy
```

### List active sessions

```bash
tmux ls
```

### Kill a session

From inside the TMUX session:
```bash
exit
```

Or from outside:
```bash
tmux kill-session -t fileproxy
```

## HPC Note: Multiple Login Nodes

On clusters with multiple login nodes (e.g., Jean Zay has `jean-zay1`, `jean-zay2`, etc.), TMUX sessions are **local to the login node where they were created**.

If you created a TMUX session on `jean-zay1` but later get routed to `jean-zay2`, `tmux ls` will show nothing. You need to SSH into the specific login node:

```bash
ssh jean-zay1
tmux ls
tmux attach -t fileproxy
```

This does not affect fileproxy's operation — the shared filesystem means the server's files are visible from any node regardless. It only affects your ability to see/manage the TMUX session itself.

## Verifying the Server is Running

If you're unsure whether the server is still alive:

1. SSH into the login node where you started it
2. Run `tmux ls` to see if the session exists
3. Attach to it (`tmux attach -t fileproxy`) and check the terminal output

Server logs are also written to `{base_dir}/logs/` (by default `/tmp/fileproxy-{user}/logs/`), so you can check those from any node:

```bash
ls /tmp/fileproxy-$(whoami)/logs/
cat /tmp/fileproxy-$(whoami)/logs/server_*.log
```
