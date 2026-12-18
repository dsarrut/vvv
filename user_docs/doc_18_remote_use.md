# Remote Use (SSH)

How to use VVV on images that stay on a remote Linux server, from a laptop. The usual `ssh -X` does not work from a Mac. A virtual display on the server, shown on the laptop with VNC, works without administrator rights: the images and the rendering stay on the server, only the picture travels.

---

## Why `ssh -X` Fails From a Mac

VVV draws with OpenGL 3.0 or later. With `ssh -X` or `ssh -Y`, the window is drawn by XQuartz on the Mac, and XQuartz only offers OpenGL 1.4 to remote programs. VVV then stops at start:

```
No matching fbConfigs or visuals found
glx: failed to create drisw screen
Glfw Error 65543: Requested OpenGL version 3.0, got version 1.4
python: .../glfw/src/window.c:533: glfwSetWindowPos: Assertion `window != NULL' failed.
Aborted (core dumped)
```

VVV cannot catch this error. When it detects X forwarding (an SSH session with a `DISPLAY` such as `localhost:10.0`), it prints a warning pointing to this page before it starts. Forcing software rendering (`LIBGL_ALWAYS_SOFTWARE=1`) does not help: the window is still drawn by XQuartz.

---

## Choosing a Method

**Table 1.** Ways to view images that are on a remote server.

| Method | When | Needs |
| :--- | :--- | :--- |
| VVV on the laptop, images mounted with `sshfs` (or copied) | the images fit in the laptop memory | `sshfs` (macFUSE on a Mac), or `rsync` |
| **Virtual display + VNC** (below) | large images, no administrator rights on the server | `Xvfb` on the server (often installed), `x11vnc` (can be installed in your home folder) |
| VirtualGL | the server has a GPU | VirtualGL on the server and the laptop (administrator rights) |

With a virtual display, VVV renders in software on the server (Mesa `llvmpipe`, OpenGL 4.5), which is enough for VVV.

---

## Virtual Display + VNC

`Xvfb` is a virtual screen on the server, `x11vnc` shows it to a VNC viewer, and an SSH tunnel carries the VNC connection, so nothing is open to the network.

### 1. Check What the Server Has

```bash
which Xvfb x11vnc xauth xdpyinfo mcookie
```

`Xvfb` is needed; ask your administrator if it is missing. `x11vnc` can be installed in your home folder (step 2).

### 2. Install `x11vnc` Without Administrator Rights (Debian, Ubuntu)

```bash
mkdir -p ~/opt/x11vnc && cd ~/opt/x11vnc
apt download x11vnc libvncserver1 libvncclient1
for f in *.deb; do dpkg-deb -x "$f" .; done
```

`x11vnc` is then `~/opt/x11vnc/usr/bin/x11vnc`, and its libraries are in `~/opt/x11vnc/usr/lib/x86_64-linux-gnu` (`LD_LIBRARY_PATH`). If `x11vnc` still reports a missing library, download that package the same way.

### 3. Set a VNC Password (Once)

```bash
LD_LIBRARY_PATH=~/opt/x11vnc/usr/lib/x86_64-linux-gnu ~/opt/x11vnc/usr/bin/x11vnc -storepasswd
```

The password is saved in `~/.vnc/passwd`.

### 4. The `vvv-remote` Script

Save it on the server, e.g. as `~/bin/vvv-remote`, and make it executable (`chmod +x`). It starts the virtual display and the VNC server the first time, reuses them the next times, then runs VVV on that display.

```bash
#!/usr/bin/env bash
# vvv-remote: run vvv on a virtual display of this server, seen from a
# laptop with VNC. Based on the script of lesaintjerome (vvv issue #66).
# See user_docs/doc_18_remote_use.md.
set -euo pipefail

DISPLAY_NUM="${VVV_DISPLAY_NUM:-123}"   # any free display number
VNC_PORT="${VVV_VNC_PORT:-59123}"
SCREEN="${VVV_SCREEN:-1920x1080x24}"    # the size of the virtual screen
X11VNC="${X11VNC:-$HOME/opt/x11vnc/usr/bin/x11vnc}"
X11VNC_LIBS="${X11VNC_LIBS:-$HOME/opt/x11vnc/usr/lib/x86_64-linux-gnu}"
STATE_DIR="$HOME/.local/state/vvv-remote"

export DISPLAY=":$DISPLAY_NUM"
export XAUTHORITY="$STATE_DIR/Xauthority"
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"

