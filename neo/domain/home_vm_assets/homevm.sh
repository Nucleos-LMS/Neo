#!/bin/bash
# Neo home VM — host side. Lives at ~/.neo/homevm/homevm.sh on the Mac and is
# run by Neo's remote terminal (outbound-only; no port opens on the Mac).
#   install | ensure | status | stop | uninstall | view
#   shot | click X Y [n] [btn] [mods] | drag X1 Y1 X2 Y2 | mdown | mup | where | move X Y | type B64 | key KEYS | scroll up|down [n] | open URL
#   clipput B64 [new] | clipset | clipget        (the VM's CLIPBOARD selection, via xclip)
#   agent URL TOKEN | agentbench   (the realtime agent inside the VM: vm_agent.py)
#   size [MEMBYTES NCPU] | resize | health  
#   unwedge | redisplay           (hang recovery: input path / display+browser)
# Input = xdotool on the VM's own X display. The browser in the VM is never
# attached to anything: what Google sees is a person at a keyboard.
set -u
H="$HOME/.neo/homevm"; VM=neo-vm
export LIMA_HOME="$H/lima-home" PATH="$H/lima/bin:$PATH"
j() { printf '{"ok":%s,"step":"%s","msg":"%s"}\n' "$1" "$2" "$(printf %s "$3" | tr '"\n' "' " | cut -c1-400)"; }
g() { limactl shell --workdir / "$VM" -- env DISPLAY=:1 "$@"; }
state() { limactl list --format '{{.Status}}' "$VM" 2>/dev/null; }
# SIZE: half this Mac's RAM (4..8 GiB) and cores (2..4); 6 / 4 if
# unreadable. = home_vm.vm_size (tested). Applied only to a STOPPED VM.
size_for() {
  local mb=${1:-} nc=${2:-} m=6 c=4
  case "$mb" in ''|*[!0-9]*) ;; *) [ "$mb" -gt 0 ] && { m=$(( mb / 2 / 1073741824 )); [ $m -lt 4 ] && m=4; [ $m -gt 8 ] && m=8; } ;; esac
  case "$nc" in ''|*[!0-9]*) ;; *) [ "$nc" -gt 0 ] && { c=$(( nc / 2 )); [ $c -lt 2 ] && c=2; [ $c -gt 4 ] && c=4; } ;; esac
  echo "$c $m"
}
host_size() { size_for "$(sysctl -n hw.memsize 2>/dev/null)" "$(sysctl -n hw.ncpu 2>/dev/null)"; }
have_size() {
  local f="$LIMA_HOME/$VM/lima.yaml"; [ -f "$f" ] || return 0
  echo "$(sed -n 's/^cpus: *\([0-9][0-9]*\).*/\1/p' "$f" | head -1) $(sed -n 's/^memory: *"\{0,1\}\([0-9][0-9.]*\) *GiB.*/\1/p' "$f" | head -1)"
}
# Only cpus/memory change: the disk and its Chromium profiles are untouched.
apply_size() {
  local C M f="$LIMA_HOME/$VM/lima.yaml"
  [ -f "$f" ] || return 0
  [ "$(state)" = Running ] && return 0
  read -r C M <<<"$(host_size)"
  [ "$(have_size)" = "$C $M" ] && return 0
  if ! limactl edit --tty=false --cpus "$C" --memory "$M" "$VM" >>"$H/start.log" 2>&1 \
     || [ "$(have_size)" != "$C $M" ]; then
    # an old limactl: edit the two keys in place
    cp -p "$f" "$f.bak-size" && sed -i '' -e "s/^cpus:.*/cpus: $C/" -e "s/^memory:.*/memory: \"${M}GiB\"/" "$f"
  fi
  echo "$(date -u +%FT%TZ) sized $VM to ${C} cpus / ${M} GiB" >>"$H/start.log"
}
# xclip in the VM (the clipboard verbs). Idempotent: a no-op once installed.
XCLIP='command -v xclip >/dev/null || { sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q xclip || { sudo -n apt-get update -q && sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q xclip; }; } >/dev/null 2>&1 </dev/null; command -v xclip >/dev/null || { echo "xclip is not installed in the VM" >&2; exit 3; }'

case "${1:-status}" in
install)
  mkdir -p "$H"; cd "$H" || exit 1
  if [ ! -x "$H/lima/bin/limactl" ]; then
    # One fixed release, checked against the hash its makers publish (SHA256SUMS
    # of v2.3.2). To move on: change both, from the new release's SHA256SUMS.
    V=2.3.2; SUM=40fcf4757d218735382c25ac69b82eb6cff87e85f55eb476352372080d92cf51
    T=$(mktemp -d) || { j false install "no room for the lima download"; exit 1; }
    curl -fsSL -o "$T/l.tgz" "https://github.com/lima-vm/lima/releases/download/v$V/lima-$V-Darwin-arm64.tar.gz" || { rm -rf "$T"; j false install "lima download failed"; exit 1; }
    [ "$(shasum -a 256 "$T/l.tgz" | cut -d' ' -f1)" = "$SUM" ] || { rm -rf "$T"; j false install "the lima download is not the file its makers published"; exit 1; }
    mkdir -p lima && tar -xzf "$T/l.tgz" -C lima || { rm -rf "$T" lima; j false install "lima could not be unpacked"; exit 1; }
    rm -rf "$T"
    xattr -dr com.apple.quarantine lima 2>/dev/null
  fi
  [ -f "$H/neo-vm.yaml" ] || { j false install "neo-vm.yaml missing"; exit 1; }
  if [ -z "$(state)" ]; then
    read -r C M <<<"$(host_size)"
    sed -e "s/^cpus:.*/cpus: $C/" -e "s/^memory:.*/memory: \"${M}GiB\"/" "$H/neo-vm.yaml" >"$H/neo-vm.sized.yaml"
    limactl create --tty=false --name "$VM" "$H/neo-vm.sized.yaml" >"$H/create.log" 2>&1 || { j false install "create failed: $(tail -3 "$H/create.log")"; exit 1; }
  else apply_size; fi
  limactl start --tty=false "$VM" >"$H/start.log" 2>&1 || { j false install "start failed: $(tail -3 "$H/start.log")"; exit 1; }
  # Keep it alive: at login and every 5 min (a stopped VM is started again).
  P="$HOME/Library/LaunchAgents/com.neo.homevm.plist"; mkdir -p "$(dirname "$P")"
  cat >"$P" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.neo.homevm</string>
<key>ProgramArguments</key><array><string>/bin/bash</string><string>$H/homevm.sh</string><string>ensure</string></array>
<key>RunAtLoad</key><true/><key>StartInterval</key><integer>300</integer>
<key>StandardOutPath</key><string>$H/ensure.log</string><key>StandardErrorPath</key><string>$H/ensure.log</string>
</dict></plist>
PL
  launchctl bootout "gui/$(id -u)/com.neo.homevm" 2>/dev/null; launchctl bootstrap "gui/$(id -u)" "$P" 2>/dev/null
  j true install "$(limactl --version) $(state)" ;;
ensure)
  s=$(state); [ "$s" = Running ] || { apply_size; limactl start --tty=false "$VM" >>"$H/start.log" 2>&1; }
  g bash -c 'systemctl --user is-active neo-chromium >/dev/null || systemctl --user restart neo-xvfb neo-wm neo-vnc neo-chromium' 2>/dev/null
  g bash -c "$XCLIP" 2>/dev/null
  j true ensure "$(state)" ;;
status)
  s=$(state); b=$( [ "$s" = Running ] && g bash -c 'systemctl --user is-active neo-xvfb neo-chromium neo-vnc | tr "\n" ","' 2>/dev/null)
  read -r C M <<<"$(host_size)"; read -r hc hm <<<"$(have_size)"
  j true status "vm=${s:-absent} services=$b lima=$(limactl --version 2>/dev/null) size=${hc:-?}x${hm:-?}GiB want=${C}x${M}GiB" ;;