command -v vvv >/dev/null || { echo "vvv not found: activate its environment first." >&2; exit 1; }
[ -f "$HOME/.vnc/passwd" ] || { echo "No VNC password: run 'x11vnc -storepasswd' first." >&2; exit 1; }

# A private X cookie: only you can use the virtual display
if [ ! -s "$XAUTHORITY" ]; then
    touch "$XAUTHORITY"
    chmod 600 "$XAUTHORITY"
    xauth -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"
fi

display_up() { xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; }

# Virtual display: started once, reused by the next runs
if display_up; then
    pgrep -u "$USER" -f "Xvfb $DISPLAY( |$)" >/dev/null || {
        echo "Display $DISPLAY belongs to someone else: set VVV_DISPLAY_NUM." >&2; exit 1; }
else
    nohup Xvfb "$DISPLAY" -screen 0 "$SCREEN" -nolisten tcp -auth "$XAUTHORITY" \
        > "$STATE_DIR/xvfb.log" 2>&1 < /dev/null &
    for _ in $(seq 50); do display_up && break; sleep 0.2; done
    display_up || { echo "Xvfb did not start, see $STATE_DIR/xvfb.log" >&2; exit 1; }
fi

# VNC server, only reachable through the SSH tunnel (-localhost)
if ! pgrep -u "$USER" -f "x11vnc.*-rfbport $VNC_PORT" >/dev/null; then
    env LD_LIBRARY_PATH="$X11VNC_LIBS${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
        nohup "$X11VNC" -display "$DISPLAY" -auth "$XAUTHORITY" \
        -localhost -no6 -forever -rfbauth "$HOME/.vnc/passwd" -rfbport "$VNC_PORT" \
        -noxfixes -clear_keys \
        > "$STATE_DIR/x11vnc.log" 2>&1 < /dev/null &
    sleep 1
    pgrep -u "$USER" -f "x11vnc.*-rfbport $VNC_PORT" >/dev/null || {
        echo "x11vnc did not start, see $STATE_DIR/x11vnc.log" >&2; exit 1; }
fi

echo "vvv on display $DISPLAY, VNC on localhost:$VNC_PORT"
exec vvv "$@"
```

The settings at the top can be changed with environment variables, e.g. `VVV_SCREEN=2560x1440x24 vvv-remote ct.mha`. If `x11vnc` is installed on the server, set `X11VNC=x11vnc`.

### 5. On the Laptop

Add an entry to `~/.ssh/config` that opens the tunnel:

```
Host server-vnc
    HostName server.example.org
    User me
    LocalForward 59123 localhost:59123
```

Then:

```bash
# on the laptop
ssh server-vnc

# on the server, in this SSH session
vvv-remote ct.mha
```

Connect a VNC viewer to `localhost:59123`, with the password of step 3. On a Mac, the **Screen Sharing** app is enough: `open vnc://localhost:59123` (or Finder → Go → Connect to Server). On Linux or Windows, TigerVNC's viewer works.

VVV can be closed and run again: the virtual display and the VNC server keep running, and the viewer stays connected. To stop them: `pkill -u $USER -f "Xvfb :123"` and `pkill -u $USER x11vnc`.

---

## File Dialogs

On Linux, VVV opens files with `zenity`, else `kdialog`. When neither is installed, as on many servers, VVV shows its own file dialog. It does not ask before overwriting a file when saving.

Without a D-Bus session, `zenity` can take about 30 seconds to appear. VVV sets `NO_AT_BRIDGE=1` and `GTK_A11Y=none` for it, which usually avoids the wait. If it is still slow, run VVV in its own D-Bus session: replace the last line of the script with `exec dbus-run-session -- vvv "$@"`.

---

## Known Problems

**Table 2.** Problems seen with a virtual display and VNC, and their fixes (already in the script).

| Problem | Fix |
| :--- | :--- |
| `x11vnc` crashes (`caught signal: 11` after `initialize_xfixes()` in its log), the mouse cursor behaves strangely | `-noxfixes` |
| A key stays pressed, e.g. Tab: the focus keeps moving over the fields | `-clear_keys` |
| The VVV window cannot be moved or resized | there is no window manager on the virtual display: choose the screen size with `VVV_SCREEN` |
| Very slow rendering of large volumes | software rendering on the server CPU: use fewer viewers, or VirtualGL on a server with a GPU |

**Security on a shared server.** The script keeps the display and the VNC server to you: `Xvfb -nolisten tcp` with a private cookie (`XAUTHORITY` readable only by you), `x11vnc -localhost` with a password, and the connection goes through the SSH tunnel.