size)
  if [ $# -ge 3 ]; then read -r C M <<<"$(size_for "$2" "$3")"; else read -r C M <<<"$(host_size)"; fi
  read -r hc hm <<<"$(have_size)"
  j true size "cpus=$C mem_gib=$M have_cpus=${hc:-?} have_mem_gib=${hm:-?}" ;;
resize)
  # now: stop, size, start (every window closes; the disk is kept)
  read -r C M <<<"$(host_size)"
  [ "$(have_size)" = "$C $M" ] && { j true resize "already ${C} cpus / ${M} GiB"; exit 0; }
  limactl stop "$VM" >>"$H/start.log" 2>&1; apply_size
  limactl start --tty=false "$VM" >>"$H/start.log" 2>&1 || { j false resize "start failed: $(tail -3 "$H/start.log")"; exit 1; }
  g bash -c 'systemctl --user is-active neo-chromium >/dev/null || systemctl --user restart neo-xvfb neo-wm neo-vnc neo-chromium' 2>/dev/null
  read -r hc hm <<<"$(have_size)"
  [ "$hc $hm" = "$C $M" ] && j true resize "now ${hc} cpus / ${hm} GiB ($(state))" || { j false resize "config still ${hc:-?} cpus / ${hm:-?} GiB"; exit 1; } ;;
health)
  # = vm_agent.py health_line
  [ "$(state)" = Running ] || { j false health "vm is $(state)"; exit 1; }
  m=$(g bash -s 2>/dev/null <<'EOS' | tail -1
t=$(awk '/^MemTotal:/{print $2}' /proc/meminfo); a=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
st=$(awk '/^SwapTotal:/{print $2}' /proc/meminfo); sf=$(awk '/^SwapFree:/{print $2}' /proc/meminfo)
w=$(xdotool search --onlyvisible --class chromium 2>/dev/null | wc -l)
echo "total_kb=$t avail_kb=$a swap_used_kb=$(( ${st:-0} - ${sf:-0} )) windows=$(( w + 0 )) cpus=$(nproc) load=$(cut -d' ' -f1 /proc/loadavg)"
EOS
)
  case "$m" in total_kb=[0-9]*) j true health "$m" ;; *) j false health "cannot read the VM's memory"; exit 1 ;; esac ;;
stop) limactl stop "$VM" >/dev/null 2>&1; j true stop "$(state)" ;;
uninstall)
  launchctl bootout "gui/$(id -u)/com.neo.homevm" 2>/dev/null; rm -f "$HOME/Library/LaunchAgents/com.neo.homevm.plist"
  limactl delete -f "$VM" >/dev/null 2>&1; j true uninstall "removed (lima kept at $H/lima)" ;;
view)
  # Opens the VM's screen in macOS Screen Sharing on THIS Mac (loopback only).
  PW=$(g bash -c 'cat ~/.neo-vm/vnc.plain 2>/dev/null')
  open "vnc://:${PW}@127.0.0.1:5905" && j true view "opened Screen Sharing" ;;
shot)
  printf 'JPEG:'; g bash -c 'import -silent -window root -quality 70 jpeg:- | base64 -w0'; echo ;;
click)
  # click X Y [count] [button 1|2|3] [mods e.g. ctrl+shift]
  D=(); U=(); IFS=+ read -ra M <<<"${6:-}"; for k in ${M[@]+"${M[@]}"}; do [ -n "$k" ] && D+=(keydown "$k") && U+=(keyup "$k"); done
  g xdotool mousemove --sync "$2" "$3" ${D[@]+"${D[@]}"} click --repeat "${4:-1}" --delay 80 "${5:-1}" ${U[@]+"${U[@]}"} && j true click "$2,$3" ;;
drag) g xdotool mousemove --sync "$2" "$3" mousedown 1 mousemove --sync "$4" "$5" mouseup 1 && j true drag "$2,$3>$4,$5" ;;
mdown) g xdotool mousedown 1 && j true mdown ok ;;
mup) g xdotool mouseup 1 && j true mup ok ;;
where) g xdotool getmouselocation --shell | tr '\n' ' ' | sed 's/^/{"ok":true,"step":"where","msg":"/; s/ *$/"}\n/' ;;
rclick) g xdotool mousemove --sync "$2" "$3" click 3 && j true rclick "$2,$3" ;;
wins)
  # Windows = per-thread tabs: wins | newwin URL [PROFILE] | focus WID | closewin WID.
  # One line per visible browser window:
  #   WIN:<id>:<active 0|1>:<base64 title>:<profile>
  # A window is a thread's TAB (neo/domain/vm_windows.py): ids are stable.
  # <profile> comes from the owning browser's --user-data-dir:
  # ~/.config/chromium = default, ~/.neo-profiles/<name> = <name>, else "?".
  g bash -c 'A=$(xdotool getactivewindow 2>/dev/null); n=0
    for w in $(xdotool search --onlyvisible --class chromium 2>/dev/null); do
      t=$(xdotool getwindowname "$w" 2>/dev/null | base64 -w0); n=$((n+1))
      p=$(xdotool getwindowpid "$w" 2>/dev/null); d=""
      [ -n "$p" ] && d=$(tr "\0" "\n" < /proc/$p/cmdline 2>/dev/null | sed -n "s/^--user-data-dir=//p" | head -1)
      case "$d" in */.config/chromium|*/.config/chromium/) f=default;;
        */.neo-profiles/*) f=${d##*/.neo-profiles/}; f=${f%/};;
        *) f="?";; esac
      echo "WIN:$w:$([ "$w" = "$A" ] && echo 1 || echo 0):$t:$f"; done; echo "N:$n"' |
    { c=0; while IFS= read -r l; do case "$l" in WIN:*) echo "$l"; c=$((c+1));; esac; done; j true wins "$c"; } ;;
newwin)
  # newwin URL [PROFILE]: a NEW browser window (another thread's window is
  # never navigated) in PROFILE's own Chromium (its own --user-data-dir,
  # started here if it is not running). PROFILE defaults to "default", the
  # VM's original ~/.config/chromium. Prints the new window id as the msg.
  P=${3:-default}
  case "$P" in [a-z0-9]*) ;; *) j false newwin "bad profile"; exit 2;; esac
  case "$P" in *[!a-z0-9_-]*) j false newwin "bad profile"; exit 2;; esac
  [ ${#P} -le 40 ] || { j false newwin "bad profile"; exit 2; }
  W=$(g bash -c 'if [ "$2" = default ]; then D="$HOME/.config/chromium"; else D="$HOME/.neo-profiles/$2"; mkdir -p "$D" && chmod 700 "$HOME/.neo-profiles" "$D"; fi
    B=$(xdotool search --onlyvisible --class chromium 2>/dev/null | sort)
    setsid nohup chromium --no-first-run --password-store=basic --user-data-dir="$D" --new-window "$1" >/dev/null 2>&1 &
    for i in $(seq 80); do sleep 0.25
      N=$(xdotool search --onlyvisible --class chromium 2>/dev/null | sort | comm -13 <(printf "%s\n" "$B") - | head -1)
      [ -n "$N" ] && break; done
    [ -n "$N" ] && xdotool windowsize "$N" 100% 100% windowmove "$N" 0 0 windowactivate --sync "$N" 2>/dev/null; echo "$N"' _ "$2" "$P" | tail -1)
  case "$W" in ''|*[!0-9]*) j false newwin "no new window appeared";; *) j true newwin "$W";; esac ;;
focus)
  case "$2" in ''|*[!0-9]*) j false focus "bad window id"; exit 2;; esac
  # Maximized too: a window a person shrank or moved let a
  # fixed-coordinate click land in another window. Same as newwin's sizing.
  g xdotool windowactivate --sync "$2" && { g xdotool windowsize "$2" 100% 100% windowmove "$2" 0 0 2>/dev/null; j true focus "$2"; } || j false focus "window $2 is gone" ;;
closewin)
  case "$2" in ''|*[!0-9]*) j false closewin "bad window id"; exit 2;; esac
  g xdotool windowactivate --sync "$2" key ctrl+shift+w && j true closewin "$2" || j false closewin "window $2 is gone" ;;
move) g xdotool mousemove --sync "$2" "$3" && j true move "$2,$3" ;;
type) T=$(printf %s "$2" | base64 -D); g xdotool type --delay 45 -- "$T" && j true type "${#T} chars" ;;
key) shift; g xdotool key --delay 60 "$@" && j true key "$*" ;;
scroll) b=5; [ "$2" = up ] && b=4; g xdotool click --repeat "${3:-3}" --delay 40 "$b" && j true scroll "$2" ;;
open) g xdotool key ctrl+l && g xdotool type --delay 20 -- "$2" && g xdotool key Return && j true open "$2" ;;
clipput)
  # Stage the pane's clipboard text (base64, in chunks: a terminal command is
  # capped) in an owner-only file. Never echoed: only the staged size comes back.
  umask 077; [ "${3:-}" = new ] && : >"$H/clip.part"
  printf %s "$2" >>"$H/clip.part" && j true clipput "$(wc -c <"$H/clip.part" | tr -d ' ')" ;;
clipset)
  # The staged text becomes the VM's CLIPBOARD. xclip keeps serving it after
  # this returns (detached, fds closed, so the shell session can end).
  [ -s "$H/clip.part" ] || { j false clipset "nothing staged"; exit 1; }
  base64 -D <"$H/clip.part" | g bash -c "$XCLIP"'; f=$(mktemp); cat >"$f"; setsid -f sh -c '"'"'xclip -selection clipboard -i "$0" >/dev/null 2>&1 </dev/null; sleep 2; rm -f "$0"'"'"' "$f" >/dev/null 2>&1 </dev/null; sleep 0.3'
  rc=$?; rm -f "$H/clip.part"
  [ $rc = 0 ] && j true clipset ok || { j false clipset "could not set the VM clipboard (xclip exit $rc)"; exit 1; } ;;
clipget)
  # The VM's CLIPBOARD as base64 on a CLIP: line (empty when it holds no text).
  out=$(g bash -c "$XCLIP"'; { xclip -selection clipboard -o -t UTF8_STRING 2>/dev/null || xclip -selection clipboard -o 2>/dev/null; } | head -c 100001 | base64 -w0') || { j false clipget "xclip is not available in the VM"; exit 1; }
  printf 'CLIP:%s\n' "$out"; j true clipget "${#out}" ;;
agent)
  # agent URL TOKEN: install/refresh the realtime agent INSIDE the VM. It dials
  # OUT to Neo over one WebSocket (no port opens here). The token arrives as
  # this command's withheld secret and is written only inside the VM (600).
  [ -f "$H/vm_agent.py" ] || { j false agent "vm_agent.py missing"; exit 1; }
  [ "$(state)" = Running ] || { j false agent "vm is $(state), not Running"; exit 1; }
  printf 'NEO_AGENT_URL=%s\nNEO_AGENT_TOKEN=%s\n' "$2" "$3" | limactl shell --workdir / "$VM" -- bash -c 'umask 077; mkdir -p ~/.neo-vm && cat > ~/.neo-vm/agent.env' || { j false agent "cannot write agent.env"; exit 1; }
  limactl shell --workdir / "$VM" -- bash -c 'cat > ~/.neo-vm/agent.py && chmod 700 ~/.neo-vm/agent.py' <"$H/vm_agent.py" || { j false agent "cannot copy agent"; exit 1; }
  o=$(limactl shell --workdir / "$VM" -- bash -c 'python3 ~/.neo-vm/agent.py --install' 2>&1); rc=$?
  [ $rc -eq 0 ] && j true agent "$o" || { j false agent "$o"; exit 1; } ;;
agentbench) g bash -c 'python3 ~/.neo-vm/agent.py --bench' ;;
unwedge)
  # The least disruptive recovery of a hung input path: kill a
  # stuck xdotool, let go of any held modifier or mouse button (a stuck grab
  # froze the person's own clicks too), restart the in-VM agent. Windows and
  # tabs survive. Every X call is bounded: a wedged X must not wedge this.
  g bash -c 'pkill -x xdotool; for k in Control_L Control_R Shift_L Shift_R Alt_L Alt_R Super_L Super_R; do timeout 3 xdotool keyup $k; done; for b in 1 2 3; do timeout 3 xdotool mouseup $b; done; systemctl --user restart neo-agent; true' >/dev/null 2>&1
  j true unwedge "input released, agent restarted" ;;
redisplay)
  # Next tier: X, the window manager, VNC, every Chromium and the agent.
  # Windows are lost (tabs must be reopened); the VM keeps running.
  g bash -c 'pkill -x xdotool; pkill -x chromium; sleep 1; systemctl --user restart neo-xvfb neo-wm neo-vnc neo-chromium; systemctl --user restart neo-agent; true' >/dev/null 2>&1
  b=$(g bash -c 'systemctl --user is-active neo-xvfb neo-chromium | tr "\n" ","' 2>/dev/null)
  case "$b" in *inactive*|*failed*) j false redisplay "services=$b";; *) j true redisplay "services=$b";; esac ;;
*) j false usage "unknown: $1"; exit 2 ;;
esac
